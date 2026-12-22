"""Learn names from Claude Code's replies ([dictionary] learn_from_claude_code).

Dictated prompts are sent as they were pasted (432 of 444 checked on
2026-12-22, none edited), so there are no corrections to watch. The reply is
the correction: "all tough lock" goes out and "Oltaflock" comes back.

Claude Code keeps each conversation on this Mac as JSON lines. A scan reads
only what was added since the last one, finds the messages that contain a
recent dictation, and compares the dictation's unknown words with the names
in the next replies. Nothing is sent anywhere, and only the name, how it was
heard and which conversations showed it are stored.

A name is added by itself when two dictations in two conversations agree, or one does and it is
the name of a folder or note the user listed ([dictionary] names_from).
Anything less is kept here until more conversations agree; the user is never
asked. A name is never added when what was heard is ordinary English, or when it would change a past
dictation that never contained the misheard word. One the user deletes stays
deleted.
"""
from __future__ import annotations

import copy
import difflib
import json
import os
import re
import time
from datetime import datetime
from pathlib import Path
from typing import Callable, Iterable

from rapidfuzz import fuzz

import soundalike
from autolearn import COMMON_WORDS, AutoLearner, _atomic_write
from dictionary import Dictionary
from formatting import GRAMMAR_WORDS, _stem

TRANSCRIPTS = Path.home() / ".claude" / "projects"
CONVERSATIONS_NEEDED = 2
REPLIES_READ = 3            # the first texts after a message
MATCH_WINDOW_S = 900.0      # a message goes out within this long of its dictation
MIN_DICTATION_WORDS = 4
MIN_NAME = 5
MAX_REPLY_CHARS = 20_000
MAX_LINE = 1_000_000        # a longer row is a pasted image or file

_WORD = re.compile(r"[^\W\d_][^\W_]*(?:['’][a-z]+)?")
_NOT_PROSE = re.compile(r"```.*?```|`[^`]*`|https?://\S+|\S*[/\\@]\S*", re.S)


def _flat(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", s.lower())


def _bare(word: str) -> str:
    return re.sub(r"['’]s$", "", word)


def reply_names(reply: str) -> set[str]:
    """Words in a reply that look like names: a capital, not English."""
    out = set()
    for w in _WORD.findall(_NOT_PROSE.sub(" ", reply[:MAX_REPLY_CHARS])):
        w = _bare(w)
        if (len(w) >= MIN_NAME and "'" not in w and "’" not in w and w[0].isupper()
                and w.lower() not in COMMON_WORDS and not soundalike.is_english(w)):
            out.add(w)
    return out


_ENDINGS = ("", "s", "es", "ed", "er", "ing", "e")


def _same_but_ending(word: str, name: str) -> bool:
    """"prioritize" / "Prioritizing": one word, not a misheard name."""
    n = len(os.path.commonprefix([word, name]))
    return n >= 4 and word[n:] in _ENDINGS and name[n:] in _ENDINGS


def find_fixes(dictated: str, reply: str) -> list[tuple[str, str]]:
    """(heard, name) pairs: a stretch of the dictation that sounds like a
    name the reply spells differently."""
    names = reply_names(reply)
    if not names:
        return []
    ms = list(_WORD.finditer(dictated))
    said = {_flat(_bare(m.group())) for m in ms}
    # A word the reply uses too is right as it is: "Jarvik" beside "Jervik".
    echoed = {_flat(_bare(w)) for w in _WORD.findall(reply[:MAX_REPLY_CHARS])}
    best: dict[str, tuple[float, int, str]] = {}
    for k in (1, 2, 3):
        for i in range(len(ms) - k + 1):
            piece = dictated[ms[i].start():ms[i + k - 1].end()]
            if re.search(r"[^\w\s'’-]|\d", piece):
                continue
            ws = [_bare(m.group()).lower() for m in ms[i:i + k]]
            if any(w in GRAMMAR_WORDS for w in ws) or (
                    k == 1 and (ws[0] in COMMON_WORDS or soundalike.is_english(ws[0]))):
                continue
            heard, flat = " ".join(ws), "".join(ws)
            if len(flat) < MIN_NAME or k == 1 and flat in echoed:
                continue
            for n in names:
                nf = _flat(n)
                if nf in said or nf == flat and k == 1:
                    continue        # already heard right
                if nf != flat and (nf.startswith(flat) or flat.startswith(nf)
                                   or _stem(nf) == _stem(flat)
                                   or any(_same_but_ending(w, nf) for w in ws)):
                    continue        # an ending, or a longer name
                if flat[0] != nf[0] and not (flat[0] in "aeiou" and nf[0] in "aeiou"):
                    continue
                r = fuzz.ratio(flat, nf)
                key = soundalike.sounds(nf)
                alike = len(key) >= 3 and soundalike.sounds(flat) == key
                if not (r >= 80 or alike and r >= 55):
                    continue
                if n not in best or (r, -k) > best[n][:2]:
                    best[n] = (r, -k, heard)
    return sorted((h, n) for n, (_, _, h) in best.items())


def known_names(folders: Iterable[str]) -> set[str]:
    """The user's own names: files and folders directly inside `folders`."""
    out: set[str] = set()
    for f in folders or ():
        try:
            entries = os.listdir(os.path.expanduser(str(f)))
        except OSError:
            continue
        for e in entries:
            if e.startswith("."):
                continue
            stem = re.sub(r"\(.*?\)", " ", e[:-3] if e.endswith(".md") else e)
            out.add(_flat(stem))
            out.update(_flat(w) for w in re.split(r"[\s_-]+", stem)
                       if len(w) >= MIN_NAME and not soundalike.is_english(w))
    out.discard("")
    return out


# A spelling this common in past dictations may be a name of its own
# ("Tamsil" beside "Tamsin").
OWN_NAME_COUNT = 5


def is_safe(d: Dictionary, heard: str, term: str, past: Iterable[str]) -> bool:
    """May this be added with nobody looking?"""
    if all(soundalike.is_english(w) for w in heard.split()):
        return False
    trial = copy.deepcopy(d)
    trial.add(term, [heard])
    want = _flat(heard)
    others: dict[str, int] = {}
    for t in past:
        a, b = d.correct(t).split(), trial.correct(t).split()
        if a == b:
            continue
        for op, i, j, _, _ in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
            words = _WORD.findall(" ".join(a[i:j]))
            flat = _flat("".join(words))
            if op == "equal" or want in flat or flat == _flat(term):
                continue
            # Another way of mishearing it is welcome; real words are not.
            if all(soundalike.is_english(_bare(w)) for w in words):
                return False
            others[flat] = others.get(flat, 0) + 1
            if others[flat] >= OWN_NAME_COUNT:
                return False
    return True


# -- Reading conversations --------------------------------------------------------

def _text(content) -> str:
    if isinstance(content, str):
        return content
    return "\n".join(p.get("text", "") for p in content or ()
                     if isinstance(p, dict) and p.get("type") == "text")


def agreeing(evidence: Iterable[str]) -> int:
    """How many independent times a fix was seen. Evidence is
    "conversation|dictation"; tools such as claude-mem keep a copy of a
    conversation, so one dictation in two files counts once."""
    pairs = [e.rsplit("|", 1) for e in evidence]
    return min(len({p[0] for p in pairs}), len({p[-1] for p in pairs}))


def load_state(path: Path) -> dict:
    empty = {"files": {}, "seen": {}, "learned": [], "pairs": []}
    try:
        s = json.loads(Path(path).read_text())
        if isinstance(s, dict):
            return {**empty, **s}
    except (OSError, ValueError):
        pass
    return empty


def save_state(path: Path, state: dict) -> None:
    _atomic_write(Path(path), state)


def learn(learner: AutoLearner, state: dict, heard: str, term: str) -> bool:
    """Add it, unless the user took it (or this way of hearing it) out."""
    d = Dictionary.load_from(learner.dictionary_path)
    if not any(t.canonical.lower() == term.lower() for t in d.terms) \
            and any(n.lower() == term.lower() for n in state["learned"]):
        return False
    pair = f"{heard.lower()}|{term.lower()}"
    if pair in state["pairs"] or not learner.add(heard, term):
        return False
    state["learned"] = sorted({*state["learned"], term})
    state["pairs"].append(pair)
    return True


def _when(row: dict) -> float:
    try:
        return datetime.fromisoformat(str(row["timestamp"]).replace("Z", "+00:00")).timestamp()
    except (KeyError, ValueError):
        return 0.0


class ReplyLearner:
    """scan() from one background thread. busy(): the user is dictating, so
    wait; stop(): give up."""

    def __init__(self, learner: AutoLearner, state_path: Path, *,
                 transcripts: Path = TRANSCRIPTS,
                 busy: Callable[[], bool] = lambda: False,
                 stop: Callable[[], bool] = lambda: False) -> None:
        self.learner = learner
        self.state_path = Path(state_path)
        self.transcripts = Path(transcripts)
        self._busy, self._stop = busy, stop

    def scan(self, dictations: list[tuple[float, str]], names_from: Iterable[str] = ()) -> dict:
        """dictations: (time, pasted text). Returns counts, for the log."""
        found = {"learned": 0}
        said = sorted((ts, t.strip()) for ts, t in dictations
                      if len(t.split()) >= MIN_DICTATION_WORDS)
        if not said:
            return found
        state = load_state(self.state_path)
        since = said[0][0]
        files = {}
        for path in self.transcripts.glob("*/*.jsonl"):
            try:
                st = path.stat()
            except OSError:
                continue
            if st.st_mtime < since:
                continue
            pos = int(state["files"].get(str(path), 0))
            if pos > st.st_size:
                pos = 0             # rewritten
            if pos < st.st_size:
                pos = self._read(path, pos, said, state["seen"])
            files[str(path)] = pos
            if self._stop():
                break
        else:
            state["files"] = files
        state["files"].update(files)
        past = [t for _, t in said]
        # Words the user fixed by hand once: no need to wait for a second time.
        for heard, term in self.learner.settle(lambda h, t: is_safe(
                Dictionary.load_from(self.learner.dictionary_path), h, t, past)):
            found["learned"] += learn(self.learner, state, heard, term)
        self._decide(state, past, names_from, found)
        save_state(self.state_path, state)
        return found

    def _read(self, path: Path, pos: int, said, seen: dict) -> int:
        """Collect fixes from `path` after byte `pos`; returns where the next
        scan starts: a message still waiting for replies is read again."""
        ask, ask_pos, ask_ts, replies, source = "", pos, 0.0, 0, ""
        with open(path, "rb") as f:
            f.seek(pos)
            for n, line in enumerate(iter(f.readline, b"")):
                if n % 200 == 0:
                    time.sleep(0.001)       # let a dictation have the CPU
                    while self._busy() and not self._stop():
                        time.sleep(0.5)
                    if self._stop():
                        return pos
                if not line.endswith(b"\n"):
                    break                   # still being written
                start, pos = pos, pos + len(line)
                if len(line) > MAX_LINE:
                    continue
                user = b'"type":"user"' in line or b'"type":"queue-operation"' in line
                if not user and not (ask and b'"type":"assistant"' in line):
                    continue
                if b'"isSidechain":true' in line or user and b'"tool_result"' in line:
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if row.get("type") in ("user", "queue-operation"):
                    body = _text(row.get("content") or (row.get("message") or {}).get("content"))
                    ts = _when(row)
                    hits = [(when, t) for when, t in said
                            if when - 5 <= ts <= when + MATCH_WINDOW_S and t in body]
                    if hits:
                        ask = "\n".join(t for _, t in hits)
                        ask_pos, ask_ts, replies = start, ts, 0
                        source = f"{path.stem}|{hits[-1][0]:.0f}"
                    elif body.strip() and not row.get("isMeta") and row["type"] == "user":
                        ask = ""
                elif row.get("type") == "assistant" and ask:
                    reply = _text((row.get("message") or {}).get("content"))
                    if not reply.strip():
                        continue
                    for heard, name in find_fixes(ask, reply):
                        if name.isupper() and len(name) >= 6:
                            name = name.capitalize()    # a heading, not a spelling
                        convos = seen.setdefault(name, {}).setdefault(heard, [])
                        if source not in convos:
                            convos.append(source)
                    replies += 1
                    if replies >= REPLIES_READ:
                        ask = ""
        return ask_pos if ask and time.time() - ask_ts < 3600 else pos

    def _decide(self, state: dict, past: list[str], names_from, found: dict) -> None:
        d = Dictionary.load_from(self.learner.dictionary_path)
        have = {t.canonical.lower(): t.canonical for t in d.terms}
        mine = None
        # One name per misheard word: the one most conversations agree on
        # ("olama" is Ollama, not Ollamac).
        votes: dict[str, tuple[int, float, str]] = {}
        for name, by_heard in state["seen"].items():
            for heard, cs in by_heard.items():
                v = (agreeing(cs), fuzz.ratio(_flat(heard), _flat(name)), name)
                votes[heard] = max(votes.get(heard, v), v)
        for name, by_heard in list(state["seen"].items()):
            by_heard = {h: cs for h, cs in by_heard.items() if votes[h][2] == name}
            term = have.get(name.lower(), name)
            convos = {c for cs in by_heard.values() for c in cs}
            for heard in by_heard:
                if d.correct(heard).lower() == term.lower():
                    continue
                if mine is None:
                    mine = known_names(names_from)
                sure = (agreeing(convos) >= CONVERSATIONS_NEEDED or name.lower() in have
                        or _flat(name) in mine) and is_safe(d, heard, term, past)
                if sure and learn(self.learner, state, heard, term):
                    found["learned"] += 1
                    d = Dictionary.load_from(self.learner.dictionary_path)
                    have[term.lower()] = term
