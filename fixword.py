"""The "fix that" shortcut: teach OpenFlow a word it got wrong.

Select the wrong word, press the shortcut and a small box opens
(ui/fix_box.py) with that word filled in. Type the right one and press
Enter: it is replaced where it stands and learned from the next dictation on.
With nothing selected both fields start empty, and only the learning happens.

The user is the authority here, so nothing waits for a second opinion. The
one thing still guarded is what the *misheard* word may do later: "bath" was
wrong for "Barth" this once, but must not become Barth in every dictation.
"""
from __future__ import annotations

import re
import threading
import time
from typing import Any, Callable, Optional

import soundalike
from autolearn import COMMON_WORDS, MAX_TERM_LEN, AutoLearner
from dictionary import Dictionary
from formatting import GRAMMAR_WORDS
from openflow_logger import log_exception

MAX_WORDS = 4
MAX_CHARS = 48
CLIPBOARD_BACK_S = 0.5      # let the app take the paste first
_EDGES = " \t\r\n.,;:!?\"'“”‘’()[]{}<>*_`"

# Outcomes of teach()
EVERYWHERE = "everywhere"   # the misheard spelling always becomes the name
BY_CONTEXT = "by context"   # it is an ordinary word: only where a name fits
NAME_ONLY = "name only"     # the name is known now, the misheard word is left alone
NOT_A_NAME = "not a name"   # an ordinary word: nothing to learn


def _tidy(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip(_EDGES)


def clean_selection(text: str) -> str:
    """The selected word or short name. "" for anything longer: with no
    selection some editors copy the whole line."""
    raw = (text or "").strip()
    if "\n" in raw or len(raw) > MAX_CHARS or len(raw.split()) > MAX_WORDS:
        return ""
    return _tidy(raw)


def _ordinary(word: str) -> bool:
    w = word.lower()
    return w in COMMON_WORDS or w in GRAMMAR_WORDS or soundalike.is_english(w)


def add_sounds_like(context: Optional[str], word: str) -> str:
    """The term's context with `word` among its "sounds like:" words."""
    word = word.capitalize()
    m = re.search(r"sounds like:\s*(.+)", context or "", re.I)
    if m is None:
        return f"{context.rstrip()} sounds like: {word}" if context else f"sounds like: {word}"
    if word.lower() in (w.strip().lower() for w in m.group(1).split(",")):
        return context
    return f"{context.rstrip()}, {word}"


def plan(d: Dictionary, heard: str, term: str) -> str:
    """What may be learned from "`heard` should have been `term`"."""
    words = term.split()
    if not words or len(term) > MAX_TERM_LEN or not any(c.isalpha() for c in term):
        return NOT_A_NAME
    if term == term.lower() and all(_ordinary(w) for w in words):
        return NOT_A_NAME               # "their" -> "there"
    h = heard.lower()
    if not h or h == term.lower() or not any(c.isalpha() for c in h):
        return NAME_ONLY
    if any(t.canonical.lower() == h for t in d.terms):
        return NAME_ONLY                # another name of yours
    parts = h.split()
    if len(parts) == 1:
        if h in COMMON_WORDS or h in GRAMMAR_WORDS:
            return NAME_ONLY            # "will", "mark": too common even with a capital
        return BY_CONTEXT if soundalike.is_english(h) else EVERYWHERE
    # "all tough lock" says nothing else; "in the" does.
    return NAME_ONLY if all(w in COMMON_WORDS or w in GRAMMAR_WORDS for w in parts) \
        else EVERYWHERE


def teach(learner: AutoLearner, heard: str, term: str) -> str:
    """Learn it now. Returns one of the outcomes above."""
    heard, term = _tidy(heard), re.sub(r"\s+", " ", term or "").strip()

    def change(d: Dictionary) -> str:
        how = plan(d, heard, term)
        if how == NOT_A_NAME:
            return how
        h = heard.lower()
        if how == EVERYWHERE:
            for t in d.terms:           # it can only stand for one name
                if t.canonical.lower() != term.lower() and h in t.phonetic_hints:
                    t.phonetic_hints.remove(h)
        old = next((t for t in d.terms if t.canonical.lower() == term.lower()), None)
        context = add_sounds_like(old.context if old else None, heard) \
            if how == BY_CONTEXT else None
        d.add(term, [h] if how == EVERYWHERE else [], language=old.language if old else "both",
              context=context)
        if old is not None and term != term.lower():
            old.canonical = term        # "vercel" -> "Vercel"
        return how

    return learner.teach(term, change)


class FixWord:
    """The shortcut, from key press to learned word.

    server: a WidgetServer the box connects to (or None); spawn() starts the
    box; copy_selection(target) reads the selection; can_replace(target): may
    a paste go there; put(text, target) pastes over the selection."""

    SPAWN_WAIT_S = 3.0

    def __init__(self, learner: AutoLearner, *, spawn: Callable[[], Any],
                 capture: Callable[[], Any], copy_selection: Callable[[Any], str],
                 can_replace: Callable[[Any], bool], put: Callable[[str, Any], str],
                 restore_clipboard: Callable[[], None],
                 keys_up: Callable[[], Any] = lambda: None,
                 busy: Callable[[], bool] = lambda: False) -> None:
        self.learner = learner
        self.server: Any = None
        self._spawn, self._capture, self._copy = spawn, capture, copy_selection
        self._can_replace, self._put = can_replace, put
        self._restore, self._keys_up, self._busy = restore_clipboard, keys_up, busy
        self._lock = threading.Lock()
        self._ask: Optional[dict] = None        # what the box shows
        self._target: Any = None
        self._spawned_at = -self.SPAWN_WAIT_S

    def press(self) -> None:
        """The shortcut (any thread but the main one: it waits for the keys)."""
        try:
            if self.server is None or self._busy():
                return
            if self.server.connected:
                self.server.send({"type": "focus"})     # already open
                return
            if time.monotonic() - self._spawned_at < self.SPAWN_WAIT_S:
                return                                  # already opening
            self._spawned_at = time.monotonic()
            target = self._capture()
            self._keys_up()         # Cmd+C with ⌃ still down is another shortcut
            heard = clean_selection(self._copy(target))
            with self._lock:
                self._target = target if heard else None
                self._ask = {"type": "show", "heard": heard}
            self._spawn()
        except Exception as e:
            log_exception("fixword", "the fix-word shortcut failed", e)

    def on_connect(self) -> None:
        self._spawned_at = -self.SPAWN_WAIT_S
        with self._lock:
            ask = self._ask
        self.server.send(ask or {"type": "close"})

    def on_gone(self) -> None:
        """Esc, or closed after an answer."""
        with self._lock:
            self._ask = None

    def on_message(self, msg: dict) -> None:
        if msg.get("type") != "fix":
            return
        with self._lock:
            ask, target = self._ask, self._target
            self._ask = self._target = None
        if ask is None:
            return
        term = re.sub(r"\s+", " ", str(msg.get("term") or "")).strip()
        heard = _tidy(str(msg.get("heard") or ""))
        self.server.send({"type": "close"})
        if not term or len(term) > MAX_CHARS:
            return
        # Off the socket's reader thread: the paste waits for the app.
        threading.Thread(target=self._finish, args=(heard, term, ask["heard"], target),
                         name="fix-word", daemon=True).start()

    def _finish(self, heard: str, term: str, selected: str, target: Any) -> None:
        try:
            how = teach(self.learner, heard, term)
            print(f"[fixword] {how}", flush=True)       # never the words themselves
        except Exception as e:
            log_exception("fixword", "could not learn the word", e)
        try:
            if selected and target is not None and term != selected and self._can_replace(target):
                if self._put(term, target) == "pasted":
                    time.sleep(CLIPBOARD_BACK_S)
                    self._restore()
        except Exception as e:
            log_exception("fixword", "could not replace the word", e)
