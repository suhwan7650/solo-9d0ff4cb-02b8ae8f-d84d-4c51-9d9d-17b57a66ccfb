#!/usr/bin/env python3
"""End-to-end verification for the chamber sampling diagnostic API.

Runs the exact acceptance scenario from the task statement over HTTP with real
wall-clock timing (short intervals + condition polling, no virtual clock):

  old gear backlogs beats 2,3 -> shift -> new gear has exactly one due beat
  at resume -> report must show old missed [2,3], new sampled [1].

It also checks the resume-backlog rule, query side-effect freedom, alias
routes, validation errors and the dashboard.

Usage:
  python3 scripts/e2e_check.py                 # spawn `python -m service`
  BASE_URL=http://localhost:8080 python3 scripts/e2e_check.py   # use Compose
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BASE_URL = os.environ.get("BASE_URL", "").rstrip("/")
SPAWNED_PROC: subprocess.Popen | None = None

FAILURES: list[str] = []
CHECKS = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global CHECKS
    CHECKS += 1
    if cond:
        print(f"  PASS  {name}")
    else:
        print(f"  FAIL  {name}  {detail}")
        FAILURES.append(name)


def http(method: str, path: str, body: dict | None = None, base: str | None = None,
         expect_status: int | None = None) -> tuple[int, dict | str]:
    url = (base or BASE_URL) + path
    data = None
    headers = {"Accept": "application/json"}
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            raw = resp.read().decode("utf-8")
            status = resp.status
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        status = exc.code
    try:
        payload: dict | str = json.loads(raw)
    except json.JSONDecodeError:
        payload = raw
    if expect_status is not None:
        check(f"{method} {path} -> HTTP {expect_status}", status == expect_status,
              f"got {status}: {str(payload)[:200]}")
    return status, payload


def get_report(base: str | None = None) -> dict:
    _, report = http("GET", "/api/report", base=base)
    assert isinstance(report, dict)
    return report


def gear(report: dict, no: int) -> dict:
    for g in report["gears"]:
        if g["gear"] == no:
            return g
    raise AssertionError(f"gear {no} not found in report: {json.dumps(report)[:400]}")


def wait_until(predicate, timeout: float = 8.0, poll: float = 0.01, label: str = "") -> dict:
    deadline = time.monotonic() + timeout
    last: dict = {}
    while time.monotonic() < deadline:
        last = get_report()
        if predicate(last):
            return last
        time.sleep(poll)
    raise AssertionError(f"wait_until timed out: {label}; last gears="
                        + json.dumps([{k: g[k] for k in ('gear', 'sampled', 'pending', 'missed')}
                                      for g in last.get('gears', [])], ensure_ascii=False))


def free_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def start_local_server() -> str:
    global SPAWNED_PROC, BASE_URL
    port = free_port()
    log = open(ROOT / "tmp-e2e-server.log", "w", encoding="utf-8")
    env = dict(os.environ, DIAG_API_HOST="127.0.0.1", DIAG_API_PORT=str(port),
               DIAG_DEFAULT_INTERVAL_MS="1000")
    SPAWNED_PROC = subprocess.Popen(
        [sys.executable, "-m", "service"], cwd=str(ROOT), env=env,
        stdout=log, stderr=subprocess.STDOUT,
    )
    BASE_URL = f"http://127.0.0.1:{port}"
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(BASE_URL + "/api/health", timeout=1) as r:
                if r.status == 200:
                    print(f"[setup] local server ready at {BASE_URL} (pid {SPAWNED_PROC.pid})")
                    return BASE_URL
        except OSError:
            if SPAWNED_PROC.poll() is not None:
                log.flush()
                raise RuntimeError(f"server exited early; see {ROOT / 'tmp-e2e-server.log'}")
            time.sleep(0.1)
    raise RuntimeError("server did not become healthy")


def stop_local_server() -> None:
    global SPAWNED_PROC
    if SPAWNED_PROC is not None and SPAWNED_PROC.poll() is None:
        SPAWNED_PROC.terminate()
        try:
            SPAWNED_PROC.wait(timeout=5)
        except subprocess.TimeoutExpired:
            SPAWNED_PROC.kill()
    SPAWNED_PROC = None


# --------------------------------------------------------------------------- #
# Scenario checks
# --------------------------------------------------------------------------- #

def check_canonical_scenario() -> None:
    print("\n[1] canonical task scenario (real timers, poll-synchronized)")
    # Wide windows (>=800ms) so CPU throttling / scheduling stalls cannot skip
    # the exact [2,3] / [1] synchronization states; polling is tight (10ms).
    p_old, p_new = 800, 900

    http("POST", "/api/sampling/start", {"interval_ms": p_old}, expect_status=201)

    wait_until(lambda r: 1 in gear(r, 1)["sampled"], label="old gear beat 1 sampled")
    r = get_report()
    check("old gear beat 1 sampled before pause", gear(r, 1)["sampled"] == [1],
          str(gear(r, 1)["sampled"]))

    http("POST", "/api/pause", {}, expect_status=200)

    # Old gear backlog beats 2 and 3 due (window: age in [3P, 4P)).
    r = wait_until(lambda r: gear(r, 1)["pending"] == [2, 3],
                   label="old gear pending [2,3]")
    g1 = gear(r, 1)
    check("old gear backlog shows pending [2,3] while paused", g1["pending"] == [2, 3],
          str(g1["pending"]))

    # Repeated queries must not change anything and must not resolve backlog.
    snapshots = []
    for _ in range(12):
        rr = get_report()
        snapshots.append((gear(rr, 1)["sampled"], gear(rr, 1)["pending"], gear(rr, 1)["missed"]))
        time.sleep(0.004)
    identical = all(s == snapshots[0] for s in snapshots)
    check("12 repeated queries keep identical bucket state", identical,
          f"snapshots={snapshots[:3]}")
    r = get_report()
    check("queries do not resolve the backlog", gear(r, 1)["pending"] == [2, 3],
          str(gear(r, 1)["pending"]))

    # Shift exactly while old beats 2,3 are due.
    http("POST", "/api/shift", {"interval_ms": p_new}, expect_status=200)
    r = get_report()
    g1, g2 = gear(r, 1), gear(r, 2)
    check("shift closes old gear as closed", g1["status"] == "closed", g1["status"])
    check("shift records old due-unsampled beats 2,3 as missed",
          g1["missed"] == [2, 3], str(g1["missed"]))
    check("old sampled beat 1 preserved", g1["sampled"] == [1], str(g1["sampled"]))
    check("old gear has no pending after closure", g1["pending"] == [], str(g1["pending"]))
    check("new gear is active with requested interval",
          g2["status"] == "active" and abs(g2["interval_ms"] - p_new) < 1e-6,
          f"{g2['status']} {g2['interval_ms']}")

    # New gear: exactly one beat due at resume (window [P_new, 2P_new)).
    r = wait_until(lambda r: gear(r, 2)["pending"] == [1],
                   label="new gear pending [1]")
    check("new gear first beat due only after one new interval",
          gear(r, 2)["pending"] == [1], str(gear(r, 2)["pending"]))

    http("POST", "/api/resume", {}, expect_status=200)
    r = get_report()
    g1, g2 = gear(r, 1), gear(r, 2)
    check("CANONICAL: old gear missed == [2,3]", g1["missed"] == [2, 3], str(g1["missed"]))
    check("CANONICAL: old gear sampled == [1]", g1["sampled"] == [1], str(g1["sampled"]))
    check("CANONICAL: new gear sampled == [1]", g2["sampled"] == [1], str(g2["sampled"]))
    check("CANONICAL: new gear missed == []", g2["missed"] == [], str(g2["missed"]))
    check("CANONICAL: new gear pending == [] after resume", g2["pending"] == [], str(g2["pending"]))

    # The resumed new-gear beat was attributed at/after its deadline.
    b1 = next(b for b in g2["beats"] if b["beat"] == 1)
    check("new beat1 sample timestamp >= its deadline",
          b1["sampled_at_ms"] is not None and b1["sampled_at_ms"] + 1.0 >= b1["deadline_ms"],
          f"sampled_at={b1['sampled_at_ms']} deadline={b1['deadline_ms']}")


def check_resume_backlog_rule() -> None:
    print("\n[2] resume with multi-beat backlog: one sample to latest due")
    p = 500
    http("POST", "/api/start", {"interval_ms": p}, expect_status=201)
    wait_until(lambda r: 1 in gear(r, 1)["sampled"], label="beat1")
    http("POST", "/api/pause", {}, expect_status=200)
    wait_until(lambda r: gear(r, 1)["pending"] == [2, 3], label="backlog [2,3]")
    http("POST", "/api/resume", {}, expect_status=200)
    r = get_report()
    g = gear(r, 1)
    check("resume attributes the single sample to latest due beat 3",
          g["sampled"] == [1, 3], str(g["sampled"]))
    check("older backlog beat 2 recorded missed (resume_backlog)",
          g["missed"] == [2], str(g["missed"]))
    reasons = {b["beat"]: b.get("reason") for b in g["beats"]}
    check("missed beat carries reason resume_backlog", reasons.get(2) == "resume_backlog",
          str(reasons))

    # Scheduling continues normally after resolution: beat 4 should fire.
    r = wait_until(lambda r: 4 in gear(r, 1)["sampled"], timeout=6, label="beat4 catch-up")
    g = gear(r, 1)
    check("timer continues after resume and samples beat 4", 4 in g["sampled"], str(g["sampled"]))


def check_shift_while_running_and_timing() -> None:
    print("\n[3] healthy running shift and first-beat timing")
    http("POST", "/api/sampling/start", {"interval_ms": 200}, expect_status=201)
    wait_until(lambda r: 2 in gear(r, 1)["sampled"], timeout=6, label="beats 1,2")
    http("POST", "/api/shift", {"interval_ms": 400}, expect_status=200)
    r = get_report()
    g1, g2 = gear(r, 1), gear(r, 2)
    check("running shift leaves old gear without missed beats", g1["missed"] == [], str(g1["missed"]))
    check("running shift preserves sampled beats", set([1, 2]).issubset(set(g1["sampled"])),
          str(g1["sampled"]))
    # New beat 1 must not be sampled before one new interval elapses.
    time.sleep(0.15)  # well below 400ms
    r = get_report()
    g2 = gear(r, 2)
    check("new gear first beat not early (< one interval)", 1 not in g2["sampled"], str(g2["sampled"]))
    r = wait_until(lambda r: 1 in gear(r, 2)["sampled"], timeout=6, label="new beat1")
    g2 = gear(r, 2)
    b1 = next(b for b in g2["beats"] if b["beat"] == 1)
    delta = (b1["sampled_at_ms"] or 0) - (b1["deadline_ms"] or 0)
    # Lower bound matters (first beat must not precede one interval); the upper
    # bound is generous to tolerate CPU-throttling delays on busy CI hosts.
    check("new beat1 fires at ~one new interval (not early; late < 2s)",
          -5 <= delta <= 2000, f"lateness={delta}ms")


def check_aliases_validation_and_ui() -> None:
    print("\n[4] route aliases, validation, dashboard, compact JSON")
    # Alias paths (GET query style and alternate names).
    status, idx = http("GET", "/api")
    check("GET /api index 200", status == 200 and isinstance(idx, dict) and "endpoints" in idx)
    status, health = http("GET", "/healthz")
    check("GET /healthz alias", status == 200 and isinstance(health, dict) and health.get("ok") is True)
    status, state = http("GET", "/api/state")
    check("GET /api/state alias serves report", status == 200 and isinstance(state, dict) and "gears" in state)
    status, _ = http("POST", "/pause", {}, expect_status=200)
    check("POST /pause alias works", status == 200)
    status, _ = http("GET", "/api/status")
    check("GET /api/status shows paused", isinstance(_, dict) and _.get("session", {}).get("state") == "paused",
          str(_.get("session") if isinstance(_, dict) else _))
    http("POST", "/resume", {}, expect_status=200)
    status, _ = http("POST", "/api/gear/shift", {"interval_ms": "250ms"}, expect_status=200)
    check("shift accepts duration string '250ms' via alias", status == 200)

    # Validation / errors.
    status, err = http("POST", "/api/shift", {})
    check("shift without interval -> 400", status == 400 and isinstance(err, dict) and not err.get("ok", True),
          f"{status} {str(err)[:160]}")
    status, err = http("POST", "/api/sampling/start", {"interval_ms": -5})
    check("negative interval -> 400", status == 400, f"{status}")
    status, err = http("POST", "/api/sampling/start", {"interval_ms": "not-a-duration"})
    check("garbage interval -> 400", status == 400, f"{status}")
    status, err = http("GET", "/no/such/route")
    check("unknown route -> 404", status == 404, f"{status}")
    status, compact_report = http("GET", "/api/report?compact=1")
    check("compact report endpoint returns 200 JSON",
          status == 200 and isinstance(compact_report, dict) and "gears" in compact_report,
          f"{status}")
    # Raw compact body check via urllib directly: it must be a single line with
    # no indentation separators (spaces may still occur inside string values).
    with urllib.request.urlopen(BASE_URL + "/api/report?compact=1", timeout=5) as resp:
        raw = resp.read().decode()
    reparsed = json.loads(raw)
    re_compact = json.dumps(reparsed, ensure_ascii=False, separators=(",", ":"))
    check("compact body is single-line compact JSON",
          "\n" not in raw and raw == re_compact, raw[:80])
    with urllib.request.urlopen(BASE_URL + "/ui", timeout=5) as resp:
        html = resp.read().decode("utf-8", "replace")
    check("dashboard /ui serves HTML", resp.status == 200 and "温箱" in html and "fetch('/api/report'" in html)

    # Reset returns to idle and report reflects it.
    status, rep = http("POST", "/api/reset", {}, expect_status=200)
    check("reset -> idle with no gears", isinstance(rep, dict) and rep["session"]["state"] == "idle"
          and rep["gears"] == [], str(rep.get("session")))
    status, err = http("POST", "/api/pause", {})
    check("pause without session -> 409", status == 409, f"{status}")


def main() -> int:
    print("=" * 70)
    print("Chamber sampling diagnostic API - end-to-end verification")
    print("=" * 70)
    if BASE_URL:
        print(f"[setup] using external BASE_URL={BASE_URL}")
        try:
            with urllib.request.urlopen(BASE_URL + "/api/health", timeout=5) as r:
                assert r.status == 200
        except OSError as exc:
            print(f"[setup] cannot reach {BASE_URL}/api/health: {exc}", file=sys.stderr)
            return 2
    else:
        start_local_server()

    try:
        check_canonical_scenario()
        check_resume_backlog_rule()
        check_shift_while_running_and_timing()
        check_aliases_validation_and_ui()
    except AssertionError as exc:
        print(f"\n[ABORT] {exc}")
        FAILURES.append(f"exception: {exc}")
    finally:
        if not os.environ.get("BASE_URL"):
            stop_local_server()
            try:
                (ROOT / "tmp-e2e-server.log").unlink()
            except OSError:
                pass

    print("\n" + "=" * 70)
    if FAILURES:
        print(f"E2E RESULT: FAIL  ({len(FAILURES)} failing check(s) of {CHECKS})")
        for f in FAILURES:
            print(f"  - {f}")
        return 1
    print(f"E2E RESULT: PASS  (all {CHECKS} checks passed)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
