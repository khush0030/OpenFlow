"""Local speech-to-text: the last step of the STT chain, for when the cloud
is down or the Mac is offline (transcribe.Transcriber).

Talks to a whisper.cpp `whisper-server` on this Mac ([local] stt_url,
default http://127.0.0.1:8178). Audio never leaves the machine. Off unless
[local] enabled = true. Its verbose_json answer has Groq's shape, so
groq_stt.parse reads it.

Same language gaps as Groq Whisper (groq_stt): translit gives Devanagari,
codemix (Hinglish) gives one script.
"""
from __future__ import annotations

from typing import Any

from sarvam import STTResult, _http
import groq_stt

DEFAULT_URL = "http://127.0.0.1:8178"


class LocalSTTError(RuntimeError):
    pass


class LocalWhisper:
    name = "local"

    def __init__(self, url: str = DEFAULT_URL, timeout: float = 20.0) -> None:
        self.url = url.rstrip("/")
        self.timeout = timeout

    def request(self, mode: str, language_code: str | None,
                keyterms=()) -> dict[str, str]:
        """whisper-server form fields for a Saaras mode + language. Pure."""
        data = {"response_format": "verbose_json", "temperature": "0"}
        if mode == "translate":
            data["translate"] = "true"
            data["language"] = "auto"
        else:
            data["language"] = groq_stt._iso639(language_code) or "auto"
        prompt = groq_stt._prompt(keyterms)
        if prompt:
            data["prompt"] = prompt
        return data

    def transcribe(self, wav: bytes, *, mode: str = "transcribe",
                   language_code: str | None = None, keyterms=()) -> STTResult:
        data = self.request(mode, language_code, keyterms)
        try:
            resp = _http().post(f"{self.url}/inference", data=data,
                                files={"file": ("clip.wav", wav, "audio/wav")},
                                timeout=self.timeout)
        except Exception as e:
            raise LocalSTTError(f"local whisper not reachable at {self.url}: {e}") from e
        if resp.status_code >= 400:
            raise LocalSTTError(f"local whisper {resp.status_code}: {resp.text[:300]}")
        try:
            body = resp.json()
        except Exception as e:
            raise LocalSTTError(f"local whisper returned non-JSON: {resp.text[:200]}") from e
        if isinstance(body, dict) and body.get("error"):
            raise LocalSTTError(f"local whisper: {body['error']}")
        return groq_stt.parse(body)


def settings(cfg: dict | None) -> dict[str, Any]:
    from config import DEFAULTS
    return {**DEFAULTS["local"], **((cfg or {}).get("local") or {})}


MODES = ("cloud", "fallback", "local")


def mode(cfg: dict | None) -> str:
    """[local] mode; a legacy enabled = true with no mode reads as fallback."""
    l = (cfg or {}).get("local") or {}
    m = str(l.get("mode") or "").strip().lower()
    if m in MODES:
        return m
    return "fallback" if l.get("enabled") else "cloud"


def enabled(cfg: dict | None) -> bool:
    return mode(cfg) != "cloud"


def local_only(cfg: dict | None) -> bool:
    return mode(cfg) == "local"


def from_config(cfg: dict | None) -> LocalWhisper | None:
    """The local STT [local] allows, or None (off)."""
    if not enabled(cfg):
        return None
    return LocalWhisper(str(settings(cfg).get("stt_url") or DEFAULT_URL))
