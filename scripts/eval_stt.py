"""Score speech-to-text providers on the user's own kept takes.

Synthetic `say` audio was not a valid benchmark (2026-10-18: every provider
failed the same garbled words), so this runs on real takes saved with
[history] keep_audio = true (~/.openflow/kept: <id>.wav + <id>.json).

    .venv/bin/python scripts/eval_stt.py transcribe                 # all providers, resumable
    .venv/bin/python scripts/eval_stt.py transcribe --only openai --env-file ../echobrief/.env
    .venv/bin/python scripts/eval_stt.py review                     # browser page: write what you said
    .venv/bin/python scripts/eval_stt.py score                      # word errors per provider

`live` is what the app actually pasted (the take's raw transcript, mostly
from the stream). Every other provider gets the same wav by upload.

Files (git-ignored, never committed):
    evals/runs/stt/<provider>.json   id -> {text, ms, error}
    evals/data/stt_refs.json         id -> {ref, skip}  (what was really said)

Sarvam runs one request at a time: more than ~3 in parallel hits
rate_limit_exceeded, which can fail a live dictation.
"""
from __future__ import annotations

import argparse
import html
import json
import os
import re
import sys
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# OPENFLOW_EVAL_KEPT: a frozen copy of the takes (the app keeps a rolling 50).
KEPT = Path(os.environ.get("OPENFLOW_EVAL_KEPT") or Path.home() / ".openflow" / "kept")
RUNS = ROOT / "evals" / "runs" / "stt"
REFS = ROOT / "evals" / "data" / "stt_refs.json"


# --- takes -------------------------------------------------------------------

def load_takes(kept: Path = KEPT) -> list[dict]:
    takes = []
    for meta in sorted(kept.glob("*.json")):
        wav = meta.with_suffix(".wav")
        if not wav.exists():
            continue
        j = json.loads(meta.read_text())
        takes.append({"id": meta.stem, "wav": wav, **j})
    return takes


def read_json(path: Path) -> dict:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {}


def write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1, ensure_ascii=False))
    tmp.replace(path)


def load_env_file(path: str) -> None:
    """KEY=value lines into os.environ (existing values win)."""
    for line in Path(path).expanduser().read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip("'\""))


# --- providers ---------------------------------------------------------------
# Each: (name, vendor, fn(wav_bytes, take) -> text). One thread per vendor.

def _sarvam(model: str, mode: str):
    import sarvam
    key = sarvam.resolve_api_key()

    def run(wav: bytes, take: dict) -> str:
        return sarvam.speech_to_text(wav, api_key=key, model=model, mode=mode,
                                     keyterms=take.get("keyterms") or None).transcript
    return run


def _groq(model: str):
    import groq_stt
    import config
    config.load_env()
    key = groq_stt.find_key(config.load())
    if not key:
        import keys
        key = keys.read_shared("openflow", groq_stt.KEYRING_USER)
    if not key:
        raise RuntimeError("no Groq key (OPENFLOW_GROQ_API_KEY or Keychain)")
    w = groq_stt.GroqWhisper(key, model=model)

    def run(wav: bytes, take: dict) -> str:
        return w.transcribe(wav, mode="transcribe", language_code="en-IN",
                            keyterms=take.get("keyterms") or ()).transcript
    return run


def _openai(model: str):
    from sarvam import _http
    key = os.environ.get("OPENAI_API_KEY")
    if not key:
        raise RuntimeError("no OPENAI_API_KEY (pass --env-file)")

    def run(wav: bytes, take: dict) -> str:
        r = _http().post("https://api.openai.com/v1/audio/transcriptions",
                         headers={"Authorization": f"Bearer {key}"},
                         data={"model": model, "language": "en", "response_format": "json"},
                         files={"file": ("clip.wav", wav, "audio/wav")}, timeout=60)
        r.raise_for_status()
        return r.json().get("text", "")
    return run


def _elevenlabs(model: str):
    from sarvam import _http
    key = os.environ.get("ELEVENLABS_API_KEY")
    if not key:
        raise RuntimeError("no ELEVENLABS_API_KEY (pass --env-file)")

    def run(wav: bytes, take: dict) -> str:
        r = _http().post("https://api.elevenlabs.io/v1/speech-to-text",
                         headers={"xi-api-key": key},
                         data={"model_id": model, "tag_audio_events": "false"},
                         files={"file": ("clip.wav", wav, "audio/wav")}, timeout=60)
        r.raise_for_status()
        return r.json().get("text", "")
    return run


def _elevenlabs_realtime(model: str, pace: float = 1.0, no_verbatim: bool = False):
    """The app's own elevenlabs_stt session over the real WebSocket: the wav
    goes out in 16 ms mic blocks at `pace` x real time (1.0 = as spoken),
    then end() (key-up) and finish(). Returns (text, ms from end-of-audio
    to the final transcript): the number comparable to Sarvam's live stream."""
    import wave
    import numpy as np
    import elevenlabs_stt
    key = os.environ.get("OPENFLOW_ELEVENLABS_API_KEY") or os.environ.get("ELEVENLABS_API_KEY")
    if not key:
        raise RuntimeError("no ELEVENLABS_API_KEY (pass --env-file)")
    block = 256

    def run(wav: bytes, take: dict):
        import io
        with wave.open(io.BytesIO(wav)) as w:
            sr = w.getframerate()
            pcm = np.frombuffer(w.readframes(w.getnframes()), dtype="<i2")
        audio = pcm.astype(np.float32) / 32768.0
        s = elevenlabs_stt.ElevenLabsStreamingSession(
            api_key=key, model=model,
            language_code=take.get("language_code"), mode=take.get("mode") or "translate",
            sample_rate=sr, silence_threshold=0.01,
            keyterms=tuple(take.get("keyterms") or ()), no_verbatim=no_verbatim).start()
        t0 = time.monotonic()
        for i in range(0, audio.size, block):
            due = t0 + (i / sr) / pace
            lag = due - time.monotonic()
            if lag > 0:
                time.sleep(lag)
            s.feed(audio[i:i + block])
        t_end = time.monotonic()
        s.end()
        result = s.finish(timeout=10.0)
        return result.transcript, round((time.monotonic() - t_end) * 1000)
    return run


def _soniox_realtime(model: str, pace: float = 1.0, translate_to: str | None = None):
    """Soniox real-time WebSocket, streamed exactly like elevenlabs-realtime:
    16 ms blocks at `pace` x real time, the same silence gate (0.01 RMS, 0.25 s
    pre-roll), sent in >= 0.1 s chunks; at end of audio the rest goes out with
    {"type": "finalize"} and ms = end of audio -> the <fin> token (all audio
    final). Eval only: not wired into the app.

    Protocol (docs.soniox.com/stt/api-reference/websocket-api, checked
    2026-11-16): wss://stt-rt.soniox.com/transcribe-websocket, key as
    `Authorization: Bearer`, first a JSON start message, then binary pcm
    frames; tokens [{text, is_final, language, translation_status}], final
    ones are sent once; <end> marks an endpoint, <fin> a finished finalize;
    an empty text frame ends the stream ({"finished": true}, then close)."""
    import io
    import wave
    import numpy as np
    from websockets.sync.client import connect
    from stream_stt import GATE_PAD_S, _pcm16
    key = os.environ.get("SONIOX_API_KEY")
    if not key:
        raise RuntimeError("no SONIOX_API_KEY (pass --env-file ~/.openflow/.env)")
    block, threshold, keepalive_s = 256, 0.01, 5.0

    def run(wav: bytes, take: dict):
        with wave.open(io.BytesIO(wav)) as w:
            sr = w.getframerate()
            pcm = np.frombuffer(w.readframes(w.getnframes()), dtype="<i2")
        audio = pcm.astype(np.float32) / 32768.0
        cfg = {
            "model": model, "audio_format": "pcm_s16le", "sample_rate": sr,
            "num_channels": 1, "language_hints": ["en", "hi"],
            "enable_endpoint_detection": True,
            "enable_language_identification": True,
        }
        terms = [str(t).strip() for t in take.get("keyterms") or () if str(t).strip()]
        if terms:
            cfg["context"] = {"terms": terms}
        if translate_to:
            cfg["translation"] = {"type": "one_way", "target_language": translate_to}
        finals: list[str] = []
        langs: set[str] = set()
        fin = threading.Event()
        state: dict = {}

        ws = connect("wss://stt-rt.soniox.com/transcribe-websocket",
                     additional_headers={"Authorization": f"Bearer {key}"},
                     open_timeout=5, close_timeout=1.0)

        def receive():
            try:
                for raw in ws:
                    msg = json.loads(raw)
                    if msg.get("error_code"):
                        state["error"] = (f"soniox {msg.get('error_code')} "
                                          f"{msg.get('error_type')}: {msg.get('error_message')}")
                        fin.set()
                        return
                    for tok in msg.get("tokens") or ():
                        if not tok.get("is_final"):
                            continue
                        t = tok.get("text", "")
                        if t == "<fin>":
                            state.setdefault("t_fin", time.monotonic())
                            fin.set()
                        elif t == "<end>":
                            continue
                        elif translate_to and tok.get("translation_status") == "original":
                            continue
                        else:
                            finals.append(t)
                            if tok.get("language"):
                                langs.add(tok["language"])
                    if msg.get("finished"):
                        state["finished"] = True
                        fin.set()
                        return
            except Exception as e:      # closed early
                state.setdefault("error", f"soniox receive: {e}")
                fin.set()

        try:
            ws.send(json.dumps(cfg))
            rx = threading.Thread(target=receive, daemon=True)
            rx.start()
            pad, min_send = int(GATE_PAD_S * sr), int(0.1 * sr)
            held: list[np.ndarray] = []
            pending: list[np.ndarray] = []
            opened = False
            last_send = t0 = time.monotonic()
            for i in range(0, audio.size, block):
                due = t0 + (i / sr) / pace
                lag = due - time.monotonic()
                if lag > 0:
                    time.sleep(lag)
                x = audio[i:i + block]
                if not opened:
                    if float(np.sqrt(np.mean(x * x))) < threshold:
                        held.append(x)
                        while held and sum(h.size for h in held) - held[0].size >= pad:
                            held.pop(0)
                        if time.monotonic() - last_send > keepalive_s:
                            ws.send(json.dumps({"type": "keepalive"}))
                            last_send = time.monotonic()
                        continue
                    opened, pending, held = True, held, []
                pending.append(x)
                if sum(p.size for p in pending) >= min_send:
                    ws.send(_pcm16(np.concatenate(pending)))
                    pending, last_send = [], time.monotonic()
            t_end = time.monotonic()
            if not opened:
                raise RuntimeError("nothing above the silence threshold was streamed")
            if pending:
                ws.send(_pcm16(np.concatenate(pending)))
            ws.send(json.dumps({"type": "finalize"}))
            if not fin.wait(10.0):
                raise RuntimeError("no Soniox <fin> 10s after end of audio")
            if state.get("error"):
                raise RuntimeError(state["error"])
            ms = round((state.get("t_fin", time.monotonic()) - t_end) * 1000)
            try:
                ws.send("")             # end of stream; wait briefly for finished
                rx.join(2.0)
            except Exception:
                pass
            text = re.sub(r"\s+", " ", "".join(finals)).strip()
            if langs - {"en"}:
                print(f"  [{take['id']}] languages {sorted(langs)}", flush=True)
            return text, ms
        except Exception as e:
            rx_err = None
            if "rx" in locals():
                rx.join(1.0)            # the server's error frame precedes its close
                rx_err = state.get("error")
            raise RuntimeError(rx_err or str(e)) from e
        finally:
            try:
                ws.close()
            except Exception:
                pass
    return run


def _deepgram_realtime(model: str, language: str = "multi", pace: float = 1.0):
    """Deepgram live WebSocket, streamed exactly like elevenlabs-realtime /
    soniox-realtime: 16 ms blocks at `pace` x real time, the same silence
    gate (0.01 RMS, GATE_PAD_S pre-roll), sent in >= 0.1 s chunks; at end of
    audio the rest goes out with {"type": "Finalize"} and ms = end of audio
    -> the Results message with from_finalize. Eval only: not in the app.

    Protocol: wss://api.deepgram.com/v1/listen?model=...&encoding=linear16
    &sample_rate=..&channels=1, `Authorization: Token <key>`, binary pcm
    frames, {"type": "KeepAlive"} during silence, {"type": "Finalize"} to
    flush, {"type": "CloseStream"} to end. language=multi is Nova-3's
    English/Hindi code-switching mode; take keyterms go as keyterm=..."""
    import io
    import wave
    from urllib.parse import urlencode
    import numpy as np
    from websockets.sync.client import connect
    from stream_stt import GATE_PAD_S, _pcm16
    key = os.environ.get("DEEPGRAM_API_KEY")
    if not key:
        raise RuntimeError("no DEEPGRAM_API_KEY (pass --env-file ~/.openflow/.env)")
    block, threshold, keepalive_s = 256, 0.01, 5.0

    def run(wav: bytes, take: dict):
        with wave.open(io.BytesIO(wav)) as w:
            sr = w.getframerate()
            pcm = np.frombuffer(w.readframes(w.getnframes()), dtype="<i2")
        audio = pcm.astype(np.float32) / 32768.0
        params = [("model", model), ("language", language), ("encoding", "linear16"),
                  ("sample_rate", sr), ("channels", 1), ("punctuate", "true"),
                  ("smart_format", "true"), ("interim_results", "false")]
        params += [("keyterm", str(t).strip()) for t in take.get("keyterms") or ()
                   if str(t).strip()]
        finals: list[str] = []
        langs: set[str] = set()
        fin = threading.Event()
        state: dict = {}
        ws = connect("wss://api.deepgram.com/v1/listen?" + urlencode(params),
                     additional_headers={"Authorization": f"Token {key}"},
                     open_timeout=5, close_timeout=1.0)

        def receive():
            try:
                for raw in ws:
                    if isinstance(raw, bytes):
                        continue
                    msg = json.loads(raw)
                    kind = msg.get("type")
                    if kind == "Error" or msg.get("err_code"):
                        state["error"] = f"deepgram {msg.get('err_code')}: {msg.get('err_msg') or msg}"
                        fin.set()
                        return
                    if kind != "Results":
                        continue
                    alt = ((msg.get("channel") or {}).get("alternatives") or [{}])[0]
                    if msg.get("is_final") and alt.get("transcript"):
                        finals.append(alt["transcript"])
                        langs.update(alt.get("languages") or ())
                    if msg.get("from_finalize"):
                        state.setdefault("t_fin", time.monotonic())
                        fin.set()
            except Exception as e:      # closed early
                state.setdefault("error", f"deepgram receive: {e}")
                fin.set()

        try:
            rx = threading.Thread(target=receive, daemon=True)
            rx.start()
            pad, min_send = int(GATE_PAD_S * sr), int(0.1 * sr)
            held: list[np.ndarray] = []
            pending: list[np.ndarray] = []
            opened = False
            last_send = t0 = time.monotonic()
            for i in range(0, audio.size, block):
                due = t0 + (i / sr) / pace
                lag = due - time.monotonic()
                if lag > 0:
                    time.sleep(lag)
                x = audio[i:i + block]
                if not opened:
                    if float(np.sqrt(np.mean(x * x))) < threshold:
                        held.append(x)
                        while held and sum(h.size for h in held) - held[0].size >= pad:
                            held.pop(0)
                        if time.monotonic() - last_send > keepalive_s:
                            ws.send(json.dumps({"type": "KeepAlive"}))
                            last_send = time.monotonic()
                        continue
                    opened, pending, held = True, held, []
                pending.append(x)
                if sum(p.size for p in pending) >= min_send:
                    ws.send(_pcm16(np.concatenate(pending)))
                    pending, last_send = [], time.monotonic()
            t_end = time.monotonic()
            if not opened:
                raise RuntimeError("nothing above the silence threshold was streamed")
            if pending:
                ws.send(_pcm16(np.concatenate(pending)))
            ws.send(json.dumps({"type": "Finalize"}))
            if not fin.wait(10.0):
                raise RuntimeError("no Deepgram from_finalize result 10s after end of audio")
            if state.get("error"):
                raise RuntimeError(state["error"])
            ms = round((state["t_fin"] - t_end) * 1000)
            try:
                ws.send(json.dumps({"type": "CloseStream"}))
                rx.join(2.0)
            except Exception:
                pass
            text = re.sub(r"\s+", " ", " ".join(finals)).strip()
            if langs - {"en"}:
                print(f"  [{take['id']}] languages {sorted(langs)}", flush=True)
            return text, ms
        except Exception as e:
            rx_err = None
            if "rx" in locals():
                rx.join(1.0)
                rx_err = state.get("error")
            raise RuntimeError(rx_err or str(e)) from e
        finally:
            try:
                ws.close()
            except Exception:
                pass
    return run


def _deepgram(model: str):
    from sarvam import _http
    key = os.environ.get("DEEPGRAM_API_KEY")
    if not key:
        raise RuntimeError("no DEEPGRAM_API_KEY (pass --env-file)")

    def run(wav: bytes, take: dict) -> str:
        r = _http().post("https://api.deepgram.com/v1/listen",
                         params={"model": model, "language": "en", "smart_format": "true"},
                         headers={"Authorization": f"Token {key}", "Content-Type": "audio/wav"},
                         content=wav, timeout=60)
        r.raise_for_status()
        alt = r.json()["results"]["channels"][0]["alternatives"][0]
        return alt.get("transcript", "")
    return run


PROVIDERS = {
    "sarvam-v4-translate": ("sarvam", lambda: _sarvam("saaras:v4", "translate")),
    "sarvam-v4-transcribe": ("sarvam", lambda: _sarvam("saaras:v4", "transcribe")),
    "groq-large-v3": ("groq", lambda: _groq("whisper-large-v3")),
    "openai-4o-transcribe": ("openai", lambda: _openai("gpt-4o-transcribe")),
    "elevenlabs-scribe": ("elevenlabs", lambda: _elevenlabs("scribe_v1")),
    "deepgram-nova-3": ("deepgram", lambda: _deepgram("nova-3")),
    # Streamed at real-time pace; ms = end of audio -> final transcript.
    "elevenlabs-realtime": ("elevenlabs-rt", lambda: _elevenlabs_realtime("scribe_v2_realtime")),
    # Same, with ElevenLabs' own filler / false-start removal.
    "elevenlabs-realtime-clean": ("elevenlabs-rt", lambda: _elevenlabs_realtime(
        "scribe_v2_realtime", no_verbatim=True)),
    # Same pacing/gate/timing as elevenlabs-realtime; en+hi hints, no translation.
    "soniox-realtime": ("soniox-rt", lambda: _soniox_realtime("stt-rt-v6")),
    # Same pacing/gate/timing; Nova-3 multilingual (English/Hindi code-switching).
    "deepgram-realtime": ("deepgram-rt", lambda: _deepgram_realtime("nova-3", "multi")),
}


def run_provider(name: str, make, takes: list[dict], lock: threading.Lock) -> None:
    path = RUNS / f"{name}.json"
    done = read_json(path)
    todo = [t for t in takes if t["id"] not in done or done[t["id"]].get("error")]
    if not todo:
        print(f"{name}: all {len(takes)} cached")
        return
    try:
        fn = make()
    except Exception as e:
        print(f"{name}: skipped ({e})")
        return
    for i, t in enumerate(todo, 1):
        t0 = time.monotonic()
        ms = None
        try:
            text, err = fn(t["wav"].read_bytes(), t), None
            if isinstance(text, tuple):      # (text, ms): the provider timed itself
                text, ms = text
        except Exception as e:
            text, err = "", str(e)[:300]
        if ms is None:
            ms = round((time.monotonic() - t0) * 1000)
        done[t["id"]] = {"text": text, "ms": ms, "error": err}
        write_json(path, done)
        with lock:
            print(f"{name}: {i}/{len(todo)}" + (f"  ERROR {err[:80]}" if err else ""))


def cmd_transcribe(args) -> None:
    for f in args.env_file or ():
        load_env_file(f)
    takes = load_takes()
    names = args.only or list(PROVIDERS)
    by_vendor: dict[str, list[str]] = {}
    for n in names:
        by_vendor.setdefault(PROVIDERS[n][0], []).append(n)
    lock = threading.Lock()

    def vendor_job(ns):
        for n in ns:
            run_provider(n, PROVIDERS[n][1], takes, lock)

    threads = [threading.Thread(target=vendor_job, args=(ns,)) for ns in by_vendor.values()]
    for th in threads:
        th.start()
    for th in threads:
        th.join()


def hypotheses(takes: list[dict]) -> dict[str, dict[str, str]]:
    """provider -> id -> text, with `live` from the takes themselves."""
    out = {"live": {t["id"]: t.get("raw") or "" for t in takes}}
    for p in sorted(RUNS.glob("*.json")):
        out[p.stem] = {k: v.get("text", "") for k, v in read_json(p).items()
                       if not v.get("error")}
    return out


# --- scoring -----------------------------------------------------------------

_NUM = {"zero": "0", "one": "1", "two": "2", "three": "3", "four": "4", "five": "5",
        "six": "6", "seven": "7", "eight": "8", "nine": "9", "ten": "10"}


def normalise(text: str) -> list[str]:
    """Words compared case- and punctuation-free; "pre-filled" == "pre filled"."""
    text = text.lower().replace("’", "'")
    text = re.sub(r"[-/]", " ", text)
    text = re.sub(r"[^\w\s']", " ", text)
    words = [w.strip("'") for w in text.split()]
    return [_NUM.get(w, w) for w in words if w]


def align(ref: list[str], hyp: list[str]) -> tuple[int, int, int, list[str]]:
    """(substitutions, deletions, insertions, inserted+substituted hyp words)."""
    n, m = len(ref), len(hyp)
    d = [[0] * (m + 1) for _ in range(n + 1)]
    for i in range(n + 1):
        d[i][0] = i
    for j in range(m + 1):
        d[0][j] = j
    for i in range(1, n + 1):
        for j in range(1, m + 1):
            d[i][j] = min(d[i - 1][j] + 1, d[i][j - 1] + 1,
                          d[i - 1][j - 1] + (ref[i - 1] != hyp[j - 1]))
    s = de = ins = 0
    wrong: list[str] = []
    i, j = n, m
    while i or j:
        if i and j and d[i][j] == d[i - 1][j - 1] + (ref[i - 1] != hyp[j - 1]):
            if ref[i - 1] != hyp[j - 1]:
                s += 1
                wrong.append(hyp[j - 1])
            i, j = i - 1, j - 1
        elif i and d[i][j] == d[i - 1][j] + 1:
            de += 1
            i -= 1
        else:
            ins += 1
            wrong.append(hyp[j - 1])
            j -= 1
    return s, de, ins, wrong


def cmd_score(args) -> None:
    takes = load_takes()
    refs = {k: v for k, v in read_json(REFS).items() if v.get("ref") and not v.get("skip")}
    if not refs:
        sys.exit("No references yet: run `review` first.")
    hyps = hypotheses(takes)
    lat = {p.stem: [v["ms"] for v in read_json(p).values() if not v.get("error")]
           for p in RUNS.glob("*.json")}
    rows = []
    for prov, texts in hyps.items():
        S = D = I = N = covered = 0
        invented = 0
        for tid, r in refs.items():
            if tid not in texts:
                continue
            ref = normalise(r["ref"])
            s, de, ins, wrong = align(ref, normalise(texts[tid]))
            S, D, I, N, covered = S + s, D + de, I + ins, N + len(ref), covered + 1
            invented += sum(1 for w in wrong if w not in ref)
        if not N:
            continue
        ms = sorted(lat.get(prov, []))
        p50 = f"{ms[len(ms) // 2] / 1000:.1f}s" if ms else "-"
        rows.append((100 * (S + D + I) / N, prov, covered, S, D, I, invented, p50))
    rows.sort()
    print(f"{len(refs)} reviewed takes\n")
    print(f"{'provider':24} {'WER':>6} {'takes':>5} {'sub':>4} {'del':>4} {'ins':>4} {'invented':>8} {'p50':>5}")
    for wer, prov, c, s, de, ins, inv, p50 in rows:
        print(f"{prov:24} {wer:5.1f}% {c:5} {s:4} {de:4} {ins:4} {inv:8} {p50:>5}")
    print("\ninvented = output words that appear nowhere in what you said")
    if args.show:
        for tid, r in refs.items():
            print(f"\n[{tid}]\n  REF   {r['ref']}")
            for prov, texts in hyps.items():
                if tid in texts and normalise(texts[tid]) != normalise(r["ref"]):
                    print(f"  {prov[:5]:5} {texts[tid]}")


# --- review page -------------------------------------------------------------

PAGE = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>STT Review</title><style>
:root{--bg:#FAF7F2;--fg:#1d1b19;--mute:#7a736b;--card:#fff;--line:#e8e2d9;--red:#E5402F;--ok:#2f7d4f}
@media (prefers-color-scheme:dark){:root{--bg:#161412;--fg:#FAF7F2;--mute:#9a938b;--card:#211e1b;--line:#33302c;--ok:#5fbf86}}
body{background:var(--bg);color:var(--fg);font:15px/1.5 -apple-system,system-ui,sans-serif;margin:0;padding:24px 16px}
main{max-width:860px;margin:0 auto}h1{font-size:20px;margin:0 0 4px}.mute{color:var(--mute);font-size:13px}
.take{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:14px 16px;margin:14px 0}
.take.done{border-left:4px solid var(--ok)}.take.skip{opacity:.5}
audio{width:100%;height:36px;margin:6px 0}
.hyp{display:flex;gap:8px;align-items:baseline;padding:3px 0;font-size:14px}
.hyp b{flex:0 0 150px;font-weight:500;color:var(--mute);font-size:12px}
.hyp span{flex:1}.hyp button{flex:0 0 auto}
.diff{color:var(--red);text-decoration:underline}
textarea{width:100%;box-sizing:border-box;font:15px/1.4 inherit;padding:8px;border:1px solid var(--line);border-radius:6px;background:var(--bg);color:var(--fg);margin-top:8px}
button{font:12px inherit;border:1px solid var(--line);background:var(--bg);color:var(--fg);border-radius:6px;padding:3px 8px;cursor:pointer}
button.primary{background:var(--red);border-color:var(--red);color:#fff}
.row{display:flex;gap:8px;margin-top:8px;align-items:center}
#bar{position:sticky;top:0;background:var(--bg);padding:8px 0;z-index:1;border-bottom:1px solid var(--line)}
</style></head><body><main>
<div id="bar"><h1>What did you actually say?</h1>
<div class="mute">Play each take, fix the box to match your words exactly (not what you meant), then Save.
Red = words where providers disagree with the box. <span id="count"></span></div></div>
<div id="list"></div></main><script>
const DATA = __DATA__;
const norm = s => s.toLowerCase().replace(/[^\\w\\s']/g,' ').split(/\\s+/).filter(Boolean);
function mark(text, ref){const r=new Set(norm(ref));return text.split(/(\\s+)/).map(w=>{
  const n=norm(w)[0];const e=w.replace(/[&<>]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;'}[c]));
  return n&&!r.has(n)?`<span class="diff">${e}</span>`:e}).join('')}
function count(){const d=DATA.takes.filter(t=>t.state).length;document.getElementById('count').textContent=`${d} / ${DATA.takes.length} reviewed`}
async function save(t,el,skip){t.ref=el.querySelector('textarea').value.trim();t.skip=!!skip;
  await fetch('/save',{method:'POST',body:JSON.stringify({id:t.id,ref:t.ref,skip:t.skip})});
  t.state=skip?'skip':'done';el.className='take '+t.state;count();
  const next=el.nextElementSibling;if(next){next.scrollIntoView({behavior:'smooth',block:'start'});next.querySelector('audio').play()}}
function render(){const L=document.getElementById('list');DATA.takes.forEach(t=>{
  const el=document.createElement('div');el.className='take '+(t.state||'');
  el.innerHTML=`<div class="mute">${t.id} · ${t.secs}s</div><audio controls preload="none" src="/audio/${t.id}.wav"></audio>
  <div class="hyps"></div><textarea rows="2"></textarea>
  <div class="row"><button class="primary">Save</button><button>Skip (bad audio)</button></div>`;
  const ta=el.querySelector('textarea');ta.value=t.ref;
  const H=el.querySelector('.hyps');
  const draw=()=>{H.innerHTML='';Object.entries(t.hyps).forEach(([p,txt])=>{
    const d=document.createElement('div');d.className='hyp';
    d.innerHTML=`<b>${p}</b><span>${mark(txt,ta.value)}</span><button>use</button>`;
    d.querySelector('button').onclick=()=>{ta.value=txt;draw()};H.appendChild(d)})};
  ta.oninput=draw;draw();
  const [s,k]=el.querySelectorAll('.row button');s.onclick=()=>save(t,el);k.onclick=()=>save(t,el,true);
  L.appendChild(el)});count()}
render();
</script></body></html>"""


def page_data() -> dict:
    import wave
    takes = load_takes()
    hyps = hypotheses(takes)
    refs = read_json(REFS)
    rows = []
    for t in takes:
        with wave.open(str(t["wav"])) as w:
            secs = round(w.getnframes() / w.getframerate(), 1)
        r = refs.get(t["id"], {})
        rows.append({
            "id": t["id"], "secs": secs,
            "hyps": {p: texts[t["id"]] for p, texts in hyps.items() if t["id"] in texts},
            "ref": r.get("ref") or t.get("raw") or "",
            "state": ("skip" if r.get("skip") else "done") if r else "",
        })
    return {"takes": rows}


def cmd_review(args) -> None:
    lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, code, body: bytes, ctype: str):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path == "/":
                data = json.dumps(page_data(), ensure_ascii=False).replace("</", "<\\/")
                self._send(200, PAGE.replace("__DATA__", data).encode(), "text/html; charset=utf-8")
            elif m := re.fullmatch(r"/audio/([\w-]+)\.wav", self.path):
                wav = KEPT / f"{m.group(1)}.wav"
                if wav.exists():
                    self._send(200, wav.read_bytes(), "audio/wav")
                else:
                    self._send(404, b"", "text/plain")
            else:
                self._send(404, b"", "text/plain")

        def do_POST(self):
            if self.path != "/save":
                return self._send(404, b"", "text/plain")
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            with lock:
                refs = read_json(REFS)
                refs[body["id"]] = {"ref": body.get("ref", ""), "skip": bool(body.get("skip"))}
                write_json(REFS, refs)
            self._send(200, b"ok", "text/plain")

    srv = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    url = f"http://127.0.0.1:{args.port}/"
    print(f"Review page: {url}  (Ctrl-C to stop; saves go to {REFS.relative_to(ROOT)})")
    webbrowser.open(url)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    t = sub.add_parser("transcribe")
    t.add_argument("--only", nargs="+", choices=list(PROVIDERS))
    t.add_argument("--env-file", action="append", help="KEY=value file for OpenAI/ElevenLabs/Deepgram keys")
    r = sub.add_parser("review")
    r.add_argument("--port", type=int, default=8765)
    s = sub.add_parser("score")
    s.add_argument("--show", action="store_true", help="print differing takes (terminal only)")
    args = ap.parse_args()
    {"transcribe": cmd_transcribe, "review": cmd_review, "score": cmd_score}[args.cmd](args)


if __name__ == "__main__":
    main()
