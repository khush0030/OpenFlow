"""Names that speech recognition spells a new way every time.

Dictionary hints catch the spellings someone has listed. These two passes
catch the rest, for names that are in the dictionary only:

- by_sound(): a long name by its consonants. "Altaflog", "Altarfloc" and
  "Altaf Lok" all carry Oltaflock's L-T-F-L-K.
- by_context(): a name heard as an ordinary word ("cloud code", "deploy it
  on versus"). The word changes only where the sentence rules out its
  everyday meaning, so "Google Cloud" and "Sarvam versus Groq" stay.
"""
from __future__ import annotations

import mmap
import re
from functools import lru_cache

from rapidfuzz import fuzz

_WORD = re.compile(r"[^\W_]+(?:['’][^\W_]+)*")
_I = re.IGNORECASE

# Fewer consonants than this say too little ("Vercel" and "for sale").
MIN_SOUNDS = 4
MAX_WORDS = 3

_SPELL = (("ough", "f"), ("ph", "f"), ("ck", "k"), ("tch", "C"), ("ch", "C"), ("sh", "C"),
          ("x", "ks"), ("q", "k"), ("z", "s"), ("v", "f"), ("d", "t"), ("b", "p"), ("g", "k"))


def sounds(text: str) -> str:
    """The consonants of `text` as they sound. R is left out: recognition
    adds and drops it ("Superbase", "Altarflock")."""
    s = re.sub(r"[^a-z]", "", text.lower())
    s = re.sub(r"c(?=[eiy])", "s", s)
    for a, b in _SPELL:
        s = s.replace(a, b)
    s = s.replace("c", "k")
    s = re.sub(r"[aeiouyhwr]", "", s)
    return re.sub(r"(.)\1+", r"\1", s)


# macOS's own word list. Looked at only when a word nearly matches a name, so
# it is searched on disk rather than held in memory (235k words).
WORD_LIST = "/usr/share/dict/words"


def _in_list(m: mmap.mmap, word: str) -> bool:
    """Binary search: the list is sorted, ignoring case."""
    want, lo, hi = word.encode(), 0, len(m)
    while lo < hi:
        mid = (lo + hi) // 2
        start = m.rfind(b"\n", 0, mid) + 1
        end = m.find(b"\n", start)
        end = len(m) if end < 0 else end
        line = m[start:end].lower()
        if line == want:
            return True
        if line < want:
            lo = end + 1
        else:
            hi = start
    return False


@lru_cache(maxsize=2048)
def is_english(word: str) -> bool:
    w = word.lower()
    forms = {w}
    for suf, rep in (("s", ""), ("es", ""), ("ies", "y"), ("ed", ""), ("ed", "e"),
                     ("ing", ""), ("ing", "e")):
        if w.endswith(suf) and len(w) - len(suf) >= 3:
            forms.add(w[: -len(suf)] + rep)
    try:
        with open(WORD_LIST, "rb") as f, mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as m:
            return any(_in_list(m, x) for x in forms)
    except (OSError, ValueError):
        return False


def _squash(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", text.lower())


def fit(name: str, text: str, start: int, end: int) -> str:
    """`name` for text[start:end]: lowercase inside an address or a link
    ("hello@altaflok.ai" -> "hello@oltaflock.ai")."""
    if text[max(0, start - 1):start] == "@" or re.match(r"\.[a-z]{2,}\b", text[end:end + 8]) \
            or re.match(r"@\w", text[end:end + 2]):
        return re.sub(r"\s+", "", name).lower()
    return name


def by_sound(text: str, names: list[str]) -> str:
    """Respell stretches of 1-3 words that sound like one of `names`."""
    targets = []
    for n in names:
        key = sounds(n)
        if len(key) >= MIN_SOUNDS and n.isascii():
            targets.append((n, key, _squash(n)))
    if not targets:
        return text
    words = list(_WORD.finditer(text))
    known = {_squash(n) for n in names}
    out, pos, i = [], 0, 0
    while i < len(words):
        hit = None
        # Shortest first, so "Altaflok AI" keeps its AI.
        for k in range(1, min(MAX_WORDS, len(words) - i) + 1):
            a, b = words[i].start(), words[i + k - 1].end()
            piece = text[a:b]
            # One run of words: no comma or full stop inside.
            if re.search(r"[^\w\s'’-]|\d", piece):
                break
            sq = _squash(piece)
            if sq in known and k == 1:
                break
            key = sounds(piece)
            if len(key) < MIN_SOUNDS:
                continue
            if k > 1 and sounds(text[words[i + 1].start():b]) == key:
                break       # the first word adds nothing: start at the next
            for name, want, flat in targets:
                if key != want or (sq[0] in "aeiou") != (flat[0] in "aeiou"):
                    continue
                floor = 70 if len(want) < 5 else 55
                if (abs(len(sq) - len(flat)) <= 3 and fuzz.ratio(sq, flat) >= floor
                        # Real words ("alter flock") change only by a listed hint.
                        and not all(is_english(w.group()) for w in words[i:i + k])):
                    hit = (a, b, name, k)
                    break
            if hit:
                break
        if hit:
            a, b, name, k = hit
            out += [text[pos:a], fit(name, text, a, b)]
            pos, i = b, i + k
        else:
            i += 1
    return "".join(out) + text[pos:]


# -- Ordinary words --------------------------------------------------------------

_NOT_CLAUDE = (r"(?<!google )(?<!adobe )(?<!creative )(?<!\bg )(?<!aws )(?<!azure )"
               r"(?<!oracle )(?<!private )(?<!public )")
_CONTEXT: dict[str, tuple[tuple[re.Pattern, str], ...]] = {
    "claude": (
        (re.compile(_NOT_CLAUDE + r"\bcloud code\b", _I), "Claude Code"),
        (re.compile(r"\bcloud\.ai\b", _I), "claude.ai"),
        (re.compile(r"\bcloud\.md\b", _I), "CLAUDE.md"),
        (re.compile(_NOT_CLAUDE + r"\bcloud(?= (?:artifacts?|skills?|subscription|limits?|"
                    r"plan usage|max plan|pro plan|opus|sonnet|haiku|desktop app|chat|"
                    r"(?:and|or) (?:codex|chatgpt|gemini)))\b", _I), "Claude"),
        (re.compile(r"\b(?<=ask )cloud\b|\b(?<=tell )cloud\b", _I), "Claude"),
    ),
    "vercel": (
        # No sentence puts "versus" after an article or a preposition.
        (re.compile(r"\b(?:(?<=on )|(?<=to )|(?<=in )|(?<=into )|(?<=from )|(?<=via )|"
                    r"(?<=the )|(?<=my )|(?<=our )|(?<=your )|(?<=using )|(?<=through ))"
                    r"versus\b", _I), "Vercel"),
        (re.compile(r"\bversus(?= (?:cli|dashboard|deployments|project|url|logs)\b)", _I),
         "Vercel"),
    ),
    # "cling" is a verb; the video model comes with a version or "avatar".
    "kling": ((re.compile(r"\bcling(?= (?:ai|avatars?|\d))", _I), "Kling"),),
}
# "sounds like: Bath, Bark" in a term's context field: a name whose
# sound-alikes are ordinary words. They change only when recognition itself
# wrote a capital mid-sentence, after a word that leads to a person.
_SOUNDS_LIKE = re.compile(r"sounds like:\s*(.+)", _I)
_TO_PERSON = (r"(?:to|from|with|by|for|that|ask|asked|tell|told|and|using|interview|"
              r"call|called|through|than)")


def by_context(text: str, terms) -> str:
    for t in terms:
        for rx, name in _CONTEXT.get(t.canonical.lower(), ()):
            text = rx.sub(name, text)
        m = _SOUNDS_LIKE.search(t.context or "")
        if m:
            alts = "|".join(re.escape(w.strip().capitalize())
                            for w in m.group(1).split(",") if w.strip())
            text = re.sub(rf"\b((?i:{_TO_PERSON})) (?:{alts})\b(?! [A-Z])",
                          lambda x: f"{x.group(1)} {t.canonical}", text)
    return text
