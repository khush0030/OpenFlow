"""events.jsonl (events.py), restart reasons, errors.log cap, hang events."""
from __future__ import annotations

import json
import logging
import os
import threading
import time

import pytest

import events
import hang_watch
import openflow_logger
import supervisor as sv


def lines(path=None):
    p = path or events.events_path()
    return [json.loads(l) for l in p.read_text().splitlines()]


# -- the log ------------------------------------------------------------------

def test_emit_appends_one_json_line_per_event():
    assert events.emit("take", app="Notes", outcome="pasted", words=3)
    assert events.emit("hang", probe="main loop", seconds=9.0)
    got = lines()
    assert [e["type"] for e in got] == ["take", "hang"]
    assert got[0]["app"] == "Notes" and got[0]["words"] == 3
    assert isinstance(got[0]["ts"], float)


def test_emit_never_writes_transcript_text():
    events.emit("take", text="secret", raw="secret raw", final="Secret.",
                transcript="secret", words=1)
    (ev,) = lines()
    assert "secret" not in events.events_path().read_text().lower()
    assert ev["words"] == 1


def test_emit_never_raises(monkeypatch, tmp_path):
    blocker = tmp_path / "a-file"
    blocker.write_text("x")
    monkeypatch.setattr(events, "_dir_override", blocker / "sub")   # can't mkdir under a file
    assert events.emit("take", outcome="pasted") is False

    class Weird:
        def __str__(self):
            raise RuntimeError("no")
    monkeypatch.setattr(events, "_dir_override", tmp_path)
    assert events.emit("take", thing=Weird()) is False             # unserialisable: dropped
    assert events.emit("take", ok=1) is True
    assert events.short_error(Weird()) == "?"


def test_emit_is_thread_safe():
    def burst(i):
        for j in range(50):
            events.emit("take", i=i, j=j, pad="x" * 200)
    ts = [threading.Thread(target=burst, args=(i,)) for i in range(8)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert len(lines()) == 400                  # every line whole and parseable


def test_rotates_at_the_cap_keeping_one_backup(monkeypatch):
    monkeypatch.setattr(events, "MAX_BYTES", 2000)
    for i in range(60):
        events.emit("take", i=i, pad="x" * 60)
    p = events.events_path()
    backup = p.with_name(p.name + ".1")
    assert backup.exists() and p.stat().st_size < 2000 + 200
    assert not p.with_name(p.name + ".2").exists()
    got = events.read()
    assert [e["i"] for e in got] == sorted(e["i"] for e in got)   # backup first: oldest first
    assert got[-1]["i"] == 59


def test_read_skips_bad_lines_and_filters():
    p = events.events_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text('{"ts": 1, "type": "take"}\nnot json\n[1]\n{"ts": 5, "type": "hang"}\n')
    assert [e["type"] for e in events.read()] == ["take", "hang"]
    assert [e["type"] for e in events.read(since=2)] == ["hang"]
    assert [e["type"] for e in events.read(kinds=["take"])] == ["take"]
    assert events.read(p.with_name("missing.jsonl")) == []


def test_short_error():
    assert events.short_error(TimeoutError("read timed out")) == "TimeoutError: read timed out"
    assert events.short_error(RuntimeError()) == "RuntimeError"
    assert len(events.short_error("x" * 500)) == events.ERROR_MAX
    from failover import AllFailed
    err = AllFailed({"upload": TimeoutError("read timed out"), "groq": RuntimeError("no key")})
    text = events.short_error(err)
    assert text == ("STT failed: upload TimeoutError, groq RuntimeError — "
                    "upload: read timed out; groq: no key")
    import health_report
    assert health_report.reason_of({"error": text}) == \
        "STT failed: upload TimeoutError, groq RuntimeError"
    assert health_report.reason_of({"error": "TimeoutError: x"}) == "TimeoutError"
    assert health_report.reason_of({"error": "microphone would not open: X"}) == \
        "microphone would not open"


# -- how the previous run ended -----------------------------------------------

def test_first_start_then_clean_then_unclean():
    assert events.daemon_started(pid=10)["previous_exit"] == events.FIRST_RUN
    events.mark_clean_exit("quit")
    prev = events.daemon_started(pid=11)
    assert prev["previous_exit"] == events.CLEAN and prev["how"] == "quit"
    assert prev["previous_pid"] == 10
    # pid 11 never wrote a clean exit: crashed, force-quit, killed…
    prev = events.daemon_started(pid=12)
    assert prev["previous_exit"] == events.UNCLEAN and prev["previous_pid"] == 11
    starts = events.read(kinds=[events.DAEMON_START])
    assert [e["previous_exit"] for e in starts] == ["first_run", "clean", "unclean"]
    assert "unclean" in events.describe_exit(prev)


def test_restart_reason_round_trip():
    events.mark_running(pid=20)
    assert events.record_restart("widget", "not answering for 20s", pid=20)
    prev = events.daemon_started(pid=21)
    assert prev["previous_exit"] == "restarted_by:widget:not answering for 20s"
    assert prev["restart"]["pid"] == 20
    assert events.describe_exit(prev) == \
        "killed and restarted by widget (pid 20): not answering for 20s"
    assert not (events.events_dir() / events.LAST_RESTART).exists()   # consumed
    (ev,) = events.read(kinds=[events.DAEMON_START])
    assert ev["previous_exit"].startswith("restarted_by:widget")
    # …and the run after that has no note left
    events.mark_clean_exit()
    assert events.daemon_started()["previous_exit"] == events.CLEAN


def test_a_relaunch_after_a_clean_exit_stays_clean_and_never_hides_a_kill():
    events.mark_clean_exit("quit")
    events.record_restart("guard", sv.GONE_WHY, action=events.RELAUNCHED)
    assert events.previous_exit()["previous_exit"] == events.CLEAN

    events.mark_running()
    events.record_restart("guard", sv.GONE_WHY, action=events.RELAUNCHED)
    assert events.previous_exit()["previous_exit"] == f"restarted_by:guard:{sv.GONE_WHY}"

    events.record_restart("widget", "not answering for 20s", pid=5)
    assert not events.record_restart("widget", sv.GONE_WHY, action=events.RELAUNCHED)
    assert events.previous_exit()["restart"]["action"] == events.KILLED


def test_a_stale_restart_note_is_ignored():
    events.mark_running()
    events.record_restart("widget", "not answering for 20s", pid=5)
    later = time.time() + events.RESTART_FRESH_S + 60
    assert events.previous_exit(now=later)["previous_exit"] == events.UNCLEAN


def test_restart_files_never_raise(monkeypatch, tmp_path):
    blocker = tmp_path / "f"
    blocker.write_text("x")
    monkeypatch.setattr(events, "_dir_override", blocker / "sub")
    events.mark_running()
    events.mark_clean_exit()
    assert events.record_restart("widget", "x") is False
    assert events.previous_exit()["previous_exit"] == events.FIRST_RUN
    assert events.daemon_started()["previous_exit"] == events.FIRST_RUN


def test_daemon_start_line_in_the_log(monkeypatch):
    import daemon as dm
    printed = []
    monkeypatch.setattr(dm, "print", lambda *a, **k: printed.append(" ".join(map(str, a))),
                        raising=False)
    events.mark_running(pid=30)
    sv.note_restart("guard", "not answering for 20s", pid=30)
    dm._note_daemon_start()
    assert printed == ["[daemon] previous run ended: killed and restarted by guard (pid 30): "
                       "not answering for 20s"]


def test_daemon_shutdown_marks_a_clean_exit():
    import daemon as dm
    d = object.__new__(dm.Daemon)
    d._stop_evt = threading.Event()
    d._pump_wake = threading.Event()
    events.mark_running(pid=40)
    d.shutdown()
    assert events.previous_exit()["previous_exit"] == events.CLEAN


# -- supervisors say why --------------------------------------------------------

class _Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


def _restarter(info, notes, launched=True):
    clock = _Clock()
    hang = sv.HangWatch(clock)
    r = sv.Restarter(hang, clock=clock, daemon=lambda: info[0],
                     launch=lambda force=False: launched,
                     kill=lambda pid: True, killable=lambda i: i is not None,
                     run_async=lambda fn: fn())
    return r, clock, hang


def test_the_widget_notes_a_kill_for_a_hang():
    info = [sv.LockInfo(4242, 0.0)]
    r, clock, hang = _restarter(info, [])
    hang.note(False)
    clock.t += sv.HANG_S + 1
    r.watch()
    prev = events.previous_exit()
    assert prev["restart"] == {"who": "widget", "why": "not answering for 20s",
                               "pid": 4242, "action": "killed"}


def test_the_widget_notes_a_relaunch_and_takes_it_back_when_it_didnt_launch():
    info = [None]
    events.mark_running()
    r, clock, _ = _restarter(info, [])
    r.poll()
    clock.t += 3
    r.poll()                                    # relaunches
    assert events.previous_exit()["previous_exit"] == f"restarted_by:widget:{sv.GONE_WHY}"

    r, clock, _ = _restarter(info, [], launched=False)
    r.poll()
    clock.t += 3
    r.poll()
    assert not (events.events_dir() / events.LAST_RESTART).exists()


def test_the_guard_notes_why():
    notes = []
    note = lambda who, why, pid=None, action="killed": notes.append((who, why, pid, action))  # noqa: E731
    clock = _Clock()

    def sleep(s):
        clock.t += s
    out = sv.supervise_once(daemon=lambda: sv.LockInfo(7, 0.0), probe=lambda: False,
                            launch=lambda force=False: True, kill=lambda pid: True,
                            killable=lambda i: True, quit_marker=lambda: False,
                            clock=clock, sleep=sleep, note=note)
    assert out == "restarted"
    assert notes == [("guard", "not answering for 20s", 7, "killed")]
    notes.clear()
    sv.supervise_once(daemon=lambda: None, launch=lambda force=False: True,
                      quit_marker=lambda: False, note=note)
    assert notes == [("guard", sv.GONE_WHY, None, "relaunched")]


# -- errors.log is capped -------------------------------------------------------

def test_cap_file_keeps_one_backup(tmp_path):
    p = tmp_path / "errors.log"
    p.write_text("a" * 100)
    assert not openflow_logger.cap_file(p, max_bytes=200)
    p.write_text("b" * 300)
    assert openflow_logger.cap_file(p, max_bytes=200)
    assert not p.exists() and (tmp_path / "errors.log.1").read_text() == "b" * 300
    p.write_text("c" * 300)
    assert openflow_logger.cap_file(p, max_bytes=200)
    assert (tmp_path / "errors.log.1").read_text() == "c" * 300      # one backup only
    assert not (tmp_path / "errors.log.2").exists()
    assert not openflow_logger.cap_file(tmp_path / "missing", max_bytes=1)


def test_error_handler_rotates_at_its_cap_and_follows_other_rotations(tmp_path):
    p = tmp_path / "errors.log"
    h = openflow_logger._SharedRotatingFileHandler(p, maxBytes=500, backupCount=1,
                                                   encoding="utf-8")
    log = logging.getLogger("openflow.test_errors_cap")
    log.propagate = False
    log.addHandler(h)
    try:
        for i in range(40):
            log.error("line %d %s", i, "x" * 40)
        assert p.stat().st_size <= 600
        assert (tmp_path / "errors.log.1").exists()
        assert not (tmp_path / "errors.log.2").exists()
        # Another process rotated it: we write to the fresh file, not the backup.
        os.replace(p, tmp_path / "errors.log.1")
        log.error("after the other rotation")
        assert "after the other rotation" in p.read_text()
    finally:
        log.removeHandler(h)
        h.close()


def test_the_real_error_log_is_capped_at_2mb_one_backup():
    openflow_logger._ensure_configured()
    (err,) = [h for h in logging.getLogger("openflow").handlers
              if isinstance(h, openflow_logger._SharedRotatingFileHandler)]
    assert err.maxBytes == 2 * 1024 * 1024 and err.backupCount == 1


def test_faulthandler_install_caps_and_follows_rotation(monkeypatch, tmp_path):
    import faulthandler
    p = tmp_path / "errors.log"
    p.write_bytes(b"x" * (openflow_logger.ERROR_LOG_MAX_BYTES + 1))
    monkeypatch.setattr(openflow_logger, "_ERROR_LOG", p)
    monkeypatch.setattr(hang_watch, "_fault_file", None)
    was_enabled = faulthandler.is_enabled()
    try:
        assert hang_watch.install_faulthandler()
        assert (tmp_path / "errors.log.1").exists()          # capped before opening
        assert not hang_watch.refresh_faulthandler()         # same file: nothing to do
        os.replace(p, tmp_path / "errors.log.1")             # the logger rotated it
        assert hang_watch.refresh_faulthandler()
        assert p.exists()
    finally:
        if hasattr(hang_watch.signal, "SIGUSR1"):
            faulthandler.unregister(hang_watch.signal.SIGUSR1)
        if not was_enabled:
            faulthandler.disable()
        if hang_watch._fault_file is not None:
            hang_watch._fault_file.close()


# -- hangs ----------------------------------------------------------------------

def test_a_stall_and_its_recovery_are_hang_events():
    stuck = {"s": None}
    probe = hang_watch.Probe("pipeline worker", lambda: stuck["s"], limit_s=8.0)
    dog = hang_watch.Watchdog([probe], dump=lambda text: None, sampler=None)
    stuck["s"] = 9.0
    dog.check()
    stuck["s"] = 15.5
    dog.check()                                 # same stall: no second event
    stuck["s"] = None
    dog.check()
    got = events.read(kinds=[events.HANG])
    assert [(e["probe"], e["phase"], e["seconds"]) for e in got] == [
        ("pipeline worker", "stuck", 9.0), ("pipeline worker", "recovered", 15.5)]
