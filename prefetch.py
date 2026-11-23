"""Verbatim's grammar pass, run while the user is still talking.

A streamed take arrives as utterances (stream_stt.py) finalised one by one
during the take. Each run of finished utterances worth a model call (and
ending on a full sentence) is cleaned on its own thread as soon as it lands,
so key-up only waits for the last few words, not a call on the whole take
(history 2026-10: 0.9 s for 26-60 words, 1.7 s past 60, ~0.65 s for a short
tail and nothing for a tail short enough to skip).

The daemon pastes the joined pieces only when they are exactly the take's
transcript; any doubt (a final changed, the tone moved, a piece failed or
is still out) and it runs the one-call pass on the whole take, as before.
"""
from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Callable

import formatting
import llm
from stream_stt import join_finals

# A run of utterances is sent once it has this many words.
MIN_WORDS = 10
# Key-up waits at most this long for a piece still out; past it, the whole
# take goes through the normal pass.
WAIT_S = 6.0

# Long-lived workers, not a thread per piece: a take sends one piece at a
# time, and a take's last piece may still be out as the next take starts.
_POOL = ThreadPoolExecutor(max_workers=2, thread_name_prefix="grammar-prefetch")


@dataclass
class _Piece:
    start: int
    parts: list[str]
    out: str | None = None
    provider: str = "skipped"
    done: threading.Event = field(default_factory=threading.Event)


class GrammarPrefetch:
    """clean(text) -> text: the daemon's guarded grammar pass for one piece
    (dictionary and seam repairs first). tone/language: the modes at
    key-down; the result is used only if key-up still has them."""

    def __init__(self, clean: Callable[[str], str], *, tone: str, language: str,
                 min_words: int = MIN_WORDS) -> None:
        self._clean = clean
        self.tone = tone
        self.language = language
        self.min_words = min_words
        self._lock = threading.Lock()
        self._finals: list[str] = []
        self._pieces: list[_Piece] = []
        self._next = 0           # first final not yet in a piece
        self._busy = False       # one piece out at a time
        self._closed = False

    def on_finals(self, finals: list[str]) -> None:
        """StreamingSession.on_final: every final so far, in order."""
        with self._lock:
            self._finals = list(finals)
            self._maybe_send()

    def cancel(self) -> None:
        with self._lock:
            self._closed = True

    def _maybe_send(self) -> None:   # lock held
        if self._closed or self._busy:
            return
        parts = self._finals[self._next:]
        text = join_finals(parts)
        if len(text.split()) < self.min_words or formatting.ends_open(text):
            return
        piece = _Piece(self._next, parts)
        self._pieces.append(piece)
        self._next = len(self._finals)
        self._busy = True
        _POOL.submit(self._run, piece)

    def _run(self, piece: _Piece) -> None:
        llm.trace_start()
        try:
            piece.out = self._clean(join_finals(piece.parts))
        except Exception as e:
            print(f"[prefetch] grammar piece failed: {e}", flush=True)
        piece.provider = llm.trace_result()
        piece.done.set()
        with self._lock:
            self._busy = False
            self._maybe_send()

    def result(self, raw: str, *, tone: str, language: str,
               clean_tail: Callable[[str], str]) -> str | None:
        """The take cleaned piece by piece, or None: use the whole-take pass.
        raw: the take's transcript; it must be the stream's finals joined.
        clean_tail runs here, on the words no piece took, while any piece
        still out finishes."""
        with self._lock:
            self._closed = True
            finals, pieces, nxt = list(self._finals), list(self._pieces), self._next
        if (not pieces or tone != self.tone or language != self.language
                or join_finals(finals) != (raw or "").strip()):
            return None
        if any(finals[p.start:p.start + len(p.parts)] != p.parts for p in pieces):
            return None
        tail_raw = join_finals(finals[nxt:])
        tail = clean_tail(tail_raw) if tail_raw else ""
        outs = []
        for p in pieces:
            if not p.done.wait(WAIT_S) or not p.out:
                return None
            if p.provider != "skipped":
                llm.trace_note(p.provider)
            outs.append(p.out)
        print(f"[prefetch] {len(pieces)} piece(s) cleaned during the take; "
              f"tail {len(tail_raw.split())} word(s)", flush=True)
        return join_finals(outs + [tail])
