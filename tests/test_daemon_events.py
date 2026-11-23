"""One `take` event per finished dictation, with the right outcome (events.py)."""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(__file__))

import numpy as np
import pytest

import daemon as dm
import events
from test_daemon_widget import AUDIO, FakeTranscriber, env, make_daemon  # noqa: F401 (fixture)


class Target:
    name = "Slack"
    ax_element = None


class StreamTranscriber(FakeTranscriber):
    """Takes the stream too, and says which chain step answered."""

    def __init__(self, result="hello world", path="stream"):
        super().__init__(result)
        self.last_path = path

    def transcribe(self, audio, opts, stream=None):
        return self.result


def stream_of(provider):
    return type("S", (), {"provider": provider, "abort": lambda self: None})()


def takes():
    return events.read(kinds=[events.TAKE])


def run_take(d, ctx=None):
    d._pipeline_worker(AUDIO, ctx or dm.RunContext(target=Target(), keyup_at=0.0, record_s=0.05),
                       d._flow.processing())


def test_a_pasted_take(env):
    d = make_daemon()
    d.transcriber = StreamTranscriber(result="hello there world", path="stream")
    run_take(d, dm.RunContext(target=Target(), keyup_at=0.0, record_s=0.05,
                              stream=stream_of("elevenlabs")))
    (ev,) = takes()
    assert ev["outcome"] == "pasted" and ev["paste_status"] == "pasted"
    assert ev["app"] == "Slack" and ev["words"] == 3 and ev["tone"] == "verbatim"
    assert ev["lang"] == "en" and ev["duration_s"] == 1.0 and ev["mode"] == "dictation"
    assert ev["stt_provider"] == "elevenlabs" and ev["stt_path"] == "stream"
    assert ev["error"] is None and ev["rerun"] is False
    assert {"stt", "cleanup", "paste", "total"} <= set(ev["timings"])
    # Never the words themselves.
    assert "hello" not in events.events_path().read_text()
    assert events.read(kinds=[events.STT_FALLBACK]) == []


def test_a_card_take(env, monkeypatch):
    monkeypatch.setattr(dm, "paste", lambda text, target=None, **kw: "clipboard")
    d = make_daemon()
    run_take(d)
    (ev,) = takes()
    assert ev["outcome"] == "card" and ev["paste_status"] == "clipboard"


def test_a_failed_take(env):
    d = make_daemon()
    d.transcriber = FakeTranscriber(error=TimeoutError("read timed out"))
    run_take(d)
    (ev,) = takes()
    assert ev["outcome"] == "failed"
    assert ev["error"] == "TimeoutError: read timed out"
    assert ev["paste_status"] is None and ev["words"] is None


def test_a_crash_after_the_paste_still_counts_as_pasted(env):
    d = make_daemon()

    class Boom:
        rows = []

        def add(self, **kw):
            raise RuntimeError("disk full")
    d.history = Boom()
    run_take(d)
    (ev,) = takes()
    assert ev["outcome"] == "pasted"


def test_a_crash_before_the_paste_is_a_failure(env):
    d = make_daemon()

    def boom(raw, **kw):
        raise ValueError("bad prompt")
    d._post_process = boom
    run_take(d)
    (ev,) = takes()
    assert ev["outcome"] == "failed" and ev["error"] == "ValueError: bad prompt"


def test_empty_transcript_is_discarded(env):
    d = make_daemon()
    d.transcriber = FakeTranscriber(result="  ")
    run_take(d)
    (ev,) = takes()
    assert ev["outcome"] == "discarded:empty_transcript"


def test_stream_that_lost_the_race_is_a_fallback(env):
    d = make_daemon()
    d.transcriber = StreamTranscriber(path="upload")
    run_take(d, dm.RunContext(target=Target(), keyup_at=0.0, record_s=0.05,
                              stream=stream_of("sarvam")))
    (fb,) = events.read(kinds=[events.STT_FALLBACK])
    assert fb["failed"] == "stream" and fb["won"] == "upload" and fb["provider"] == "sarvam"
    (ev,) = takes()
    assert ev["stt_path"] == "upload" and ev["outcome"] == "pasted"


def test_cancel_while_recording_is_cancelled(env):
    d = make_daemon()
    d.recorder.is_recording = True
    d._flow.recording_started()
    d._cancel_recording()
    (ev,) = takes()
    assert ev["outcome"] == "cancelled"


def test_cancel_while_processing_is_cancelled(env):
    d = make_daemon()
    run = d._flow.processing()
    d._flow.handle_action({"action": "cancel"})
    d._pipeline_worker(AUDIO, dm.RunContext(target=Target()), run)
    (ev,) = takes()
    assert ev["outcome"] == "cancelled" and ev["rerun"] is True


@pytest.mark.parametrize("audio,why", [
    (np.full(2000, 0.05, dtype=np.float32), "discarded:too_short"),
    (np.zeros(16000, dtype=np.float32), "discarded:no_input"),
])
def test_takes_with_nothing_to_transcribe_are_discarded(env, audio, why):
    d = make_daemon()
    d.recorder.audio = audio
    d.recorder.is_recording = True
    d._flow.recording_started()
    d.on_record_stop()
    (ev,) = takes()
    assert ev["outcome"] == why


def test_a_busy_mic_is_a_mic_busy_event(env, monkeypatch):
    d = make_daemon()

    class BusyRecorder:
        lingering = False

        def start(self):
            raise dm.MicBusy("in use by another app")
    d.recorder = BusyRecorder()
    d._drop_stream = lambda: None
    assert d._open_mic_for_take(0.0, 0.0) is False
    (ev,) = events.read(kinds=[events.MIC_BUSY])
    assert "in use" in ev["error"]
    assert takes() == []
