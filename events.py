"""What happened, one JSON line at a time: ~/.openflow/events.jsonl.

openflow.log is free text for reading a single take; this is the record
the Health page (ui/hub/pages/health.py) counts from: one `take` line per
finished dictation with its outcome, one `daemon_start` per launch saying
how the previous run ended, plus `hang`, `stt_fallback` and `mic_busy`.

Rules:
  * emit() never raises and is safe from any thread (one lock, one append).
  * The file rotates at MAX_BYTES to events.jsonl.1 (one backup kept).
  * No transcript text, ever: takes carry word counts. Fields named like
    text are dropped before writing (_TEXT_FIELDS).

Restart reasons (how the previous run ended):
  * The daemon writes run-state.json {"state": "running"} at start and
    {"state": "clean"} on an orderly quit (mark_clean_exit). Still
    "running" at the next start means that run ended without one: a
    crash, a kill, a force quit, power loss.
  * Whoever kills or relaunches a daemon (the widget's Restarter, the
    LaunchAgent guard, a launch that found it hung: supervisor.py, cli.py)
    first writes last-restart.json with who and why (record_restart). The
    next start reads and removes it, so its daemon_start event says
    "restarted_by:<who>:<why>".
"""
from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Iterable

MAX_BYTES = 5 * 1024 * 1024
FILENAME = "events.jsonl"
RUN_STATE = "run-state.json"
LAST_RESTART = "last-restart.json"
# A restart note older than this is from a launch that never came up.
RESTART_FRESH_S = 15 * 60
ERROR_MAX = 160                  # chars of an error reason

# Event types.
TAKE = "take"
DAEMON_START = "daemon_start"
HANG = "hang"
STT_FALLBACK = "stt_fallback"
MIC_BUSY = "mic_busy"

# Take outcomes ("discarded:<why>" carries its reason).
PASTED, CARD, FAILED, CANCELLED, DISCARDED = "pasted", "card", "failed", "cancelled", "discarded"

# previous_exit values (besides "restarted_by:<who>:<why>").
CLEAN, UNCLEAN, FIRST_RUN = "clean", "unclean", "first_run"
KILLED, RELAUNCHED = "killed", "relaunched"

_TEXT_FIELDS = frozenset({"text", "raw", "final", "transcript", "selection", "instruction"})

# Tests point this at a throwaway dir (tests/conftest.py).
_dir_override: Path | None = None
_lock = threading.Lock()


def events_dir() -> Path:
    if _dir_override is not None:
        return Path(_dir_override)
    import config
    return Path(config.CONFIG_DIR)


def events_path() -> Path:
    return events_dir() / FILENAME


def short_error(err: object, limit: int = ERROR_MAX) -> str:
    """A one-line reason: "TimeoutError: read timed out", cut to `limit`.
    The STT chain's AllFailed (failover.py) names each step's error type
    first, "STT failed: upload TimeoutError, groq HTTPError — …", so
    failures group by what broke (health_report.reason_of)."""
    try:
        steps = getattr(err, "errors", None)
        if isinstance(err, BaseException) and isinstance(steps, dict) and steps:
            head = "STT failed: " + ", ".join(f"{k} {type(v).__name__}" for k, v in steps.items())
            detail = "; ".join(f"{k}: {v}" for k, v in steps.items())
            text = " ".join(f"{head} — {detail}".split())
        elif isinstance(err, BaseException):
            msg = str(err).strip()
            text = type(err).__name__ + (f": {msg}" if msg else "")
        else:
            text = str(err)
        text = " ".join(text.split())
        return text if len(text) <= limit else text[: limit - 1] + "…"
    except Exception:
        return "?"


def _rotate(path: Path) -> None:
    try:
        if path.stat().st_size < MAX_BYTES:
            return
    except OSError:
        return
    try:
        os.replace(path, path.with_name(path.name + ".1"))
    except OSError:
        pass


def emit(kind: str, **fields) -> bool:
    """Append one event. True once written; never raises."""
    try:
        rec = {"ts": round(time.time(), 3), "type": kind}
        for k, v in fields.items():
            if k in _TEXT_FIELDS or k in ("ts", "type"):
                continue
            rec[k] = v
        line = json.dumps(rec, default=str, ensure_ascii=False, separators=(",", ":")) + "\n"
        path = events_path()
        with _lock:
            path.parent.mkdir(parents=True, exist_ok=True)
            _rotate(path)
            with open(path, "a", encoding="utf-8") as f:
                f.write(line)
        return True
    except Exception:
        return False


def read(path: Path | str | None = None, since: float | None = None,
         kinds: Iterable[str] | None = None) -> list[dict]:
    """Events oldest first, the .1 backup included. Bad lines are skipped;
    a missing file reads as none. Never raises."""
    base = Path(path) if path is not None else events_path()
    wanted = set(kinds) if kinds is not None else None
    out: list[dict] = []
    for p in (base.with_name(base.name + ".1"), base):
        try:
            with open(p, encoding="utf-8", errors="replace") as f:
                lines = f.readlines()
        except OSError:
            continue
        for line in lines:
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            if not isinstance(ev, dict):
                continue
            if wanted is not None and ev.get("type") not in wanted:
                continue
            try:
                if since is not None and float(ev.get("ts") or 0) < since:
                    continue
            except (TypeError, ValueError):
                continue
            out.append(ev)
    return out


# -- how the previous run ended ----------------------------------------------
def _read_json(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _write_json(path: Path, data: dict) -> bool:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(data), encoding="utf-8")
        os.replace(tmp, path)
        return True
    except OSError:
        return False


def record_restart(who: str, why: str, pid: int | None = None,
                   action: str = KILLED) -> bool:
    """A supervisor is about to kill (`action` "killed") or start
    ("relaunched") a daemon: say who and why, for the next daemon_start.
    A fresh "killed" note is never replaced by a "relaunched" one (the
    widget kills, then relaunches once the socket drops). Never raises."""
    try:
        path = events_dir() / LAST_RESTART
        if action != KILLED:
            old = _read_json(path)
            if (old and old.get("action") == KILLED
                    and time.time() - float(old.get("ts") or 0) < RESTART_FRESH_S):
                return False
        return _write_json(path, {"ts": round(time.time(), 3), "who": who, "why": why,
                                  "pid": pid, "action": action})
    except Exception:
        return False


def forget_restart() -> None:
    """The launch a note was written for didn't happen."""
    try:
        (events_dir() / LAST_RESTART).unlink()
    except OSError:
        pass


def mark_running(pid: int | None = None) -> None:
    try:
        _write_json(events_dir() / RUN_STATE, {
            "state": "running", "pid": pid or os.getpid(), "started": round(time.time(), 3)})
    except Exception:
        pass


def mark_clean_exit(how: str = "quit") -> None:
    """Orderly quit / shutdown: the next start says "clean". Never raises."""
    try:
        path = events_dir() / RUN_STATE
        prev = _read_json(path) or {}
        _write_json(path, {"state": CLEAN, "how": how, "pid": prev.get("pid") or os.getpid(),
                           "started": prev.get("started"), "ended": round(time.time(), 3)})
    except Exception:
        pass


def previous_exit(now: float | None = None) -> dict:
    """How the run before this one ended, from run-state.json and
    last-restart.json (consumed: removed). Never raises.

    {"previous_exit": "clean" | "unclean" | "first_run" |
                      "restarted_by:<who>:<why>",
     "clean": bool | None, "restart": {...} | None,
     "previous_pid": int | None, "previous_started": float | None,
     "how": str | None}"""
    out = {"previous_exit": FIRST_RUN, "clean": None, "restart": None,
           "previous_pid": None, "previous_started": None, "how": None}
    try:
        now = time.time() if now is None else now
        d = events_dir()
        state = _read_json(d / RUN_STATE)
        note = _read_json(d / LAST_RESTART)
        forget_restart()
        if note is not None:
            try:
                # -1 s: the note's ts is rounded to the ms, so one written a
                # moment ago can read as a hair in the future.
                fresh = -1.0 <= now - float(note.get("ts") or 0) < RESTART_FRESH_S
            except (TypeError, ValueError):
                fresh = False
            if fresh:
                out["restart"] = {k: note.get(k) for k in ("who", "why", "pid", "action")}
        if state is not None:
            out["clean"] = state.get("state") == CLEAN
            out["previous_pid"] = state.get("pid")
            out["previous_started"] = state.get("started")
            out["how"] = state.get("how")
            out["previous_exit"] = CLEAN if out["clean"] else UNCLEAN
        rs = out["restart"]
        if rs and (rs.get("action") == KILLED or out["clean"] is False):
            out["previous_exit"] = f"restarted_by:{rs.get('who') or '?'}:{rs.get('why') or '?'}"
    except Exception:
        pass
    return out


def describe_exit(prev: dict) -> str:
    """The openflow.log line's wording for previous_exit()."""
    what = prev.get("previous_exit") or UNCLEAN
    if what == CLEAN:
        how = prev.get("how")
        return f"clean ({how})" if how else "clean"
    if what == FIRST_RUN:
        return "no record (first run with event logging)"
    if what == UNCLEAN:
        return ("unclean: no clean exit recorded (crash, force quit, kill or power loss)"
                + (f", pid {prev['previous_pid']}" if prev.get("previous_pid") else ""))
    rs = prev.get("restart") or {}
    pid = f" (pid {rs['pid']})" if rs.get("pid") else ""
    verb = "killed and restarted" if rs.get("action") == KILLED else "relaunched"
    unclean = "" if prev.get("clean") is not False or rs.get("action") == KILLED \
        else " after it ended without a clean exit"
    return f"{verb} by {rs.get('who') or '?'}{pid}: {rs.get('why') or '?'}{unclean}"


def daemon_started(pid: int | None = None) -> dict:
    """Start-up: work out how the last run ended, log a daemon_start event
    and mark this run as running. Returns previous_exit(). Never raises."""
    prev = previous_exit()
    try:
        emit(DAEMON_START, pid=pid or os.getpid(), **prev)
    finally:
        mark_running(pid)
    return prev
