"""Names heard a new way each time (soundalike.py) and the limits on fuzzy
dictionary matches. Built from real misses, 2026-12-22."""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest

import soundalike
from dictionary import Dictionary


@pytest.fixture
def names():
    d = Dictionary()
    for n in ("Oltaflock", "Vercel", "Claude", "Claude Code", "Remotion", "Cloudflare",
              "OpenAI", "Kling", "Lumnix"):
        d.add(n)
    d.add("Vercel", ["versel", "versal"])
    d.add("Oltaflock", ["all tough lock"])
    d.add("WhatsApp", ["whats app"])
    d.add("Seedance", ["c dance"])
    d.add("Barth", context="sounds like: Bath, Bark")
    return d


@pytest.mark.parametrize("heard, want", [
    ("Post it on Altaf Lok AI today.", "Post it on Oltaflock AI today."),
    ("The Altarfloc page.", "The Oltaflock page."),
    ("I work at all tough lock AI.", "I work at Oltaflock AI."),
    ("Mail hello@altaflok.ai now.", "Mail hello@oltaflock.ai now."),
    ("Open finance.altoflog.com please.", "Open finance.oltaflock.com please."),
    ("Check Luminex.", "Check Lumnix."),
    ("Check Versel please.", "Check Vercel please."),
    ("Deploy it on versus.", "Deploy it on Vercel."),
    ("Start working on it on Cloud Code.", "Start working on it on Claude Code."),
    ("Based on the cloud limits.", "Based on the Claude limits."),
    ("Use Cling 3.0 here.", "Use Kling 3.0 here."),
    ("Use C-Dance 2.0 here.", "Use Seedance 2.0 here."),
    ("Send it to Bark.", "Send it to Barth."),
])
def test_names_are_respelled(names, heard, want):
    assert names.correct(heard) == want


@pytest.mark.parametrize("text", [
    "Sarvam versus ElevenLabs, static images versus videos.",
    "Open the Google Cloud console. Host it on the cloud.",
    "The first part of the path to the park.",
    "What if I get the DGX Bark?",
    "Add some motion, then open it.",
    "The clouds are blue and prices could fall.",
    "They cling to it.",
    "A lot of flock, alter flock.",
    "I WhatsApped them from the WhatsApp app.",
])
def test_ordinary_words_stay(names, text):
    assert names.correct(text) == text


def test_a_lowercase_name_keeps_a_sentence_capital():
    d = Dictionary()
    d.add("edamame", ["edma"])
    assert d.correct("Edma is here, more edma.") == "Edamame is here, more edamame."


def test_a_missing_word_list_only_turns_the_check_off(monkeypatch):
    soundalike.is_english.cache_clear()
    monkeypatch.setattr(soundalike, "WORD_LIST", "/nonexistent")
    assert soundalike.is_english("motion") is False
    soundalike.is_english.cache_clear()
