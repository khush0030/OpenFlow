"""Smart's fast path: the cleanup that needs no model, and the check that
decides whether a take needs one ([cleanup] smart_only_messy).

Most dictation arrives clean: over 390 takes of 10+ words (2026-12-17..22)
the model gave back the same words for 82%. Those calls cost 0.2-1.5 s after
key-up each, and Groq's free tier allows 100 requests a day per model, so
they also used up the calls the messy takes needed.

local() only removes what is never meant: um / uh, and a function word said
twice in a row. needs_model() leans towards yes: a wasted call costs a few
hundred ms, a missed one pastes a mess.
"""
from __future__ import annotations

import re
from difflib import SequenceMatcher
from os.path import commonprefix

import formatting

_I = re.IGNORECASE

# Function words nobody doubles on purpose. Left out because the double can
# be real speech: "that that", "had had", "is is", "do do", "you you" ("I told
# you you should"), "in in" / "on on" ("log in in the app"), "so so", "no no".
_STUTTER = (r"i|a|an|the|we|they|to|of|and|but|my|our|your|their|if|with|for|"
            r"from|it|because|or|are|was|can")
_DOUBLE_WORD = re.compile(rf"(?<![\w'’-])({_STUTTER})(?:\s+\1)+(?![\w'’-])", _I)
# With a comma between, only the words that can't end a clause: "if you like
# it, it works" is a sentence, "the, the app" never is.
_DOUBLE_COMMA = re.compile(
    r"(?<![\w'’-])(i|a|an|the|we|they|my|our|your|their|and|but|because|if)"
    r"(?:,\s+\1)+(?![\w'’-])", _I)


def local(text: str) -> str:
    """Fillers, seams and stutters out, with no model."""
    out = formatting.repair_seams(formatting.drop_fillers(text))
    for rx in (_DOUBLE_WORD, _DOUBLE_COMMA):
        out = rx.sub(lambda m: m.group(1), out)
    # "though. Mm. What" loses its "Mm" but not its full stop.
    return re.sub(r"(?<!\.)\.\.(?!\.)", ".", out)


# -- Does it need the model? ----------------------------------------------------

_W = r"[\w'’]+"
_CHECKS: tuple[tuple[str, re.Pattern], ...] = (
    # The speaker takes something back.
    ("correction", re.compile(
        r"\b(?:no,? wait|wait,? no|scratch that|delete that|let me rephrase|make that|"
        r"or rather|i mean|sorry|oh no|not that|nahi|nahin|matlab|galti se|ruko|ek minute)\b"
        r"|[,.] (?:no|actually|wait),? ", _I)),
    # The same words again: "I need you to, I need you to", "right right".
    ("repeat", re.compile(rf"\b({_W}(?:\s+{_W}){{0,4}})[,.]?\s+\1\b", _I)),
    # A restart: "I, we got", "I'm like if I'm", "the it is".
    ("restart", re.compile(
        r"\b(?:i|we|he|she|they|it|you)(?:'m|'re|'s)?,? (?:i|we|he|she|they)(?:'m|'re|'s)?\b"
        # "can we, can you", "what are, what is"
        r"|\b(\w+) \w+, \1 \w+"
        r"|\b(?:the|a|an|my|our) (?:i|it|we|you|they|he|she|the|a|an|this)\b", _I)),
    # Padding.
    ("filler", re.compile(
        r"\b(?:you know|like like|i'm like|be like|so like|like really|like very|"
        r"kind of like|sort of like|yaar|basically|and stuff|or something)\b"
        r"|, like\b|\blike,|\b(?:in|of|to|with|for|make|seem|a|the|and|is|was) like\b", _I)),
    # A sentence that stops on a word no sentence ends on.
    ("cut off", re.compile(
        r"\b(?:a|an|the|my|our|your|their|and|but|or|if|because|to|of|with)[.?!](?:\s|$)", _I)),
    # Grammar slips common in this speaker's English.
    ("grammar", re.compile(
        r"\b(?:there's|there is|there was|is there) (?:\w+ )?(?:many|multiple|several|few|two|three)\b"
        r"|\b(?:he|she|it) (?:don't|have|do|were)\b"
        r"|\b(?:explain|told|tell|discuss|suggest) (?:to )?me (?:about )?(?:how|what|why) "
        r"(?:does|do|is|are|did|can)\b"
        r"|\b(?:know|understand|see|check|tell me|show me|idea) (?:how|what|why|where|when) "
        r"(?:does|do|did|is|are|am|can|should|will) (?:i|we|you|he|she|it|they|the|this|that)\b"
        r"|\b(?:shared|discussed) (?:him|her|them)\b"
        r"|(?:^|[.?!] )(?:how|what|why|where|when) (?:we|i|you|they) (?:can|will|should|are)\b[^.!]*\?",
        _I)),
)
# Speech recognition's own "that that" / "had had" are fine as they stand.
_REAL_DOUBLES = frozenset("that had is very really so no yes bye you in on do".split())
_SENTENCE = re.compile(r"[^.!?]+")
# An um in the middle of a sentence often hides a restart ("for the next, um,
# for next Monday"); one after an opening word or two ("So, um, it") doesn't.
_MID_FILLER = re.compile(r"(?:[\w'’-]+[, ]+){3,}(?:u+h+|u+m+|e+r+m*|h+m+|mm+)\b", _I)
RUN_ON_WORDS = 38       # one sentence longer than this wants splitting
RAMBLE_WORDS = 60       # a take this long usually hides something
MANY_ANDS = 4


def why_model(heard: str, text: str | None = None) -> str | None:
    """The first reason `heard` needs the model, or None: paste local().
    text: local(heard), when the caller has it."""
    text = local(heard) if text is None else text
    if re.search(r"[\u0900-\u097F]", text):
        return "hindi"
    if len(formatting._FILLER.findall(heard)) >= 2 or _MID_FILLER.search(heard):
        return "hesitant"
    for name, rx in _CHECKS:
        for m in rx.finditer(text):
            if name == "repeat" and m.group(1).lower() in _REAL_DOUBLES:
                continue
            return name
    for s in _SENTENCE.findall(text):
        w = s.lower().split()
        if len(w) > RUN_ON_WORDS or w.count("and") >= MANY_ANDS:
            return "run-on"
    if len(text.split()) > RAMBLE_WORDS:
        return "long"
    return None


# -- Did the model keep what was said? -------------------------------------------

# Words cleanup may drop freely: grammar words and the usual padding.
_PADDING = frozenset("like basically actually really know mean yeah yaar stuff kind sort "
                     "okay ok right well wait sorry scratch".split()) | formatting.GRAMMAR_WORDS


def lost_too_much(source: str, output: str) -> bool:
    """True when `output` is missing more content than a clean-up explains.
    A word said twice may go down to once; a self-correction may take back a
    few words; more than that is a summary."""
    said = {formatting._stem(w) for w in formatting._word_set(source) if w not in _PADDING}
    kept = {formatting._stem(w) for w in formatting._word_set(output)}
    limit = 6 if any(rx.search(source) for name, rx in _CHECKS if name == "correction") else 2
    return len(said - kept) > max(limit, len(said) // 8)


def plain_hyphens(source: str, output: str) -> str:
    """gpt-oss types U+2011 for "-" ("30\u2011day"), which breaks pasted code
    and search. Put the plain one back unless the speaker's text had it."""
    return output if "\u2011" in source else output.replace("\u2011", "-")


def unspoken(source: str, added: list[str]) -> list[str]:
    """`added` (formatting.new_words) less other forms of a word that was
    said: "very urgency" -> "very urgent" is a grammar fix, not a new word."""
    said = formatting._word_set(source)

    def form_of(a: str, b: str) -> bool:
        n = len(commonprefix([a, b]))
        return n >= 5 and max(len(a), len(b)) - n <= 3
    return [w for w in added if not any(form_of(w, s) for s in said)]


def undo_unspoken(source: str, output: str, extra: list[str]) -> str:
    """`output` with each change that brought in one of the `extra` words put
    back to what was said, and every other change kept. One "enter" -> "join"
    used to cost the take its whole cleanup."""
    bad = set(extra)
    src, out = source.split(), re.findall(r"\S+\s*", output)

    def norm(tokens):
        return [re.sub(r"^\W+|\W+$", "", t).lower().replace("’", "'") for t in tokens]
    parts: list[str] = []
    for op, a, b, c, d in SequenceMatcher(None, norm(src), norm(out), autojunk=False).get_opcodes():
        if op != "equal" and bad & set(formatting._word_set("".join(out[c:d]))):
            tail = re.search(r"\s*$", out[d - 1]).group() if d > c else " "
            if b > a:
                parts.append(" ".join(src[a:b]) + (tail or " "))
        else:
            parts.append("".join(out[c:d]))
            if parts[-1] and not parts[-1][-1].isspace():
                parts[-1] += " "
    return "".join(parts).strip()
