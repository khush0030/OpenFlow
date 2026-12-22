"""Custom dictionary: cleanup-prompt glossary + post-transcription fuzzy correction."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Iterable

from rapidfuzz import fuzz, process

from config import DICT_PATH, ensure_dirs
import soundalike
from formatting import GRAMMAR_WORDS


# A shorter word is one letter from too many others ("bath" / "Barth").
FUZZY_MIN_CHARS = 6


def near_miss(heard: str, key: str, canonical: str) -> bool:
    """May `heard` stand for dictionary entry `key` when it isn't spelled
    exactly like it? Never when it is ordinary English ("motion" is not
    Remotion) or the name with an ending ("WhatsApped")."""
    if len(heard) < FUZZY_MIN_CHARS or heard[0] != key[0]:
        return False
    if re.fullmatch(re.escape(canonical.lower()) + r"(?:s|ed|ing)", heard):
        return False
    parts = heard.split()
    if len(parts) > 1 and any(w in GRAMMAR_WORDS for w in parts):
        return False
    return not all(soundalike.is_english(w) for w in parts)


@dataclass
class Term:
    canonical: str
    phonetic_hints: list[str] = field(default_factory=list)
    language: str = "both"           # "en", "hi", "both"
    context: str | None = None


@dataclass
class Dictionary:
    terms: list[Term] = field(default_factory=list)

    # -- IO --------------------------------------------------------------

    @classmethod
    def load(cls) -> "Dictionary":
        ensure_dirs()
        return cls.load_from(DICT_PATH)

    @classmethod
    def load_from(cls, path: Path) -> "Dictionary":
        path = Path(path)
        if not path.exists():
            return cls()
        data = json.loads(path.read_text())
        terms = [Term(**t) for t in data.get("terms", [])]
        return cls(terms=terms)

    def save(self) -> None:
        ensure_dirs()
        self.save_to(DICT_PATH)

    def save_to(self, path: Path) -> None:
        # Sort by canonical (case-insensitive) so file diffs stay tidy and
        # the editor's row order matches DESIGN_INTEGRATION §8 acceptance.
        sorted_terms = sorted(self.terms, key=lambda t: t.canonical.lower())
        payload = {"terms": [asdict(t) for t in sorted_terms]}
        Path(path).write_text(json.dumps(payload, indent=2, ensure_ascii=False))

    # -- Mutators --------------------------------------------------------

    def add(self, canonical: str, hints: Iterable[str] = (), language: str = "both",
            context: str | None = None) -> None:
        # de-dupe by canonical (case-insensitive)
        for t in self.terms:
            if t.canonical.lower() == canonical.lower():
                t.phonetic_hints = sorted(set(list(t.phonetic_hints) + [h.lower() for h in hints]))
                if language:
                    t.language = language
                if context:
                    t.context = context
                return
        self.terms.append(Term(
            canonical=canonical,
            phonetic_hints=sorted({h.lower() for h in hints}),
            language=language,
            context=context,
        ))

    def remove(self, canonical: str) -> bool:
        before = len(self.terms)
        self.terms = [t for t in self.terms if t.canonical.lower() != canonical.lower()]
        return len(self.terms) < before

    # -- Cleanup glossary -------------------------------------------------

    def initial_prompt(self, max_tokens: int = 200, language: str | None = None) -> str | None:
        eligible = [t for t in self.terms if language is None or t.language in ("both", language)]
        if not eligible:
            return None
        # Approximate token budget by 4-char/token heuristic.
        budget_chars = max_tokens * 4
        names = []
        running = len("Glossary of terms that may appear: ")
        for t in eligible:
            piece = t.canonical
            if running + len(piece) + 2 > budget_chars:
                break
            names.append(piece)
            running += len(piece) + 2
        if not names:
            return None
        return "Glossary of terms that may appear: " + ", ".join(names) + "."

    # -- Post-correction -------------------------------------------------

    _WORD_RE = re.compile(r"\w+|\W+", re.UNICODE)

    def correct(self, text: str, threshold: int = 85) -> str:
        if not text or not self.terms:
            return text

        # Build hint -> canonical map and a flat list of hints + canonicals.
        choices: dict[str, str] = {}
        for t in self.terms:
            for h in t.phonetic_hints:
                choices[h.lower()] = t.canonical
            choices[t.canonical.lower()] = t.canonical

        if not choices:
            return text
        by_size: dict[int, list[str]] = {}
        for key in choices:
            by_size.setdefault(len(key.split()), []).append(key)

        # Token-by-token + bigram pass.
        tokens = self._WORD_RE.findall(text)
        # Multi-word phrases (up to 3 words) pass first.
        joined = "".join(tokens)
        words_idx = [i for i, tok in enumerate(tokens) if tok.strip() and tok.strip().isalpha()]

        # Greedy n-gram replacement (3 -> 2 -> 1).
        def try_replace_window(start: int, length: int) -> int | None:
            phrase_tokens = []
            covered_word_idxs: list[int] = []
            i = start
            while i < len(tokens) and len(covered_word_idxs) < length:
                phrase_tokens.append(tokens[i])
                if tokens[i].strip() and tokens[i].strip().isalpha():
                    covered_word_idxs.append(i)
                i += 1
            phrase = "".join(phrase_tokens).strip()
            if not phrase:
                return None
            # Only entries of the same word count: a 3-word window scored
            # against a 2-word hint ("pro munch or" ~ "pro munch", 86) would
            # swallow the extra word.
            same_size = by_size.get(len(covered_word_idxs))
            if not same_size:
                return None
            # Everyday words are never a misheard name: "so if I" is not
            # "Shopify" (a hint once made it one, three times).
            if all(tokens[k].lower() in GRAMMAR_WORDS for k in covered_word_idxs):
                return None
            # A figure, comma or full stop inside is more than one name:
            # "C-Dance 2.0" once lost its 2.
            if re.search(r"[^\W\d_][^\w\s-]|[\d,;:!?]", phrase[:-1]):
                return None
            heard = re.sub(r"[\s-]+", " ", phrase.lower())
            if heard in same_size:
                match = (heard, 100.0, 0)
            else:
                match = process.extractOne(heard, same_size, scorer=fuzz.ratio)
                # "WhatsApp app": one of the words is the name already.
                if len(covered_word_idxs) > 1 and any(
                        tokens[k].lower() in choices for k in covered_word_idxs):
                    match = None
                if match and not near_miss(heard, match[0], choices[match[0]]):
                    match = None
            pair = [tokens[k].lower() for k in covered_word_idxs]
            if (not (match and match[1] >= threshold) and len(pair) == 2
                    and all(len(w) > 1 and w not in GRAMMAR_WORDS for w in pair)
                    and not any(process.extractOne(w, by_size.get(1, []), scorer=fuzz.ratio,
                                                   score_cutoff=threshold) for w in pair)):
                # A one-word name heard as two ("Alta Flock" for Oltaflock):
                # the pair run together, against one-word entries. Never with
                # an everyday word ("shop if" is not Shopify) or a word that
                # is a name already ("Supabase CLI" keeps its CLI).
                match = process.extractOne("".join(pair), by_size.get(1, []), scorer=fuzz.ratio)
                if match and all(soundalike.is_english(w) for w in pair) and match[1] < 100:
                    match = None        # "clouds are" is not Cloudflare
            if match and match[1] >= threshold:
                canonical = choices[match[0]]
                if canonical.islower() and phrase[:1].isupper():
                    canonical = canonical[:1].upper() + canonical[1:]
                first = covered_word_idxs[0]
                last = covered_word_idxs[-1]
                before = "".join(tokens[:first])
                tokens[first] = soundalike.fit(
                    canonical, before + phrase + "".join(tokens[last + 1:last + 4]),
                    len(before), len(before) + len(phrase))
                # Blank everything between first and last covered word (inclusive)
                # so spacing collapses cleanly.
                for idx in range(first + 1, last + 1):
                    tokens[idx] = ""
                return i
            return None

        wi = 0
        while wi < len(words_idx):
            start_tok_idx = words_idx[wi]
            replaced = None
            for length in (3, 2, 1):
                if wi + length > len(words_idx):
                    continue
                replaced = try_replace_window(start_tok_idx, length)
                if replaced is not None:
                    wi += length
                    break
            if replaced is None:
                wi += 1

        out = soundalike.by_sound("".join(tokens), [t.canonical for t in self.terms])
        return soundalike.by_context(out, self.terms)
