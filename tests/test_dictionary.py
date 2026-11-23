"""Dictionary fuzzy-correction unit tests."""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from dictionary import Dictionary


def make_dict() -> Dictionary:
    d = Dictionary()
    d.add("Oltaflock", hints=["oh la flock", "ola flock", "olaf lock", "oltaflok"], language="en", context="company")
    d.add("Bhopal", hints=["bopal", "bhopaal", "bopaal"], language="both")
    d.add("Khaana", hints=["kana", "khana", "khaanaa"], language="both", context="product")
    d.add("Bangalore", hints=["bangaluru", "bengaluru", "bangaloor"], language="both")
    return d


def test_single_word_correction() -> None:
    d = make_dict()
    out = d.correct("welcome to bopal")
    assert "Bhopal" in out, out


def test_phonetic_phrase_correction() -> None:
    d = make_dict()
    out = d.correct("we work at oh la flock")
    assert "Oltaflock" in out, out


def test_no_false_positives() -> None:
    d = make_dict()
    out = d.correct("hello world this is fine")
    assert out == "hello world this is fine"


def test_initial_prompt() -> None:
    d = make_dict()
    p = d.initial_prompt()
    assert p and "Oltaflock" in p and "Bhopal" in p


if __name__ == "__main__":
    test_single_word_correction()
    test_phonetic_phrase_correction()
    test_no_false_positives()
    test_initial_prompt()
    print("dictionary tests OK")


def test_a_longer_window_never_swallows_the_next_word():
    # "pro munch or" scores 86 against the hint "pro munch": the 3-word
    # window used to replace all three words and drop "or".
    d = Dictionary()
    d.add("Promunch", ["pro munch", "promanch"])
    assert d.correct("Pro Munch or Promanch, not Munch.") == "Promunch or Promunch, not Munch."


def test_everyday_words_are_never_a_name():
    d = Dictionary()
    d.add("Shopify", ["shop if i"])
    assert d.correct("So if I go there, shop if I.") == "So if I go there, Shopify."


def test_a_one_word_name_heard_as_two_words():
    d = Dictionary()
    d.add("Oltaflock", ["ola flock"])
    d.add("Supabase", ["superbase"])
    assert d.correct("Khush from Alta Flock. I") == "Khush from Oltaflock. I"
    # Never with an everyday word, or a word that is a name already.
    assert d.correct("set up Supabase, Supabase CLI, Supabase ENV") == \
        "set up Supabase, Supabase CLI, Supabase ENV"
    assert d.correct("a lot of flock, alter flock") == "a lot of flock, alter flock"
