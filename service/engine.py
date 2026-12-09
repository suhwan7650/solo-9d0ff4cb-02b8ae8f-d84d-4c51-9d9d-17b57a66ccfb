"""Authoritative beat-accounting engine for the chamber sampling diagnostic.

Timing model (all time is monotonic, integer nanoseconds internally):

* A sampling *gear* is one continuous setting of the测温间隔 (interval ``P``).
  Gear 1 is anchored at session start; every later gear is anchored at the
  instant the ``shift`` request is *accepted*.
* Beat ``n`` of a gear is due at ``anchor + n * P`` (beat numbering restarts
  at 1 for every gear; the first beat is therefore one full interval after the
  gear becomes active).
* While the session is ``running`` a dedicated timer thread wakes at each beat
  deadline and takes exactly one sample for that beat.
* While ``paused`` no samples are taken but the schedule keeps advancing with
  wall-clock time, so due beats accumulate as a backlog of *pending* beats.
* At ``shift`` acceptance every old-gear beat whose deadline has been reached
  and which is not yet sampled is immediately recorded as ``missed`` with
  reason ``gear_shift``.
* At ``resume`` with a backlog the engine takes exactly one sample, attributed
  to the latest due beat; every other due-but-unsampled beat is recorded as
  ``missed`` with reason ``resume_backlog``.

Queries are pure snapshots: they never mutate state and never perturb the
timer thread.
"""

from __future__ import annotations

import math
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Optional

from . import SERVICE_NAME, __version__

MAX_EVENTS = 400
MAX_SAMPLES = 2000
MAX_SCHEDULED_PREVIEW = 5
MAX_INTERVAL_MS = 24 * 60 * 60 * 1000  # 24 h


class EngineError(Exception):
    """A client-facing engine error with an HTTP status code."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.message = message
        self.status = status


# --------------------------------------------------------------------------- #
# Time / duration helpers
# --------------------------------------------------------------------------- #

def mono_ns() -> int:
    """Monotonic clock in nanoseconds (never jumps backwards)."""
    return time.monotonic_ns()


def ms_to_ns(ms: float) -> int:
    return int(round(float(ms) * 1_000_000.0))


def ns_to_ms(ns: int) -> float:
    return ns / 1_000_000.0


_DURATION_UNITS = {
    "ns": 1e-6,
    "us": 1e-3,
    "µs": 1e-3,
    "ms": 1.0,
    "msec": 1.0,
    "millisecond": 1.0,
    "milliseconds": 1.0,
    "s": 1000.0,
    "sec": 1000.0,
    "second": 1000.0,
    "seconds": 1000.0,
    "m": 60_000.0,
    "min": 60_000.0,
    "minute": 60_000.0,
    "minutes": 60_000.0,
    "h": 3_600_000.0,
    "hr": 3_600_000.0,
    "hour": 3_600_000.0,
    "hours": 3_600_000.0,
}


def parse_duration_ms(value: Any) -> float:
    """Parse an interval value.

    Numbers are interpreted as milliseconds. Strings may be plain numbers
    (milliseconds) or carry a unit suffix such as ``"250ms"``, ``"1.5s"``,
    ``"2m"``.
    """
    if isinstance(value, bool):
        raise EngineError("interval must be a positive number, not a boolean")
    if isinstance(value, (int, float)):
        return float(value)
    if not isinstance(value, str):
        raise EngineError("interval must be a number or a duration string")
    text = value.strip().lower().replace(" ", "")
    if not text:
        raise EngineError("interval is empty")
    # Split leading numeric part from optional unit.
    cut = 0
    seen_dot = False
    for i, ch in enumerate(text):
        if ch.isdigit() or (ch == "." and not seen_dot):
            if ch == ".":
                seen_dot = True
            cut = i + 1
        else:
            break
    if cut == 0:
        raise EngineError(f"cannot parse interval {value!r}")
    try:
        number = float(text[:cut])
    except ValueError as exc:  # pragma: no cover - defensive
        raise EngineError(f"cannot parse interval {value!r}") from exc
    unit = text[cut:]
    if unit == "":
        return number  # bare number => milliseconds
    if unit not in _DURATION_UNITS:
        raise EngineError(f"unknown interval unit {unit!r} in {value!r}")
    return number * _DURATION_UNITS[unit]


def coerce_interval_ms(data: dict[str, Any], query: Optional[dict[str, str]] = None) -> Optional[float]:
    """Extract an interval in milliseconds from a JSON body and/or query."""
    sources: list[tuple[str, Any]] = []
    for key in (
        "interval_ms",
        "intervalMs",
        "interval_millis",
        "interval",
        "period_ms",
        "periodMs",
        "period",
        "sample_interval_ms",
        "sampling_interval_ms",
        "interval_s",
        "interval_sec",
        "interval_seconds",
        "seconds",
    ):
        if key in data and data[key] is not None:
            sources.append((key, data[key]))
    if query:
        for key in ("interval_ms", "intervalMs", "interval", "period_ms", "interval_s", "seconds"):
            if key in query and query[key] != "":
                sources.append((key, query[key]))
    if not sources:
        return None
    key, raw = sources[0]
    # Keys whose name explicitly denotes seconds scale the numeric value.
    if key in ("interval_s", "interval_sec", "interval_seconds", "seconds") and isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return float(raw) * 1000.0
    return parse_duration_ms(raw)


# --------------------------------------------------------------------------- #
# Domain objects
# --------------------------------------------------------------------------- #

@dataclass
class Beat:
    no: int
    deadline_ns: int
    state: str = "pending"  # pending | sampled | missed
    sampled_at_ns: Optional[int] = None
    resolved_at_ns: Optional[int] = None
    value_c: Optional[float] = None
    reason: Optional[str] = None


@dataclass
class Gear:
    no: int
    interval_ns: int
    anchor_ns: int
    closed_ns: Optional[int] = None
    next_beat: int = 1
    beats: dict[int, Beat] = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        if self.beats is None:
            self.beats = {}

    def deadline_ns_for(self, beat_no: int) -> int:
        return self.anchor_ns + beat_no * self.interval_ns

    def due_count(self, now_ns: int) -> int:
        """Number of beats whose deadline is at or before ``now_ns``."""
        if now_ns < self.anchor_ns:
            return 0
        return (now_ns - self.anchor_ns) // self.interval_ns


# --------------------------------------------------------------------------- #
# Engine
# --------------------------------------------------------------------------- #

class SamplingEngine:
    """Thread-safe sampling/diagnostic state machine driven by a timer thread."""

    def __init__(self, default_interval_ms: float = 1000.0) -> None:
        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        self._stop = False
        self.default_interval_ns = ms_to_ns(default_interval_ms)
        self._process_start_ns = mono_ns()

        self.session_id = 0
        self.t0_ns: Optional[int] = None
        self.wall_started_at: Optional[str] = None
        self.state: str = "idle"  # idle | running | paused
        self.gears: list[Gear] = []
        self.current: Optional[Gear] = None
        self.events: list[dict[str, Any]] = []
        self.samples: list[dict[str, Any]] = []

        self._scheduler = threading.Thread(
            target=self._scheduler_loop, name="chamber-timer", daemon=True
        )
        self._scheduler.start()

        # A live default session makes the service useful immediately after
        # `docker compose up`; callers replace it with POST /api/start.
        self.start(default_interval_ms)

    # ------------------------------------------------------------------ #
    # Validation / small helpers
    # ------------------------------------------------------------------ #

    @staticmethod
    def _validated_interval_ns(interval_ms: Optional[float]) -> int:
        if interval_ms is None:
            raise EngineError("interval_ms is required (positive milliseconds)")
        if isinstance(interval_ms, bool):
            raise EngineError("interval must be a positive number, not a boolean")
        try:
            value = float(interval_ms)
        except (TypeError, ValueError) as exc:
            raise EngineError("interval must be a positive number of milliseconds") from exc
        if not math.isfinite(value) or value <= 0:
            raise EngineError("interval must be a positive number of milliseconds")
        if value > MAX_INTERVAL_MS:
            raise EngineError(f"interval too large (max {MAX_INTERVAL_MS / 1000 / 60 / 60:.0f} h)")
        return ms_to_ns(value)

    @classmethod
    def _interval_to_ns(cls, value: Any) -> int:
        if isinstance(value, str):
            value = parse_duration_ms(value)
        return cls._validated_interval_ns(value)

    def _require_session_locked(self) -> None:
        if self.current is None or self.t0_ns is None:
            raise EngineError("no sampling session; call POST /api/sampling/start first", 409)

    def _rel_ms(self, ns: Optional[int]) -> Optional[float]:
        if ns is None or self.t0_ns is None:
            return None
        return round((ns - self.t0_ns) / 1_000_000.0, 3)

    def _add_event_locked(self, kind: str, **fields: Any) -> dict[str, Any]:
        event: dict[str, Any] = {
            "seq": len(self.events) + 1,
            "type": kind,
            "t_ms": self._rel_ms(mono_ns()),
            "wall_utc": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
        }
        event.update(fields)
        self.events.append(event)
        if len(self.events) > MAX_EVENTS:
            del self.events[: len(self.events) - MAX_EVENTS]
        return event

    def _read_temperature_c(self, gear_no: int, beat_no: int, now_ns: int) -> float:
        """Simulated chamber probe reading (deterministic, no hardware needed)."""
        elapsed_s = (now_ns - self.t0_ns) / 1_000_000_000.0 if self.t0_ns else 0.0
        slow_drift = 0.8 * math.sin(elapsed_s / 7.0 + gear_no * 0.6)
        probe_pattern = ((gear_no * 13 + beat_no * 29) % 11) * 0.02 - 0.10
        return round(25.0 + slow_drift + probe_pattern, 3)

    def _record_sample_locked(self, g: Gear, beat: Beat, now_ns: int) -> None:
        beat.state = "sampled"
        beat.sampled_at_ns = now_ns
        beat.reason = None
        beat.value_c = self._read_temperature_c(g.no, beat.no, now_ns)
        self.samples.append(
            {
                "session_id": self.session_id,
                "gear": g.no,
                "beat": beat.no,
                "t_ms": self._rel_ms(now_ns),
                "deadline_ms": self._rel_ms(beat.deadline_ns),
                "value_c": beat.value_c,
            }
        )
        if len(self.samples) > MAX_SAMPLES:
            del self.samples[: len(self.samples) - MAX_SAMPLES]

    # ------------------------------------------------------------------ #
    # Scheduler (the real timer-driven sampling loop)
    # ------------------------------------------------------------------ #

    def _scheduler_loop(self) -> None:
        """Wake at every beat deadline of the running gear and sample it.

        The wait timeout is recomputed from absolute beat deadlines, so timer
        drift cannot accumulate. Control operations notify the condition and
        cause an immediate recomputation.
        """
        while True:
            with self._cond:
                if self._stop:
                    return
                if self.state != "running" or self.current is None:
                    # Paused / idle: the schedule still advances on the clock,
                    # but no samples are taken until resume resolves backlog.
                    self._cond.wait(timeout=0.25)
                    continue

                g = self.current
                now = mono_ns()
                deadline = g.deadline_ns_for(g.next_beat)
                if now < deadline:
                    self._cond.wait(timeout=max(0.0005, (deadline - now) / 1_000_000_000.0))
                    continue

                # The timer for beat g.next_beat has expired -> take one sample.
                beat = g.beats.get(g.next_beat)
                if beat is None:
                    beat = Beat(no=g.next_beat, deadline_ns=deadline)
                    g.beats[g.next_beat] = beat
                self._record_sample_locked(g, beat, mono_ns())
                g.next_beat += 1

    # ------------------------------------------------------------------ #
    # Control operations (invoked by the HTTP layer)
    # ------------------------------------------------------------------ #

    def start(self, interval_ms: Any = None) -> dict[str, Any]:
        if interval_ms is None:
            interval_ns = self.default_interval_ns
        else:
            interval_ns = self._interval_to_ns(interval_ms)
        with self._lock:
            self.session_id += 1
            now = mono_ns()
            self.t0_ns = now
            self.wall_started_at = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
            self.state = "running"
            gear = Gear(no=1, interval_ns=interval_ns, anchor_ns=now, next_beat=1)
            self.gears = [gear]
            self.current = gear
            self.events = []
            self.samples = []
            self._add_event_locked(
                "session_start",
                gear=1,
                interval_ms=ns_to_ms(interval_ns),
                note="first beat due one interval after session start",
            )
            self._cond.notify_all()
            return self._snapshot_locked()

    def pause(self) -> dict[str, Any]:
        with self._lock:
            self._require_session_locked()
            if self.state != "paused":
                self.state = "paused"
                self._add_event_locked("pause", gear=self.current.no)  # type: ignore[union-attr]
                self._cond.notify_all()
            return self._snapshot_locked()

    def resume(self) -> dict[str, Any]:
        with self._lock:
            self._require_session_locked()
            resolution: Optional[dict[str, Any]] = None
            if self.state == "paused":
                now = mono_ns()
                resolution = self._resolve_backlog_locked(self.current, now)  # type: ignore[arg-type]
                self.state = "running"
                self._add_event_locked(
                    "resume",
                    gear=self.current.no,  # type: ignore[union-attr]
                    **resolution,
                )
                self._cond.notify_all()
            return self._snapshot_locked()

    def shift(self, interval_ms: Any) -> dict[str, Any]:
        interval_ns = self._interval_to_ns(interval_ms)
        with self._lock:
            self._require_session_locked()
            now = mono_ns()
            old = self.current  # type: ignore[assignment]
            closed = self._close_gear_locked(old, now)
            new_gear = Gear(
                no=old.no + 1,
                interval_ns=interval_ns,
                anchor_ns=now,
                next_beat=1,
            )
            self.gears.append(new_gear)
            self.current = new_gear
            self._add_event_locked(
                "shift",
                from_gear=old.no,
                to_gear=new_gear.no,
                interval_ms=ns_to_ms(interval_ns),
                accepted_elapsed_ms=self._rel_ms(now),
                old_due_count=closed["due_count"],
                old_newly_missed=closed["missed_beats"],
                sampling_state_at_acceptance=self.state,
                note="new gear first beat due one new interval after acceptance",
            )
            self._cond.notify_all()
            return self._snapshot_locked()

    def reset(self) -> dict[str, Any]:
        with self._lock:
            self.session_id += 1
            self.t0_ns = None
            self.wall_started_at = None
            self.state = "idle"
            self.gears = []
            self.current = None
            self.events = []
            self.samples = []
            self._add_event_locked("reset")
            self._cond.notify_all()
            return self._snapshot_locked()

    def shutdown(self) -> None:
        with self._cond:
            self._stop = True
            self._cond.notify_all()

    # ------------------------------------------------------------------ #
    # Transition rules
    # ------------------------------------------------------------------ #

    def _close_gear_locked(self, g: Gear, now_ns: int) -> dict[str, Any]:
        """Finalize a gear at shift acceptance.

        Every beat with deadline <= acceptance time that has no sample is
        recorded as missed (``gear_shift``).
        """
        due_n = g.due_count(now_ns)
        newly_missed: list[int] = []
        for n in range(1, due_n + 1):
            beat = g.beats.get(n)
            if beat is None:
                beat = Beat(no=n, deadline_ns=g.deadline_ns_for(n))
                g.beats[n] = beat
            if beat.state == "sampled":
                continue
            if beat.state == "pending":
                beat.state = "missed"
                beat.reason = "gear_shift"
                beat.resolved_at_ns = now_ns
                newly_missed.append(n)
            # already "missed" (e.g. an earlier resume backlog) stays missed
        g.closed_ns = now_ns
        return {"due_count": due_n, "missed_beats": newly_missed}

    def _resolve_backlog_locked(self, g: Gear, now_ns: int) -> dict[str, Any]:
        """Resume rule: one sample to the latest due beat; rest are missed."""
        due_n = g.due_count(now_ns)
        first_pending = g.next_beat
        if due_n < first_pending:
            return {"backlog_size": 0, "sampled_beat": None, "missed_beats": []}

        missed_beats: list[int] = []
        # All earlier due backlog beats are lost forever.
        for n in range(first_pending, due_n):
            beat = g.beats.get(n)
            if beat is None:
                beat = Beat(no=n, deadline_ns=g.deadline_ns_for(n))
                g.beats[n] = beat
            if beat.state == "pending":
                beat.state = "missed"
                beat.reason = "resume_backlog"
                beat.resolved_at_ns = now_ns
            missed_beats.append(n)

        # Exactly one sample, attributed to the latest due beat.
        latest = due_n
        beat = g.beats.get(latest)
        if beat is None:
            beat = Beat(no=latest, deadline_ns=g.deadline_ns_for(latest))
            g.beats[latest] = beat
        self._record_sample_locked(g, beat, now_ns)
        g.next_beat = latest + 1

        return {
            "backlog_size": due_n - first_pending + 1,
            "sampled_beat": latest,
            "missed_beats": missed_beats,
        }

    # ------------------------------------------------------------------ #
    # Read-only snapshots
    # ------------------------------------------------------------------ #

    def report(self) -> dict[str, Any]:
        with self._lock:
            return self._snapshot_locked()

    def health(self) -> dict[str, Any]:
        with self._lock:
            return {
                "ok": True,
                "service": SERVICE_NAME,
                "version": __version__,
                "state": self.state,
                "session_active": self.current is not None,
                "session_id": self.session_id,
                "current_gear": self.current.no if self.current is not None else None,
                "gear_count": len(self.gears),
                "monotonic_ms": round((mono_ns() - self._process_start_ns) / 1_000_000.0, 3),
            }

    def events(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(e) for e in self.events]

    def samples(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(s) for s in self.samples]

    def _snapshot_locked(self) -> dict[str, Any]:
        now = mono_ns()
        return {
            "ok": True,
            "service": SERVICE_NAME,
            "version": __version__,
            "time": {
                "monotonic_ms": round((now - self._process_start_ns) / 1_000_000.0, 3),
                "wall_utc": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            },
            "session": {
                "id": self.session_id,
                "active": self.t0_ns is not None,
                "state": self.state,
                "started_at": self.wall_started_at,
                "elapsed_ms": self._rel_ms(now),
                "sample_count": len(self.samples),
            },
            "current_gear": self.current.no if self.current is not None else None,
            "gears": [self._gear_snapshot_locked(g, now) for g in self.gears],
            "events": [dict(e) for e in self.events],
        }

    def _gear_snapshot_locked(self, g: Gear, now_ns: int) -> dict[str, Any]:
        closed = g.closed_ns is not None
        watermark = g.closed_ns if closed else now_ns  # type: ignore[assignment]
        due_n = g.due_count(watermark)

        sampled: list[int] = []
        pending: list[int] = []
        missed: list[int] = []
        beats_out: list[dict[str, Any]] = []

        for n in range(1, due_n + 1):
            beat = g.beats.get(n)
            deadline = g.deadline_ns_for(n)
            if beat is None:
                state = "pending"
                value_c = None
                sampled_at = None
                resolved_at = None
                reason = None
            else:
                state = beat.state
                value_c = beat.value_c
                sampled_at = beat.sampled_at_ns
                resolved_at = beat.resolved_at_ns
                reason = beat.reason

            beats_out.append(
                {
                    "beat": n,
                    "beat_no": n,
                    "deadline_ms": self._rel_ms(deadline),
                    "state": state,
                    "due": True,
                    "sampled_at_ms": self._rel_ms(sampled_at),
                    "resolved_at_ms": self._rel_ms(resolved_at),
                    "value_c": value_c,
                    "reason": reason,
                }
            )
            if state == "sampled":
                sampled.append(n)
            elif state == "missed":
                missed.append(n)
            else:
                pending.append(n)

        upcoming: Optional[dict[str, Any]] = None
        scheduled: list[dict[str, Any]] = []
        if not closed:
            for k in range(1, MAX_SCHEDULED_PREVIEW + 1):
                n = due_n + k
                dl = g.deadline_ns_for(n)
                entry = {
                    "beat": n,
                    "beat_no": n,
                    "deadline_ms": self._rel_ms(dl),
                    "due_in_ms": round((dl - now_ns) / 1_000_000.0, 3),
                    "state": "scheduled",
                    "due": False,
                }
                scheduled.append(entry)
                if k == 1:
                    upcoming = dict(entry)

        return {
            "gear": g.no,
            "gear_no": g.no,
            "id": g.no,
            "interval_ms": ns_to_ms(g.interval_ns),
            "anchor_ms": self._rel_ms(g.anchor_ns),
            "closed_ms": self._rel_ms(g.closed_ns),
            "status": "closed" if closed else "active",
            # The three diagnostic buckets requested by the spec.
            "sampled": sampled,
            "pending": pending,
            "missed": missed,
            # Explicit aliases for callers that prefer *_beats naming.
            "sampled_beats": list(sampled),
            "pending_beats": list(pending),
            "missed_beats": list(missed),
            "waiting": list(pending),
            "upcoming": upcoming,
            "scheduled": scheduled,
            "counts": {"sampled": len(sampled), "pending": len(pending), "missed": len(missed)},
            "beats": beats_out,
        }
