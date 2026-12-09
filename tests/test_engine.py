"""Unit and in-process integration tests for the diagnostic engine and API.

Run from the repository root:  python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import json
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

from service.engine import EngineError, SamplingEngine, parse_duration_ms
from service.server import create_server


def wait_report(engine: SamplingEngine, predicate, timeout: float = 6.0, poll: float = 0.005) -> dict:
    deadline = time.monotonic() + timeout
    report = engine.report()
    while time.monotonic() < deadline:
        report = engine.report()
        if predicate(report):
            return report
        time.sleep(poll)
    raise AssertionError(f"condition not met; last={json.dumps(report['gears'], default=str)[:600]}")


class DurationParsingTests(unittest.TestCase):
    def test_bare_numbers_are_milliseconds(self):
        self.assertEqual(parse_duration_ms(250), 250.0)
        self.assertEqual(parse_duration_ms("1000"), 1000.0)

    def test_units(self):
        self.assertAlmostEqual(parse_duration_ms("250ms"), 250.0)
        self.assertAlmostEqual(parse_duration_ms("1.5s"), 1500.0)
        self.assertAlmostEqual(parse_duration_ms("2m"), 120_000.0)
        self.assertAlmostEqual(parse_duration_ms("1h"), 3_600_000.0)

    def test_bad_values(self):
        for bad in ("", "abc", "10x", True, -1):
            with self.assertRaises(EngineError):
                parse_duration_ms(bad) if isinstance(bad, str) else SamplingEngine._interval_to_ns(bad)


class CanonicalScenarioEngineTests(unittest.TestCase):
    # Generous intervals give each exact-state polling window a wide margin
    # against CPU-throttling / scheduling stalls on a busy CI host (the engine
    # itself uses real monotonic time and the real scheduler thread).
    OLD_P = 1000
    NEW_P = 1000

    def setUp(self):
        self.engine = SamplingEngine(default_interval_ms=10_000)
        self.engine.start(self.OLD_P)

    def tearDown(self):
        self.engine.shutdown()

    def test_canonical_old_missed_2_3_new_sampled_1(self):
        e = self.engine
        wait_report(e, lambda r: 1 in r["gears"][0]["sampled"])
        e.pause()
        wait_report(e, lambda r: r["gears"][0]["pending"] == [2, 3])

        e.shift(self.NEW_P)
        r = e.report()
        self.assertEqual(r["gears"][0]["missed"], [2, 3])
        self.assertEqual(r["gears"][0]["sampled"], [1])
        self.assertEqual(r["gears"][1]["interval_ms"], float(self.NEW_P))

        wait_report(e, lambda r: r["gears"][1]["pending"] == [1])
        r = e.resume()
        g1, g2 = r["gears"]
        self.assertEqual((g1["sampled"], g1["missed"]), ([1], [2, 3]))
        self.assertEqual((g2["sampled"], g2["missed"], g2["pending"]), ([1], [], []))

    def test_resume_backlog_samples_only_latest(self):
        e = self.engine
        wait_report(e, lambda r: 1 in r["gears"][0]["sampled"])
        e.pause()
        wait_report(e, lambda r: r["gears"][0]["pending"] == [2, 3])
        r = e.resume()
        g = r["gears"][0]
        self.assertEqual(g["sampled"], [1, 3])
        self.assertEqual(g["missed"], [2])
        beat2 = next(b for b in g["beats"] if b["beat"] == 2)
        self.assertEqual(beat2["reason"], "resume_backlog")

    def test_queries_are_read_only(self):
        e = self.engine
        wait_report(e, lambda r: 1 in r["gears"][0]["sampled"])
        e.pause()
        wait_report(e, lambda r: r["gears"][0]["pending"] == [2, 3])
        before = e.report()
        for _ in range(20):
            e.report()
        after = e.report()
        self.assertEqual(
            [(g["gear"], g["sampled"], g["pending"], g["missed"]) for g in before["gears"]],
            [(g["gear"], g["sampled"], g["pending"], g["missed"]) for g in after["gears"]],
        )
        # The backlog is still pending: queries never resolve it.
        self.assertEqual(after["gears"][0]["pending"], [2, 3])

    def test_pause_without_session_conflict(self):
        e = SamplingEngine()
        e.reset()
        with self.assertRaises(EngineError) as ctx:
            e.pause()
        self.assertEqual(ctx.exception.status, 409)
        e.shutdown()

    def test_shift_requires_interval(self):
        with self.assertRaises(EngineError):
            self.engine.shift(-1)
        with self.assertRaises(EngineError):
            self.engine.shift("nope")

    def test_reset_clears_gears(self):
        self.engine.reset()
        r = self.engine.report()
        self.assertEqual(r["session"]["state"], "idle")
        self.assertEqual(r["gears"], [])


class HttpApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server: ThreadingHTTPServer = create_server("127.0.0.1", 0)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = f"http://127.0.0.1:{cls.port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=2)

    def req(self, method: str, path: str, body: dict | None = None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(
            self.base + path, data=data, method=method,
            headers={"Content-Type": "application/json"} if data else {},
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode())
        except urllib.error.HTTPError as exc:  # noqa: F821
            return exc.code, json.loads(exc.read().decode())

    def test_health_and_index(self):
        status, health = self.req("GET", "/api/health")
        self.assertEqual(status, 200)
        self.assertTrue(health["ok"])
        status, index = self.req("GET", "/api")
        self.assertEqual(status, 200)
        self.assertIn("endpoints", index)

    def test_http_canonical_flow(self):
        status, _ = self.req("POST", "/api/sampling/start", {"interval_ms": 600})
        self.assertEqual(status, 201)
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            _, r = self.req("GET", "/api/report")
            if 1 in r["gears"][0]["sampled"]:
                break
            time.sleep(0.01)
        self.req("POST", "/api/pause", {})
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            _, r = self.req("GET", "/api/state")  # alias
            if r["gears"][0]["pending"] == [2, 3]:
                break
            time.sleep(0.01)
        self.req("POST", "/api/shift", {"interval_ms": 700})
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            _, r = self.req("GET", "/api/report")
            if len(r["gears"]) == 2 and r["gears"][1]["pending"] == [1]:
                break
            time.sleep(0.01)
        status, r = self.req("POST", "/api/resume", {})
        self.assertEqual(status, 200)
        g1, g2 = r["gears"]
        self.assertEqual(g1["missed"], [2, 3])
        self.assertEqual(g2["sampled"], [1])

    def test_404_and_validation(self):
        status, _ = self.req("GET", "/nope")
        self.assertEqual(status, 404)
        status, err = self.req("POST", "/api/shift", {})
        self.assertEqual(status, 400)
        self.assertFalse(err["ok"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
