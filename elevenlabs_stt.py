"""ElevenLabs realtime speech-to-text (Scribe v2 Realtime) over a WebSocket.

Opt-in alternative to Sarvam's stream ([stt] stream_provider = "elevenlabs"):
the same StreamingSession interface as stream_stt.py (start / feed / end /
finish / abort / matches / finals, on_partial / on_final, keyterms), so the
daemon and transcribe.Transcriber treat it the same, and the Sarvam upload
and Groq Whisper fallbacks still back it up when it fails.

Protocol (https://elevenlabs.io/docs/api-reference/speech-to-text/v-1-speech-to-text-realtime,
checked 2026-11-16):
- wss://api.elevenlabs.io/v1/speech-to-text/realtime?model_id=scribe_v2_realtime
  &audio_format=pcm_16000&commit_strategy=manual[&language_code=en]
  [&keyterms=A&keyterms=B]   (keyterms repeated; realtime: <= 50, <= 20 chars)
- auth header `xi-api-key`.
- client sends {"message_type": "input_audio_chunk", "audio_base_64": ...,
  "commit": bool, "sample_rate": 16000}; docs: 0.1-1 s chunks.
- server sends session_started, partial_transcript, committed_transcript
  (text), and errors whose message_type names them (auth_error,
  commit_throttled, quota_exceeded, ...; field `error`).
- a commit needs >= 0.3 s of uncommitted audio, else commit_throttled and
  the session is closed (probed 2026-11-16); an empty chunk with
  commit=true is accepted.
- without a manual commit the server commits by itself after ~36 s of
  audio, so a long take can have several committed transcripts.

ElevenLabs doesn't translate: Sarvam's translate mode (Hindi speech ->
English text) has no equivalent, so a translate take is streamed with
language_code "en" (the speaker is English-dominant) and Hindi-only modes
stay on Sarvam (`supports`).
"""
from __future__ import annotations

import base64
import json
import queue
import threading
from typing import Any, Callable
from urllib.parse import urlencode

import numpy as np

import stream_stt
from sarvam import STTResult
from stream_stt import (
    GATE_PAD_S,
    StreamError,
    _pcm16,
    available,  # noqa: F401  (same client library)
    join_finals,
    realtime_language,
)

REALTIME_URL = "wss://api.elevenlabs.io/v1/speech-to-text/realtime"
DEFAULT_MODEL = "scribe_v2_realtime"
API_KEY_ENV = "OPENFLOW_ELEVENLABS_API_KEY"
KEYRING_USER = "elevenlabs_api_key"

CONNECT_TIMEOUT_S = 4.0
FINISH_TIMEOUT_S = 2.0
# Nothing is sent before the gate opens; keep the session alive meanwhile.
PING_EVERY_S = 5.0
# Docs: "Send audio chunks of 0.1 - 1 second in length".
SEND_MIN_S = 0.1
# A commit with less uncommitted audio than 0.3 s is refused and closes the
# session; pad a very short take with silence up to this.
MIN_COMMIT_S = 0.35
KEYTERMS_MAX = 50
KEYTERM_MAX_CHARS = 20

# Refusals that won't fix themselves on the next take.
_REJECT_TYPES = {"auth_error", "unaccepted_terms", "invalid_request", "quota_exceeded"}
_REJECT_HTTP = {400, 401, 403}
_ERROR_TYPES = {
    "error", "auth_error", "quota_exceeded", "commit_throttled", "unaccepted_terms",
    "rate_limited", "queue_overflow", "resource_exhausted",
    "session_time_limit_exceeded", "input_error", "invalid_request",
    "chunk_size_exceeded", "insufficient_audio_activity", "transcriber_error",
}

# Modes ElevenLabs can serve (it transcribes; it doesn't translate or
# transliterate).
_MODES = {"transcribe", "verbatim", "translate"}


def el_language(language_code: str | None, mode: str) -> str | None:
    """The ElevenLabs language_code for a take, or None for auto-detect.
    Translate means "English out": stream as English."""
    if mode == "translate":
        return "en"
    code = realtime_language(language_code)
    if code == "auto":
        return None
    return code.split("-")[0].lower() or None


def supports(language_code: str | None, mode: str) -> bool:
    """True if ElevenLabs can stream this take; else Sarvam keeps it.
    Translate only from auto/English: Hindi -> English needs Sarvam."""
    if mode not in _MODES:
        return False
    if mode == "translate":
        return realtime_language(language_code) == "auto" or str(language_code).startswith("en")
    return True


def clean_keyterms(keyterms) -> list[str]:
    """Realtime keyterms: at most 50, each at most 20 characters."""
    out: list[str] = []
    for term in keyterms or ():
        term = str(term).strip()
        if term and len(term) <= KEYTERM_MAX_CHARS and term not in out:
            out.append(term)
        if len(out) >= KEYTERMS_MAX:
            break
    return out


_END = object()


class ElevenLabsStreamingSession:
    provider = "elevenlabs"

    def __init__(
        self,
        *,
        api_key: str,
        model: str = DEFAULT_MODEL,
        language_code: str | None = None,
        mode: str = "transcribe",
        sample_rate: int = 16000,
        silence_threshold: float | None = None,
        on_partial: Callable[[str], None] | None = None,
        on_final: Callable[[list[str]], None] | None = None,
        keyterms: tuple[str, ...] | list[str] = (),
        connect: Callable[[str, dict[str, str], float], Any] | None = None,
        url: str = REALTIME_URL,
        no_verbatim: bool = False,
    ) -> None:
        # no_verbatim: ElevenLabs drops fillers ("uh", "um") and false starts
        # itself. Its raw stream keeps every one (67 in 50 takes vs Sarvam's
        # 7, eval 2026-11-16), which the Verbatim tone would paste.
        self.no_verbatim = no_verbatim
        self.language_code = language_code
        self.mode = mode
        self.sample_rate = sample_rate
        self.on_partial = on_partial
        self.on_final = on_final
        self.keyterms = tuple(keyterms or ())
        self._api_key = api_key
        self._model = model
        self._connect = connect
        self._url = url
        self._threshold = silence_threshold or 0.0
        self._pad = int(GATE_PAD_S * sample_rate)
        self._held: list[np.ndarray] = []
        self._held_n = 0
        self._open = self._threshold <= 0
        self._q: queue.Queue = queue.Queue()
        self._ws = None
        self._finals: list[str] = []
        self._session_id: str | None = None
        self._error: StreamError | None = None
        self._ended = threading.Event()
        self._closed = False
        self._ending = False
        self._committed = False                 # our manual commit is sent
        self._sent = 0                          # audio messages sent
        self._sent_samples = 0
        self._thread: threading.Thread | None = None

    # -- caller side --------------------------------------------------------

    def start(self) -> "ElevenLabsStreamingSession":
        self._thread = threading.Thread(target=self._run, name="stt-stream-el", daemon=True)
        self._thread.start()
        return self

    def matches(self, language_code: str | None, mode: str) -> bool:
        return (realtime_language(language_code) == realtime_language(self.language_code)
                and mode == self.mode)

    def feed(self, block: np.ndarray) -> None:
        """A mic block (float32). Called from the audio callback: no I/O."""
        if self._closed or self._ending or self._ended.is_set():
            return
        if not self._open:
            x = np.asarray(block, dtype=np.float32).reshape(-1)
            rms = float(np.sqrt(np.mean(x * x))) if x.size else 0.0
            if rms < self._threshold:
                self._held.append(x)
                self._held_n += x.size
                while self._held and self._held_n - self._held[0].size >= self._pad:
                    self._held_n -= self._held.pop(0).size
                return
            self._open = True
            for held in self._held:
                self._q.put(held)
            self._held = []
            self._held_n = 0
        self._q.put(block)

    def end(self) -> None:
        """Key-up: send what's left and commit now; finish() then waits."""
        if self._closed or self._ending or self._error is not None or not self._open:
            return
        self._ending = True
        self._q.put(_END)

    def finish(self, timeout: float = FINISH_TIMEOUT_S) -> STTResult:
        if self._closed:
            raise StreamError("stream already closed")
        self._closed = True
        if self._error is not None:
            raise self._error
        if not self._open:
            self.abort()
            raise StreamError("nothing above the silence threshold was streamed")
        if not self._ending:
            self._ending = True
            self._q.put(_END)
        if not self._ended.wait(timeout):
            self.abort()
            raise StreamError(f"no ElevenLabs transcript {timeout:.1f}s after key-up")
        if self._error is not None:
            raise self._error
        return STTResult(transcript=join_finals(self.finals()),
                         language_code=el_language(self.language_code, self.mode),
                         request_id=self._session_id)

    def finals(self) -> list[str]:
        return list(self._finals)

    def abort(self) -> None:
        self._closed = True
        self._fail(StreamError("aborted"))
        self._q.put(_END)
        self._close_quietly_async()

    # -- worker side --------------------------------------------------------

    def _close_quietly_async(self) -> None:
        ws = self._ws
        if ws is not None:
            threading.Thread(target=self._close_quietly, args=(ws,),
                             name="stt-stream-el-close", daemon=True).start()

    def _fail(self, err: StreamError) -> None:
        if self._error is None and not self._ended.is_set():
            self._error = err
        self._ended.set()

    @staticmethod
    def _close_quietly(ws) -> None:
        try:
            ws.close()
        except Exception:
            pass

    def url(self) -> str:
        params: list[tuple[str, str]] = [
            ("model_id", self._model),
            ("audio_format", f"pcm_{self.sample_rate}"),
            ("commit_strategy", "manual"),
        ]
        lang = el_language(self.language_code, self.mode)
        if lang:
            params.append(("language_code", lang))
        if self.no_verbatim:
            params.append(("no_verbatim", "true"))
        params += [("keyterms", t) for t in clean_keyterms(self.keyterms)]
        return f"{self._url}?{urlencode(params)}"

    def _chunk(self, audio: np.ndarray | None, commit: bool) -> str:
        data = b"" if audio is None or audio.size == 0 else _pcm16(audio)
        return json.dumps({
            "message_type": "input_audio_chunk",
            "audio_base_64": base64.b64encode(data).decode("ascii"),
            "commit": commit,
            "sample_rate": self.sample_rate,
        })

    def _run(self) -> None:
        try:
            # Looked up per call, so tests' guard on stream_stt applies here too.
            connect = self._connect or stream_stt._ws_connect
            ws = connect(self.url(), {"xi-api-key": self._api_key}, CONNECT_TIMEOUT_S)
        except Exception as e:
            status = getattr(getattr(e, "response", None), "status_code", None)
            self._fail(StreamError(f"ElevenLabs connect failed: {e}",
                                   rejected=status in _REJECT_HTTP))
            return
        self._ws = ws
        if self._ended.is_set():
            self._close_quietly(ws)
            return
        threading.Thread(target=self._receive, args=(ws,), name="stt-stream-el-rx",
                         daemon=True).start()
        min_send = max(1, int(SEND_MIN_S * self.sample_rate))
        pending: list[np.ndarray] = []
        pending_n = 0

        def take_pending() -> np.ndarray | None:
            nonlocal pending, pending_n
            if not pending:
                return None
            audio = np.concatenate([np.asarray(b, dtype=np.float32).reshape(-1)
                                    for b in pending])
            pending, pending_n = [], 0
            return audio

        def send(audio: np.ndarray | None, commit: bool = False) -> None:
            ws.send(self._chunk(audio, commit))
            self._sent += 1
            self._sent_samples += 0 if audio is None else int(audio.size)

        try:
            while not self._ended.is_set():
                try:
                    item = self._q.get(timeout=PING_EVERY_S)
                except queue.Empty:
                    # Keep-alive: what's pending, or a beat of silence.
                    audio = take_pending()
                    send(audio if audio is not None
                         else np.zeros(min_send, dtype=np.float32))
                    continue
                if item is _END:
                    if self._ended.is_set():
                        return
                    audio = take_pending()
                    short = int(MIN_COMMIT_S * self.sample_rate) - self._sent_samples \
                        - (0 if audio is None else audio.size)
                    if short > 0:       # a commit under 0.3 s closes the session
                        audio = np.concatenate([
                            audio if audio is not None else np.zeros(0, np.float32),
                            np.zeros(short, dtype=np.float32)])
                    self._committed = True
                    send(audio, commit=True)
                    return
                pending.append(item)
                pending_n += int(np.size(item))
                if pending_n >= min_send:
                    send(take_pending())
        except Exception as e:
            self._fail(StreamError(f"ElevenLabs send failed: {e}"))
            self._close_quietly(ws)

    def _receive(self, ws) -> None:
        try:
            for raw in ws:
                try:
                    msg = json.loads(raw)
                except (TypeError, ValueError):
                    continue
                if not isinstance(msg, dict):
                    continue
                kind = msg.get("message_type")
                if kind == "partial_transcript":
                    if self.on_partial is not None:
                        try:
                            self.on_partial(str(msg.get("text") or ""))
                        except Exception:
                            pass
                elif kind == "committed_transcript":
                    text = str(msg.get("text") or "").strip()
                    if text:
                        self._finals.append(text)
                        if self.on_final is not None:
                            try:
                                self.on_final(self.finals())
                            except Exception:
                                pass
                    # Ours is the last commit; one arriving after it is the
                    # take's end (a server auto-commit at ~36 s still in
                    # flight at key-up could be mistaken for it: rare).
                    if self._committed:
                        self._ended.set()
                        break
                elif kind == "session_started":
                    self._session_id = msg.get("session_id")
                elif kind == "insufficient_audio_activity" and self._committed:
                    self._ended.set()           # nothing more said: finals so far
                    break
                elif kind == "warning":
                    print(f"[stream] ElevenLabs warning: {msg.get('warning')}", flush=True)
                elif kind in _ERROR_TYPES:
                    self._fail(StreamError(f"ElevenLabs {kind}: {msg.get('error')}",
                                           rejected=kind in _REJECT_TYPES))
                    break
        except Exception as e:
            self._fail(StreamError(f"ElevenLabs receive failed: {e}"))
        else:
            if not self._ended.is_set():
                self._fail(StreamError("ElevenLabs stream closed before the transcript"))
        finally:
            self._close_quietly(ws)


def find_key(cfg: dict | None = None, find=None) -> str | None:
    """OPENFLOW_ELEVENLABS_API_KEY (or [stt] elevenlabs_api_key_env) from the
    environment or ~/.openflow/.env. The Keychain only with OPENFLOW_KEYCHAIN=1
    (sarvam.lookup_api_key), never by default."""
    env = ((cfg or {}).get("stt") or {}).get("elevenlabs_api_key_env") or API_KEY_ENV
    if find is None:
        from sarvam import find_api_key as find
    try:
        return find(env, KEYRING_USER)
    except Exception:
        return None
