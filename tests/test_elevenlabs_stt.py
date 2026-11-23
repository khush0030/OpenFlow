"""elevenlabs_stt.py + Transcriber's [stt] stream_provider = "elevenlabs"
path. The WebSocket is faked: no network (conftest also refuses real
connects through stream_stt._ws_connect)."""
from __future__ import annotations

import base64
import json
import os
import queue
import sys
import time
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import numpy as np
import pytest

import elevenlabs_stt as el
import keys
import transcribe as tr
from sarvam import STTResult
from stream_stt import StreamError

SR = 16000
BLOCK = 256                        # 16 ms, the recorder's block
LOUD = np.full(BLOCK, 0.1, dtype=np.float32)
QUIET = np.zeros(BLOCK, dtype=np.float32)


class FakeWS:
    """ElevenLabs double: records chunks; on a commit replies with the
    scripted committed transcripts (or whatever `on_commit` returns)."""

    def __init__(self, finals=("hello world",), on_commit=None, script=()):
        self.sent: list[dict] = []
        self.inbox: queue.Queue = queue.Queue()
        self.closed = False
        self.finals = finals
        self.on_commit = on_commit
        for msg in ({"message_type": "session_started", "session_id": "sess-1",
                     "config": {}}, *script):
            self.inbox.put(json.dumps(msg))

    def send(self, data):
        if self.closed:
            raise ConnectionError("closed")
        msg = json.loads(data)
        self.sent.append(msg)
        if msg.get("commit"):
            replies = self.on_commit(self) if self.on_commit else [
                {"message_type": "committed_transcript", "text": t} for t in self.finals]
            for r in replies:
                self.inbox.put(json.dumps(r))

    def push(self, msg):
        self.inbox.put(json.dumps(msg))

    def __iter__(self):
        while True:
            item = self.inbox.get()
            if item is None:
                return
            if isinstance(item, Exception):
                raise item
            yield item

    def close(self):
        self.closed = True
        self.inbox.put(None)

    def samples(self) -> int:
        return sum(len(base64.b64decode(m["audio_base_64"])) // 2 for m in self.sent)


def connector(ws, record=None):
    def connect(url, headers, timeout):
        if record is not None:
            record.append((url, headers))
        return ws
    return connect


def session(ws, record=None, **kw):
    kw.setdefault("silence_threshold", 0.01)
    return el.ElevenLabsStreamingSession(api_key="xi-key", connect=connector(ws, record),
                                         **kw).start()


def wait_for(cond, timeout=2.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.005)
    return False


# -- protocol -----------------------------------------------------------------

def test_url_auth_and_params():
    rec = []
    ws = FakeWS()
    s = session(ws, rec, language_code="unknown", mode="translate",
                keyterms=("OpenFlow", "Promunch", "a name much longer than twenty"))
    s.feed(LOUD)
    s.finish()
    url, headers = rec[0]
    assert headers == {"xi-api-key": "xi-key"}
    u = urlparse(url)
    assert f"{u.scheme}://{u.netloc}{u.path}" == el.REALTIME_URL
    q = parse_qs(u.query)
    assert q["model_id"] == ["scribe_v2_realtime"]
    assert q["audio_format"] == ["pcm_16000"]
    assert q["commit_strategy"] == ["manual"]
    assert q["language_code"] == ["en"]               # translate -> English out
    assert q["keyterms"] == ["OpenFlow", "Promunch"]   # repeated; > 20 chars dropped


def test_auto_language_sends_no_language_code():
    rec = []
    s = session(FakeWS(), rec, language_code=None, mode="transcribe")
    s.feed(LOUD)
    s.finish()
    assert "language_code" not in parse_qs(urlparse(rec[0][0]).query)


def test_streams_chunks_and_commits_once_at_the_end():
    ws = FakeWS(finals=("hello world",))
    s = session(ws)
    for _ in range(20):                # 20 x 16 ms
        s.feed(LOUD)
    r = s.finish()
    assert isinstance(r, STTResult)
    assert r.transcript == "hello world" and r.request_id == "sess-1"
    chunks = [m for m in ws.sent if m["message_type"] == "input_audio_chunk"]
    assert all(m["sample_rate"] == SR for m in chunks)
    assert [m["commit"] for m in chunks].count(True) == 1 and chunks[-1]["commit"]
    # 100 ms chunks while talking (the docs' 0.1-1 s), the rest with the commit
    assert all(len(base64.b64decode(m["audio_base_64"])) // 2 >= 1600 for m in chunks[:-1])


def test_short_take_is_padded_to_a_valid_commit():
    ws = FakeWS()
    s = session(ws)
    s.feed(LOUD)                        # 16 ms of speech
    s.finish()
    # < 0.3 s uncommitted audio closes the session (commit_throttled)
    assert ws.samples() >= int(0.3 * SR)


def test_silence_gate_holds_leading_silence():
    ws = FakeWS()
    s = session(ws)
    for _ in range(100):                 # 1.6 s of silence
        s.feed(QUIET)
    for _ in range(30):
        s.feed(LOUD)
    s.finish()
    pad = int(el.GATE_PAD_S * SR)
    assert ws.samples() <= pad + 30 * BLOCK + BLOCK


def test_silent_take_never_commits():
    ws = FakeWS()
    s = session(ws)
    s.feed(QUIET)
    with pytest.raises(StreamError):
        s.finish()
    assert not any(m.get("commit") for m in ws.sent)


def test_auto_commits_before_ours_are_joined_and_reported():
    ws = FakeWS(finals=("and the last part.",))
    seen = []
    s = session(ws, on_final=lambda finals: seen.append(list(finals)))
    s.feed(LOUD)
    ws.push({"message_type": "committed_transcript", "text": "First part"})
    assert wait_for(lambda: seen)
    r = s.finish()
    assert r.transcript == "First part and the last part."
    assert seen[-1] == ["First part", "and the last part."]


def test_partials_go_to_on_partial():
    ws = FakeWS()
    parts = []
    s = session(ws, on_partial=parts.append)
    s.feed(LOUD)
    ws.push({"message_type": "partial_transcript", "text": "hel"})
    assert wait_for(lambda: parts == ["hel"])
    s.finish()


def test_end_commits_before_finish():
    ws = FakeWS()
    s = session(ws)
    s.feed(LOUD)
    s.end()
    assert wait_for(lambda: any(m.get("commit") for m in ws.sent))
    s.feed(LOUD)                         # after key-up: not sent
    assert s.finish().transcript == "hello world"


@pytest.mark.parametrize("kind,rejected", [
    ("auth_error", True), ("quota_exceeded", True), ("invalid_request", True),
    ("rate_limited", False), ("commit_throttled", False), ("transcriber_error", False),
])
def test_errors_fail_the_stream(kind, rejected):
    ws = FakeWS(on_commit=lambda ws: [{"message_type": kind, "error": "nope"}])
    s = session(ws)
    s.feed(LOUD)
    with pytest.raises(StreamError) as e:
        s.finish()
    assert e.value.rejected is rejected


def test_insufficient_audio_after_commit_ends_with_what_was_heard():
    ws = FakeWS(on_commit=lambda ws: [{"message_type": "insufficient_audio_activity",
                                       "error": "no speech"}])
    s = session(ws)
    s.feed(LOUD)
    assert s.finish().transcript == ""


def test_no_transcript_in_time_times_out():
    ws = FakeWS(on_commit=lambda ws: [])
    s = session(ws)
    s.feed(LOUD)
    with pytest.raises(StreamError):
        s.finish(timeout=0.1)


def test_connect_failure_and_abort():
    def boom(url, headers, timeout):
        raise OSError("offline")
    s = el.ElevenLabsStreamingSession(api_key="k", connect=boom).start()
    s.feed(LOUD)
    with pytest.raises(StreamError):
        s.finish()
    ws = FakeWS()
    s = session(ws)
    s.feed(LOUD)
    s.abort()
    assert wait_for(lambda: ws.closed)
    with pytest.raises(StreamError):
        s.finish()


def test_supports_and_language():
    assert el.supports("unknown", "translate") and el.supports(None, "transcribe")
    assert el.supports("en-IN", "verbatim")
    assert not el.supports("hi-IN", "translate")          # Hindi -> English: Sarvam
    assert not el.supports("hi-IN", "translit") and not el.supports("unknown", "codemix")
    assert el.el_language("en-IN", "transcribe") == "en"
    assert el.el_language("unknown", "transcribe") is None


# -- Transcriber wiring -------------------------------------------------------

@pytest.fixture
def batch(monkeypatch):
    calls = []

    def fake(wav, **kw):
        calls.append(kw.get("mode"))
        return STTResult(transcript="from batch")
    monkeypatch.setattr(tr, "speech_to_text", fake)
    monkeypatch.setattr(tr, "resolve_api_key", lambda env: "k")
    monkeypatch.setattr(tr, "print", lambda *a, **k: None, raising=False)
    return calls


AUDIO = np.full(SR, 0.1, dtype=np.float32)
OPTS = tr.TranscribeOptions(language_code="unknown", mode="translate", silence_threshold=0.01)


def el_transcriber(**kw):
    return tr.Transcriber(stream_provider="elevenlabs", elevenlabs_key=lambda: "xi-key", **kw)


def test_default_provider_is_sarvam(batch):
    t = tr.Transcriber(elevenlabs_key=lambda: "xi-key")
    s = t.begin_stream(OPTS, connect=connector(FakeWS()))
    assert getattr(s, "provider", "sarvam") == "sarvam"
    s.abort()


def test_elevenlabs_stream_wins(batch):
    t = el_transcriber()
    ws = FakeWS(finals=("from eleven",))
    s = t.begin_stream(OPTS, connect=connector(ws))
    assert s.provider == "elevenlabs"
    s.feed(LOUD)
    assert t.transcribe(AUDIO, OPTS, stream=s) == "from eleven"
    assert batch == [] and t.last_path == "stream"


def test_elevenlabs_failure_falls_back_to_the_upload(batch):
    t = el_transcriber()
    ws = FakeWS(on_commit=lambda ws: [{"message_type": "transcriber_error", "error": "x"}])
    s = t.begin_stream(OPTS, connect=connector(ws))
    s.feed(LOUD)
    assert t.transcribe(AUDIO, OPTS, stream=s) == "from batch"
    assert batch == ["translate"]


def test_elevenlabs_refusal_moves_the_run_to_sarvam_streaming(batch):
    t = el_transcriber()
    ws = FakeWS(script=[{"message_type": "auth_error", "error": "bad key"}])
    s = t.begin_stream(OPTS, connect=connector(ws))
    s.feed(LOUD)
    assert t.transcribe(AUDIO, OPTS, stream=s) == "from batch"
    nxt = t.begin_stream(OPTS, connect=connector(FakeWS()))
    assert getattr(nxt, "provider", "sarvam") == "sarvam"
    nxt.abort()
    t.set_stream_provider("sarvam")
    t.set_stream_provider("elevenlabs")   # a config change re-arms it
    again = t.begin_stream(OPTS, connect=connector(FakeWS()))
    assert again.provider == "elevenlabs"
    again.abort()


@pytest.mark.parametrize("key,opts", [
    (None, OPTS),                                                     # no key
    ("xi-key", tr.TranscribeOptions(language_code="hi-IN", mode="translit")),
])
def test_sarvam_streams_when_elevenlabs_cannot(batch, key, opts):
    t = tr.Transcriber(stream_provider="elevenlabs", elevenlabs_key=lambda: key)
    s = t.begin_stream(opts, connect=connector(FakeWS()))
    assert s is not None and getattr(s, "provider", "sarvam") == "sarvam"
    s.abort()


def test_streaming_off_turns_elevenlabs_off_too(batch):
    t = el_transcriber(streaming=False)
    assert t.begin_stream(OPTS, connect=connector(FakeWS())) is None


# -- key + config -------------------------------------------------------------

def test_key_comes_from_the_openflow_env_name(monkeypatch):
    asked = []

    def find(env, user):
        asked.append((env, user))
        return "xi"
    assert el.find_key({}, find=find) == "xi"
    assert asked == [("OPENFLOW_ELEVENLABS_API_KEY", "elevenlabs_api_key")]


def test_key_is_read_at_launch_only_when_chosen():
    assert "elevenlabs" not in keys.fallback_refs({})
    refs = keys.fallback_refs({"stt": {"stream_provider": "elevenlabs"}})
    assert refs["elevenlabs"] == ("OPENFLOW_ELEVENLABS_API_KEY", "elevenlabs_api_key")


def test_config_default_is_sarvam():
    import config
    assert config.DEFAULTS["stt"]["stream_provider"] == "sarvam"


def test_no_verbatim_is_off_by_default_and_sent_when_set():
    for flag, want in ((False, None), (True, ["true"])):
        rec = []
        s = session(FakeWS(), rec, language_code="en-IN", mode="transcribe", no_verbatim=flag)
        s.feed(LOUD)
        s.finish()
        assert parse_qs(urlparse(rec[0][0]).query).get("no_verbatim") == want


def test_transcriber_passes_clean_to_the_session(monkeypatch):
    import transcribe as tr
    seen = {}

    class Fake:
        def __init__(self, **kw):
            seen.update(kw)

        def start(self):
            return self

    monkeypatch.setattr(tr.elevenlabs_stt, "ElevenLabsStreamingSession", Fake)
    t = tr.Transcriber(stream_provider="elevenlabs", elevenlabs_key=lambda: "k")
    t._begin_elevenlabs(tr.TranscribeOptions(language_code="en-IN", mode="transcribe"),
                        None, None, None)
    assert seen["no_verbatim"] is True                  # default: drop fillers
    t.set_stream_provider("elevenlabs", clean=False)
    t._begin_elevenlabs(tr.TranscribeOptions(language_code="en-IN", mode="transcribe"),
                        None, None, None)
    assert seen["no_verbatim"] is False
