"""Auto-formatting ([formatting] auto): lists, paragraphs, spoken line breaks
and email layout, in every tone except Raw.

Pure text in, text out; the daemon decides when to call a model. Most of it
is deterministic and free:

- spoken "new line" / "new paragraph" become line breaks,
- in a mail app the greeting and sign-off go on their own lines,
- spoken numbered and bulleted lists are laid out (lists.py).

Only paragraph breaks in a long dictation want a model (where the topic
changes is a judgement call). Verbatim asks the model only for the numbers
of the sentences that start a paragraph and inserts the breaks itself
(break_paragraphs), so no word can change; a failed call pastes the
deterministic result. (Lists used to go to the model when the last
item ran on into more sentences; the live model kept inventing lead-ins,
so lists.py now decides that itself.) The cleanup tones
already make a model call, so they get prompt notes instead (notes()).

Plain short dictation finds no structure and never reaches a model.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

import lists
from lists import SpokenList, words

# A dictation longer than this (in words) may want paragraph breaks.
LONG_WORDS = 60

_END = r"(?![\wऀ-ॿ])"
_FLAGS = re.IGNORECASE

# -- Spoken line breaks ---------------------------------------------------------

_COMMAND = re.compile(
    rf"(?P<pre>[.,;:!?]?)\s*(?<![\wऀ-ॿ])"
    rf"(?:(?P<para>new\s+paragraph|next\s+paragraph|naya\s+paragraph|nayi\s+para)"
    rf"|(?P<line>new\s*line|next\s+line|nayi\s+line|naya\s+line)){_END}"
    rf"(?P<post>\s*[.,;:!?]?)", _FLAGS)
# Content, not a command: "a new line of products", "the next paragraph is".
_DET_BEFORE = re.compile(rf"(?:^|\s)(?:a|an|the|this|that|one|another|each|every|"
                         rf"our|my|your|their|his|her|its|whole|entire){_END}\s*$", _FLAGS)
_OF_AFTER = re.compile(rf"\s*(?:of|about|on|for|is|was|will|should|in|to|from|manager|"
                       rf"items?|break){_END}", _FLAGS)
_GREETING = re.compile(rf"^\s*(?:hi|hello|hey|dear|hiya|greetings|good\s+(?:morning|"
                       rf"afternoon|evening)|namaste){_END}", _FLAGS)
_SIGNOFF_WORDS = (r"(?:thanks(?:\s+(?:and|&)\s+regards)?|thank\s+you|many\s+thanks|"
                  r"(?:best|warm|kind|warmest)?\s*regards|best(?:\s+wishes)?|cheers|"
                  r"sincerely|yours\s+(?:sincerely|truly|faithfully)|warmly|take\s+care)")
_SIGNOFF_ONLY = re.compile(rf"^\s*{_SIGNOFF_WORDS}\s*$", _FLAGS)


def _closing_comma(segment: str) -> bool:
    """Greetings and sign-offs keep the comma before a break ("Hi Rahul,")."""
    line = segment.rsplit("\n", 1)[-1]
    return bool(_GREETING.match(line) and len(words(line)) <= 4) or bool(
        _SIGNOFF_ONLY.match(line))


def has_commands(text: str) -> bool:
    return _find_commands(text) != []


def _find_commands(text: str) -> list[re.Match]:
    out = []
    for m in _COMMAND.finditer(text):
        before = text[:m.start("para") if m.group("para") else m.start("line")]
        after = text[m.end():]
        if _DET_BEFORE.search(before):
            continue
        if not m.group("post").strip() and _OF_AFTER.match(after):
            continue
        # "new line" needs a pause around it (punctuation, or the text's
        # edge); "new paragraph" is never ordinary speech without an article.
        if m.group("line") and not (m.group("pre") or m.group("post").strip()
                                    or not before.strip() or not after.strip()):
            continue
        out.append(m)
    return out


def apply_commands(text: str) -> str:
    """Turn spoken "new line" / "new paragraph" into line breaks."""
    found = _find_commands(text)
    if not found:
        return text
    out, pos = [], 0
    for m in found:
        seg = _cap(text[pos:m.start()].lstrip()) if pos else text[:m.start()]
        brk = "\n\n" if m.group("para") else "\n"
        stripped = seg.rstrip()
        pre = m.group("pre")
        if pre == "," and not _closing_comma(stripped):
            pre = "."
        if pre in (";", ":"):
            pre = "."
        if stripped and not pre and stripped[-1] not in ".!?,:" and not _closing_comma(stripped):
            pre = "."
        out.append(stripped + (pre if stripped else "") + brk)
        pos = m.end()
    out.append(_cap(text[pos:].lstrip()))
    return "".join(out).strip()


def _cap(s: str) -> str:
    return s[:1].upper() + s[1:] if s[:1].islower() else s


# -- Email layout --------------------------------------------------------------

_GREET_LINE = re.compile(
    rf"^(?P<g>\s*(?:hi|hello|hey|dear|hiya|good\s+(?:morning|afternoon|evening))"
    rf"(?:\s+[\w.'’-]+){{0,3}}?)\s*[,.!:]\s+(?=\S)", _FLAGS)
_SIGN_LINE = re.compile(
    # Sign-off words in any case; the name must be capitalised.
    rf"(?:(?<=[.!?])|^)\s*(?P<s>(?i:{_SIGNOFF_WORDS}))\s*[,.]?\s+"
    rf"(?P<name>[A-Z][\w'’-]*(?:\s+[A-Z][\w'’-]*){{0,2}})\.?\s*$")
_SIGN_ALONE = re.compile(rf"(?<=[.!?])\s*(?P<s>(?:best|warm|kind|warmest)?\s*regards|"
                         rf"thanks\s+(?:and|&)\s+regards|yours\s+(?:sincerely|truly|faithfully))"
                         rf"[,.]?\s*$", _FLAGS)


def email_layout(text: str) -> str:
    """Greeting and sign-off on their own lines ("Hi Rahul,\\n\\n…\\n\\nThanks,\\nKhush")."""
    out = text
    m = _GREET_LINE.match(out)
    if m and "\n" not in out[:m.end()]:
        out = _cap(m.group("g").strip()) + ",\n\n" + _cap(out[m.end():])
    s = _SIGN_LINE.search(out) or _SIGN_ALONE.search(out)
    if s and s.start() > 0:
        body = out[:s.start()].rstrip()
        sign = s.group("s").strip()
        sign = sign[:1].upper() + sign[1:]
        name = s.groupdict().get("name")
        out = body + "\n\n" + sign + "," + (f"\n{name}" if name else "")
    return out


def has_email_parts(text: str) -> bool:
    return email_layout(text) != text


# -- Structure -----------------------------------------------------------------

@dataclass
class Structure:
    commands: bool = False
    spoken_list: SpokenList | None = None
    long: bool = False
    email: bool = False
    removable: list[tuple[int, int]] = field(default_factory=list)

    def __bool__(self) -> bool:
        return self.commands or self.spoken_list is not None or self.long or self.email


def detect(text: str, *, email: bool = False) -> Structure:
    """What there is to format. Cheap: regexes only. email: the text goes
    into a mail app."""
    s = Structure()
    s.commands = has_commands(text)
    s.spoken_list = lists.find(text)
    s.long = len(text.split()) > LONG_WORDS and "\n\n" not in text
    s.email = email and has_email_parts(text)
    return s


def notes(s: Structure) -> list[str]:
    """Prompt notes (prompts.FORMAT_NOTES) for a cleanup tone's model call."""
    from prompts import FORMAT_NOTES
    out = []
    if s.spoken_list is not None:
        out.append(FORMAT_NOTES[s.spoken_list.kind])
    elif s.long and not s.commands:
        out.append(FORMAT_NOTES["paragraphs"])
    if s.commands:
        out.append(FORMAT_NOTES["breaks"])
    if s.email:
        out.append(FORMAT_NOTES["email"])
    return out


@dataclass
class Local:
    text: str          # the deterministic result
    model_tasks: list[str] = field(default_factory=list)   # keys of prompts.FORMAT_TASKS


def format_local(text: str, *, email: bool = False) -> Local:
    """Everything Python can do on its own, and what (if anything) is left
    for a model. model_tasks is empty when `text` is final."""
    out = apply_commands(text)
    if email:
        out = email_layout(out)
    tasks: list[str] = []
    found = lists.find(out)
    if found is not None:
        out = lists.render(found)
    # Paragraphs: a long run of prose the speaker didn't break up or list.
    spoken_breaks = out != text and has_commands(text)
    if (found is None and not spoken_breaks
            and max(len(c.split()) for c in out.split("\n\n")) > LONG_WORDS):
        tasks.append("paragraphs")
    return Local(text=out, model_tasks=tasks)


# -- Safety check ----------------------------------------------------------------

_LIST_MARK = re.compile(r"^\s*(?:\d{1,2}[.)]|[-•*–])\s+", re.MULTILINE)


def same_words(source: str, output: str,
               removable: list[tuple[int, int]] | None = None) -> bool:
    """True if `output` has exactly the words of `source`, in order, except
    that words inside `removable` spans of `source` (spoken list cues) may
    be left out. List markers ("1.", "-") at line starts don't count.
    Formatting may change punctuation, case and line breaks, nothing else."""
    out_words = words(_LIST_MARK.sub("", output))
    spans = removable or []
    src: list[tuple[str, bool]] = []
    for m in lists._WORD.finditer(source):
        drop = any(s <= m.start() < e for s, e in spans)
        src.append((m.group().lower().replace("’", "'"), drop))
    # Smallest edit that only skips removable words: a two-row DP, since a
    # cue word ("one") can also be a content word nearby.
    n, k = len(src), len(out_words)
    reach = [False] * (k + 1)
    reach[0] = True
    for word, drop in src:
        nxt = [False] * (k + 1)
        for j in range(k + 1):
            if not reach[j]:
                continue
            if drop:
                nxt[j] = True
            if j < k and out_words[j] == word:
                nxt[j + 1] = True
        reach = nxt
        if not any(reach):
            return False
    return reach[k]


def removable_spans(text: str) -> list[tuple[int, int]]:
    """Spans a model may drop from `text`: its spoken list cues."""
    found = lists.find(text)
    return list(found.removable) if found else []


# -- Paragraph breaks by sentence number ------------------------------------------
# Verbatim's paragraph call asks the model only *where* paragraphs start, by
# sentence number, and Python inserts the breaks: the reply is a few tokens
# instead of the whole dictation again (measured ~2.1 s -> ~0.2 s on a
# 150-word take with sarvam-105b), and no word can change.

# The spaces after a sentence end: . ! ? optionally closed by a quote/bracket.
_SENTENCE_GAP = re.compile(r"(?:(?<=[.!?])|(?<=[.!?][\"'”’)\]]))[ \t]+(?=\S)")


def _sentence_parts(text: str) -> tuple[list[str], list[str]]:
    """(sentences, gaps) with text == s1 + g1 + s2 + g2 + ... + s_last."""
    sentences: list[str] = []
    gaps: list[str] = []
    pos = 0
    for m in _SENTENCE_GAP.finditer(text):
        sentences.append(text[pos:m.start()])
        gaps.append(m.group())
        pos = m.end()
    sentences.append(text[pos:])
    return sentences, gaps


def numbered_sentences(text: str) -> tuple[str, int]:
    """`text` with each sentence prefixed "[n] " (1-based), and the count."""
    sentences, _ = _sentence_parts(text)
    return " ".join(f"[{i}] {s}" for i, s in enumerate(sentences, 1)), len(sentences)


def parse_paragraph_starts(reply: str, count: int) -> list[int]:
    """Sentence numbers in 2..count from a reply like "4, 9". Anything else
    is ignored, so "none" (or chatter without numbers) means no breaks."""
    nums = {int(n) for n in re.findall(r"\d+", reply or "")}
    return sorted(n for n in nums if 2 <= n <= count)


def break_paragraphs(text: str, starts: list[int]) -> str:
    """Start a new paragraph (blank line) at each 1-based sentence number in
    `starts`. Only the spaces between sentences change, never a word."""
    sentences, gaps = _sentence_parts(text)
    want = set(starts)
    out = [sentences[0]]
    for i, (gap, sentence) in enumerate(zip(gaps, sentences[1:]), 2):
        out.append("\n\n" if i in want else gap)
        out.append(sentence)
    return "".join(out)


# -- Speech-recognition repairs (2026-10-18) -------------------------------
# Deterministic fixes that run before any model, so they hold whichever
# cleanup provider answers (or none).

# A full stop followed by a lowercase word: speech recognition closed an
# utterance mid-sentence ("not the discount. account code"). Saaras never
# starts a real sentence in lowercase. Abbreviations keep their dot.
_ABBREV = {"etc", "vs", "approx", "mr", "mrs", "ms", "dr", "st", "no", "jr", "sr", "ft"}
_MID_STOP = re.compile(r"(?<![.\w])([A-Za-z][A-Za-z'’]+)\. (?=[a-z])")
# The same word either side of a full stop: "message. message", "actually.
# Actually made". One short word that starts a sentence ("it. It works") is
# ordinary speech and stays.
_STOP_REPEAT = re.compile(r"\b([A-Za-z][A-Za-z'’]*)\. (\1)\b", re.IGNORECASE)


# Words no sentence ends on. After a conjunction a full stop is a seam even
# when the next utterance came back capitalised ("came to mind if. You
# are", 2026-10); after an article it is as often a restart ("make a. So a
# 3D printed case"), which stays as heard.
_OPEN_CONJUNCTIONS = frozenset(
    "and but or nor if because whether although unless than".split())
OPEN_ENDS = _OPEN_CONJUNCTIONS | frozenset("a an the my your our their its whose".split())
_OPEN_STOP = re.compile(r"\b([a-z]+)\. ([A-Z][a-z'’]*)\b")
# Capitalised words the seam rule may lower: common words, never a name.
_COMMON_STARTS = frozenset("""
a an the this that these those there here it you we they he she one some any
all no not is are was were do does did can could will would should have has
had am be and but or so then also just like really maybe still even what how
why when where who which if because as for to in on at with of from about my
your our their his her me us them yeah yes ok okay actually basically very
more most get go make need want know think let please
""".split())


def ends_open(text: str) -> bool:
    """True when `text` stops mid-sentence: no closing . ? ! or a closing
    stop after a word no sentence ends on ("...came to mind if.")."""
    text = (text or "").rstrip()
    if not text or text[-1] not in ".?!":
        return True
    return text[-1] == "." and text.split()[-1].rstrip(".").lower() in OPEN_ENDS


def repair_seams(text: str) -> str:
    """Undo speech recognition's mid-sentence full stops and words doubled
    across them. Keeps every word that was actually said."""
    def repeat(m: re.Match) -> str:
        second = m.group(2)
        if second[:1].isupper() and len(second) < 5:
            return m.group(0)
        return m.group(1)
    text = _STOP_REPEAT.sub(repeat, text)

    def stop(m: re.Match) -> str:
        if m.group(1).lower() in _ABBREV:
            return m.group(0)
        return m.group(1) + " "
    text = _MID_STOP.sub(stop, text)

    def open_stop(m: re.Match) -> str:
        if m.group(1) not in _OPEN_CONJUNCTIONS:
            return m.group(0)
        nxt = m.group(2)
        if nxt.lower() == m.group(1):          # "and. And he" -> "and he"
            return m.group(1)
        if nxt.lower() in _COMMON_STARTS:
            nxt = nxt.lower()
        return f"{m.group(1)} {nxt}"
    return _OPEN_STOP.sub(open_stop, text)


# A stumble the grammar pass is needed for even in a short take: a word said
# twice ("right right") or an article that runs into a pronoun ("The it is").
_DOUBLED = re.compile(r"\b([A-Za-z']+)[,.]? \1\b", re.IGNORECASE)
_RESTART = re.compile(r"\b(?:the|a|an) (?:i|it|we|you|they|he|she)\b", re.IGNORECASE)


def has_stumble(text: str) -> bool:
    return bool(_DOUBLED.search(text or "") or _RESTART.search(text or ""))


# Hesitation sounds only: never "like", "so", "basically" (those can carry
# meaning; the cleanup model judges them).
_FILLER = re.compile(
    r"(?P<pre>[,;]?)[ \t]*(?<![\w'’-])(?:u+h+|u+m+|e+r+m+|e+r+|h+m+|a+h+|mm+)(?![\w'’-])"
    r"(?P<post>[,.!?…]*)", re.IGNORECASE)
_CAP = "\x00"     # marks a letter that now starts a sentence
_CONJUNCTIONS = {"and", "but", "so", "or", "because", "then", "also"}


def drop_fillers(text: str) -> str:
    """Remove um / uh / er / hmm and tidy the punctuation and capitals
    around them: "Uh, the app" -> "The app", "And, um, the image" -> "And the
    image"."""
    def sub(m: re.Match) -> str:
        before = text[:m.start()].rstrip(" \t")
        post = m.group("post").rstrip(",")
        if post:
            return post
        # At a sentence start the next word takes the capital.
        if not before or before[-1] == "\n":
            return _CAP
        if before[-1] in ".!?":
            return " " + _CAP
        # "Yes, um, maybe" keeps its comma; "And, um, the image" doesn't.
        if m.group("pre") and m.group("post").startswith(","):
            last = before.rstrip(",;").split()[-1:] or [""]
            if last[0].lower() not in _CONJUNCTIONS:
                return ","
        return ""
    out = _FILLER.sub(sub, text)
    out = re.sub(_CAP + r"[\s,;]*([a-z])", lambda m: m.group(1).upper(), out).replace(_CAP, "")
    out = re.sub(r"[ \t]{2,}", " ", out)
    out = re.sub(r"[ \t]+([,.!?;:])", r"\1", out)
    out = re.sub(r"([,;:])\s*([,.!?;:])", r"\2", out)       # ", ." -> "."
    out = re.sub(r"(^|\n)[ \t]*[,;.]\s*", r"\1", out)        # leading ", "
    out = re.sub(r"[ \t]+(\n|$)", r"\1", out)
    return out.strip() if out.strip() else text


# -- No new words (Smart) -----------------------------------------------------
# Smart may drop words and fix grammar, never put words in the speaker's
# mouth (2026-10-18: "never pick up words that I'm not saying"). A reply
# with a content word the transcript doesn't have is not pasted.

# What a grammar fix may add: articles, pronouns, auxiliaries, prepositions,
# conjunctions. Nothing that carries meaning of its own.
GRAMMAR_WORDS = frozenset("""
a an the this that these those it its it's i me my we us our you your he him
his she her they them their there here who whom whose which what
am is are was were be been being do does did have has had will would shall
should can could may might must not no
to of in on at by for from with into onto about as than then so and or but
if because while when where how also too very just
""".split())

_CONTRACTIONS = (("n't", " not"), ("'ve", " have"), ("'re", " are"), ("'ll", " will"),
                 ("'m", " am"), ("'d", " would"), ("'s", ""))
_IRREGULAR = {"won't": "will not", "can't": "can not", "cannot": "can not",
              "shan't": "shall not", "ain't": "am not"}
_WORD = re.compile(r"[0-9]+(?:[.,][0-9]+)*|[^\W\d_]+(?:['’][^\W\d_]+)*", re.UNICODE)


def _stem(w: str) -> str:
    for suf in ("ing", "ed", "es", "ly", "s"):
        if len(w) - len(suf) >= 3 and w.endswith(suf):
            return w[: -len(suf)]
    return w


def _word_set(text: str) -> list[str]:
    out: list[str] = []
    for tok in _WORD.findall((text or "").replace("’", "'").lower()):
        tok = _IRREGULAR.get(tok, tok)
        for suf, rep in _CONTRACTIONS:
            if tok.endswith(suf) and len(tok) > len(suf):
                tok = tok[: -len(suf)] + rep
                break
        out.extend(tok.split())
    return out


def dropped_words(source: str, output: str) -> int:
    """How many of the source's words are gone from `output` (by crude
    stem, counted with multiplicity)."""
    from collections import Counter
    left = Counter(_stem(w) for w in _word_set(source))
    left.subtract(Counter(_stem(w) for w in _word_set(output)))
    return sum(n for n in left.values() if n > 0)


def new_words(source: str, output: str, allowed=()) -> list[str]:
    """Content words in `output` that `source` never said: not in the
    source (by crude stem), not a grammar word, not an allowed term (the
    dictionary, names on screen)."""
    have = {_stem(w) for w in _word_set(source)}
    for term in allowed or ():
        have.update(_stem(w) for w in _word_set(term))
    seen, extra = set(), []
    for w in _word_set(output):
        if w.isdigit() and int(w) <= 20:     # list numbering ("1. ", "2. ")
            continue
        if w in GRAMMAR_WORDS or _stem(w) in have or w in seen:
            continue
        seen.add(w)
        extra.append(w)
    return extra
