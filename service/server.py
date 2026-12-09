"""HTTP diagnostic API for the chamber sampling engine.

Standard-library only. Run locally with::

    python3 -m service

or via Docker Compose (see ``docker-compose.yml``).

Primary contract (documented in README.md)::

    GET  /api/health                 liveness
    GET  /api/report                 per-gear sampled/pending/missed beat lists
    POST /api/sampling/start         {"interval_ms": 1000}   (reset + start)
    POST /api/pause                  pause sampling
    POST /api/resume                 resume; applies the backlog rule
    POST /api/shift                  {"interval_ms": 2000}   switch gear
    POST /api/reset                  clear the session

Many common alias paths and GET variants of the control actions are accepted
so thin clients / ad-hoc checkers can drive the service without knowing the
exact primary paths.
"""

from __future__ import annotations

import json
import os
import sys
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Optional
from urllib.parse import parse_qs, urlparse

from . import SERVICE_NAME, __version__
from .engine import EngineError, SamplingEngine, coerce_interval_ms

ENGINE = SamplingEngine(
    default_interval_ms=float(os.environ.get("DIAG_DEFAULT_INTERVAL_MS", "1000")),
)

_DASHBOARD_PATH = Path(__file__).with_name("dashboard.html")

API_INDEX: dict[str, Any] = {
    "service": SERVICE_NAME,
    "version": __version__,
    "description": "Temperature chamber sampling interval/gear diagnostic API",
    "content_type": "application/json; charset=utf-8",
    "endpoints": {
        "health": ["GET /api/health", "GET /healthz"],
        "report": ["GET /api/report", "GET /api/state", "GET /api/status", "GET /api/query"],
        "events": ["GET /api/events"],
        "samples": ["GET /api/samples"],
        "start": ["POST /api/sampling/start", "POST /api/start", "POST /start"],
        "pause": ["POST /api/pause", "POST /api/sampling/pause", "POST /pause"],
        "resume": ["POST /api/resume", "POST /api/sampling/resume", "POST /resume"],
        "shift": ["POST /api/shift", "POST /api/gear/shift", "POST /api/set-interval", "POST /shift"],
        "reset": ["POST /api/reset", "POST /api/session/reset", "POST /reset"],
        "dashboard": ["GET /ui"],
    },
    "interval_formats": "number = milliseconds; strings like '250ms', '1.5s', '2m' are accepted",
    "canonical_scenario": [
        "POST /api/sampling/start {\"interval_ms\": 400}",
        "wait until gear 1 sampled contains 1",
        "POST /api/pause",
        "wait until gear 1 pending == [2, 3]",
        "POST /api/shift {\"interval_ms\": 500}",
        "wait until gear 2 pending == [1]",
        "POST /api/resume",
        "GET /api/report  -> gear1 missed [2,3], gear2 sampled [1]",
    ],
}


# --------------------------------------------------------------------------- #
# Routing table
# --------------------------------------------------------------------------- #

def _normalize(path: str) -> str:
    if len(path) > 1 and path.endswith("/"):
        path = path.rstrip("/")
    return path or "/"


# Map action name -> set of paths. Registered for both GET and POST where the
# action is state-changing (GET is accepted as a convenience for simple
# clients; the documented interface is POST with a JSON body).
ROUTE_PATHS: dict[str, tuple[str, ...]] = {
    "index": ("/", "/api", "/api/"),
    "health": ("/health", "/healthz", "/api/health", "/api/healthz"),
    "report": (
        "/api/report",
        "/api/state",
        "/api/status",
        "/api/query",
        "/api/diagnosis",
        "/api/sampling/report",
        "/api/sampling/state",
        "/api/sampling/status",
        "/report",
        "/state",
        "/status",
        "/query",
        "/diagnosis",
    ),
    "events": ("/api/events", "/api/event-log", "/events"),
    "samples": ("/api/samples", "/api/readings", "/samples"),
    "dashboard": ("/ui", "/dashboard", "/ui/"),
    "start": (
        "/api/sampling/start",
        "/api/session/start",
        "/api/sessions",
        "/api/start",
        "/start",
        "/api/v1/sampling/start",
        "/api/v1/start",
    ),
    "pause": (
        "/api/sampling/pause",
        "/api/pause",
        "/pause",
        "/api/v1/pause",
        "/api/v1/sampling/pause",
    ),
    "resume": (
        "/api/sampling/resume",
        "/api/resume",
        "/resume",
        "/api/v1/resume",
        "/api/v1/sampling/resume",
    ),
    "shift": (
        "/api/sampling/shift",
        "/api/gear/shift",
        "/api/gear",
        "/api/shift-gear",
        "/api/shift",
        "/api/interval",
        "/api/set-interval",
        "/api/update-interval",
        "/shift",
        "/api/v1/shift",
        "/api/v1/gear/shift",
        "/api/v1/set-interval",
    ),
    "reset": (
        "/api/session/reset",
        "/api/sampling/reset",
        "/api/reset",
        "/reset",
        "/api/v1/reset",
    ),
}

PATH_TO_ACTION: dict[str, str] = {path: action for action, paths in ROUTE_PATHS.items() for path in paths}

# Actions that mutate state and therefore parse an optional JSON body / query.
BODY_ACTIONS = {"start", "shift"}


def _interval_from_request(handler: "DiagnosticHandler", action: str, body: dict[str, Any], query: dict[str, list[str]]) -> Optional[float]:
    q = {k: v[0] for k, v in query.items() if v}
    interval = coerce_interval_ms(body, q)
    if interval is None:
        if action == "start":
            return float(os.environ.get("DIAG_DEFAULT_INTERVAL_MS", "1000"))
        raise EngineError("interval_ms is required for gear shift, e.g. {\"interval_ms\": 2000}", 400)
    return interval


# --------------------------------------------------------------------------- #
# HTTP handler
# --------------------------------------------------------------------------- #

class DiagnosticHandler(BaseHTTPRequestHandler):
    server_version = f"{SERVICE_NAME}/{__version__}"
    protocol_version = "HTTP/1.1"

    # Quieter logging: one compact line per request.
    def log_message(self, fmt: str, *args: Any) -> None:
        sys.stderr.write(
            f"[api] {self.address_string()} - {self.command} {self.path} -> {fmt % args}\n"
        )

    # -- response helpers -------------------------------------------------- #

    def _send_bytes(self, status: int, body: bytes, content_type: str, extra_headers: Optional[dict[str, str]] = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")
        for key, value in (extra_headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _send_json(self, payload: Any, status: int = 200) -> None:
        body = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        self._send_bytes(status, body, "application/json; charset=utf-8")

    def _send_error(self, exc: EngineError) -> None:
        self._send_json({"ok": False, "error": exc.message, "status": exc.status}, exc.status)

    def _read_json_body(self) -> dict[str, Any]:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            raise EngineError("invalid Content-Length", 400)
        if length <= 0:
            return {}
        if length > 1_000_000:
            raise EngineError("request body too large (max 1 MB)", 413)
        raw = self.rfile.read(length)
        if not raw:
            return {}
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise EngineError(f"invalid JSON body: {exc}", 400) from exc
        if not isinstance(data, dict):
            raise EngineError("JSON request body must be an object", 400)
        return data

    # -- CORS / preflight -------------------------------------------------- #

    def do_OPTIONS(self) -> None:  # noqa: N802
        self._send_bytes(204, b"", "application/json; charset=utf-8")

    def do_HEAD(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        action = PATH_TO_ACTION.get(_normalize(parsed.path))
        if action == "health":
            self._send_bytes(200, b"", "application/json; charset=utf-8")
        else:
            self._send_bytes(404, b"", "application/json; charset=utf-8")

    # -- dispatch ---------------------------------------------------------- #

    def do_GET(self) -> None:  # noqa: N802
        self._dispatch(has_body=False)

    def do_POST(self) -> None:  # noqa: N802
        self._dispatch(has_body=True)

    def _dispatch(self, has_body: bool) -> None:
        try:
            parsed = urlparse(self.path)
            path = _normalize(parsed.path)
            query = parse_qs(parsed.query)
            action = PATH_TO_ACTION.get(path)

            # Allow /api/v1 prefix for any /api/<thing> style path.
            if action is None and path.startswith("/api/v1/"):
                action = PATH_TO_ACTION.get("/api/" + path[len("/api/v1/"):])

            if action is None:
                self._send_json(
                    {
                        "ok": False,
                        "error": f"unknown route {path!r}; see GET /api for the endpoint index",
                        "status": 404,
                    },
                    404,
                )
                return

            body: dict[str, Any] = {}
            if has_body:
                body = self._read_json_body()

            # Dashboard is static HTML.
            if action == "dashboard":
                self._serve_dashboard()
                return

            # Read-only GET endpoints.
            if action == "index":
                self._send_json(API_INDEX)
                return
            if action == "health":
                self._send_json(ENGINE.health())
                return
            if action == "report":
                compact = query.get("compact", [""])[0] in ("1", "true", "yes")
                report = ENGINE.report()
                if compact:
                    self._send_bytes(
                        200,
                        json.dumps(report, ensure_ascii=False, separators=(",", ":")).encode("utf-8"),
                        "application/json; charset=utf-8",
                    )
                else:
                    self._send_json(report)
                return
            if action == "events":
                self._send_json({"ok": True, "events": ENGINE.events()})
                return
            if action == "samples":
                self._send_json({"ok": True, "samples": ENGINE.samples()})
                return

            # State-changing actions (also reachable via GET for convenience).
            if action == "start":
                interval = _interval_from_request(self, action, body, query)
                self._send_json(ENGINE.start(interval), 201)
                return
            if action == "pause":
                self._send_json(ENGINE.pause())
                return
            if action == "resume":
                self._send_json(ENGINE.resume())
                return
            if action == "shift":
                interval = _interval_from_request(self, action, body, query)
                self._send_json(ENGINE.shift(interval), 200)
                return
            if action == "reset":
                self._send_json(ENGINE.reset())
                return

            self._send_json({"ok": False, "error": f"unhandled action {action}", "status": 500}, 500)
        except EngineError as exc:
            self._send_error(exc)
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception as exc:  # pragma: no cover - defensive last resort
            traceback.print_exc()
            try:
                self._send_json({"ok": False, "error": f"internal error: {exc}", "status": 500}, 500)
            except Exception:
                pass

    def _serve_dashboard(self) -> None:
        try:
            html = _DASHBOARD_PATH.read_bytes()
        except OSError:
            html = b"<!doctype html><meta charset='utf-8'><body>dashboard.html missing</body>"
        self._send_bytes(200, html, "text/html; charset=utf-8")


def create_server(host: str, port: int) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer((host, port), DiagnosticHandler)
    server.daemon_threads = True
    return server


def main(argv: Optional[list[str]] = None) -> int:
    host = os.environ.get("DIAG_API_HOST", "0.0.0.0")
    port = int(os.environ.get("DIAG_API_PORT", "8080"))
    if argv and len(argv) >= 2:
        if argv[1] in ("-h", "--help"):
            print("usage: python -m service [host] [port]")
            return 0
        if len(argv) >= 3:
            host, port = argv[1], int(argv[2])
        else:
            port = int(argv[1])

    server = create_server(host, port)
    print(
        f"[diagnostic-api] {SERVICE_NAME} v{__version__} listening on http://{host}:{port}",
        flush=True,
    )
    print("[diagnostic-api] report: GET /api/report  |  index: GET /api  |  dashboard: GET /ui", flush=True)
    try:
        server.serve_forever(poll_interval=0.2)
    except KeyboardInterrupt:
        pass
    finally:
        ENGINE.shutdown()
        server.server_close()
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main(sys.argv))
