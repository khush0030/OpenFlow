"""Offline fallback: local whisper.cpp STT and Ollama cleanup ([local])."""
import numpy as np

import llm
import local_stt
from transcribe import Transcriber, TranscribeOptions
from sarvam import STTResult

ON = {"local": {"enabled": True}}


def test_off_by_default():
    assert local_stt.from_config({}) is None
    assert llm.make_local_provider({}) is None


def test_request_fields():
    w = local_stt.LocalWhisper()
    assert w.request("transcribe", "hi-IN")["language"] == "hi"
    assert w.request("codemix", None)["language"] == "auto"
    t = w.request("translate", "hi-IN")
    assert t["translate"] == "true"
    assert "Oltaflock" in w.request("transcribe", "en-IN", ["Oltaflock"])["prompt"]


def test_local_is_last_cleanup_fallback():
    out = llm.fallback_providers(ON, exclude="groq", find_key=lambda *a: None)
    assert [p.name for p in out] == ["local"]
    assert out[0].model == "qwen3:8b"


def test_cleanup_provider_local():
    assert llm.make_cleanup_provider({"cleanup": {"provider": "local"}, **ON},
                                     find_key=lambda *a: None).name == "local"
    assert llm.make_cleanup_provider({"cleanup": {"provider": "local"}},
                                     find_key=lambda *a: None).name == "sarvam"


class FakeLocal:
    name = "local"

    def transcribe(self, wav, **kw):
        return STTResult(transcript="offline words")


def test_stt_chain_ends_at_local(monkeypatch):
    t = Transcriber(fallback=None, local=lambda: FakeLocal())

    def down(*a, **k):
        raise ConnectionError("no network")
    monkeypatch.setattr(t, "_upload", down)
    audio = (np.ones(16000, dtype=np.float32) * 0.2)
    r = t.transcribe_detailed(audio, TranscribeOptions(silence_threshold=None))
    assert r.transcript == "offline words"
    assert t.last_path == "local"


LOCAL = {"local": {"mode": "local"}}


def test_mode_reading():
    assert local_stt.mode({}) == "cloud"
    assert local_stt.mode({"local": {"enabled": True}}) == "fallback"
    assert local_stt.mode(LOCAL) == "local"


def test_local_only_never_uses_cloud_llm():
    key = lambda *a: "k"
    assert llm.make_cleanup_provider(LOCAL, find_key=key).name == "local"
    assert llm.fallback_providers(LOCAL, exclude="local", find_key=key) == []


def test_local_only_stt_skips_cloud(monkeypatch):
    t = Transcriber(fallback=lambda: 1 / 0, local=lambda: FakeLocal(),
                    local_only=lambda: True)
    monkeypatch.setattr(t, "_upload", lambda *a: 1 / 0)
    assert t.begin_stream() is None
    audio = (np.ones(16000, dtype=np.float32) * 0.2)
    r = t.transcribe_detailed(audio, TranscribeOptions(silence_threshold=None))
    assert (r.transcript, t.last_path) == ("offline words", "local")
