"""The nightly check (nightcheck.py). Temp files only, and no network."""
from __future__ import annotations

import json
import os
import sys
import time
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest

import daemon
import nightcheck as nc
import replylearn as rl
from autolearn import AutoLearner
from dictionary import Dictionary

ODD = ["Post it on Hixfield today.", "Open Hixfield again.", "Is Hixfield down?"]
OTHER_WAYS = ["Use Hicksfield now.", "Try Hexfield."]


@pytest.fixture
def night(tmp_path):
    learner = AutoLearner(tmp_path / "sug.json", tmp_path / "dict.json")
    calls = []

    def run(past, answer, folders=("Higgsfield",)):
        for f in folders:
            (tmp_path / "work" / f).mkdir(parents=True, exist_ok=True)

        def ask(system, user):
            calls.append(user)
            return answer if isinstance(answer, str) else json.dumps(answer)
        return nc.run(learner, tmp_path / "state.json", past + OTHER_WAYS, [str(tmp_path / "work")], ask)

    def names():
        return {t.canonical for t in Dictionary.load_from(tmp_path / "dict.json").terms}
    return run, names, calls


def test_a_name_the_user_has_is_learned(night):
    run, names, calls = night
    assert run(ODD, {"hixfield": 1}) == {"learned": 1, "asked": 1}
    assert names() == {"Higgsfield"} and len(calls) == 1


@pytest.mark.parametrize("answer", [
    {"hixfield": 0}, {"hixfield": None}, {"hixfield": 2}, {"hixfield": -1},
    {"hixfield": "Higgsfield"}, {"other": 1}, "sorry, no idea", "{broken}",
])
def test_an_answer_that_is_not_on_the_list_does_nothing(night, answer):
    run, names, _ = night
    assert run(ODD, answer, folders=("Higgsfield", "Salesforce"))["learned"] == 0
    assert names() == set()


def test_a_word_always_spelled_the_same_is_a_word_of_its_own(night):
    run, _, calls = night
    run(["Call Jarvik ji.", "Is Jarvik here?", "Ask Jarvik."], {"jarvik": 1},
        folders=("Jervik",))
    run([f"Call Jarvik ji {i}." for i in range(9)] + ["Ask Jorvik.", "Ask Jurvik."],
        {"jarvik": 1}, folders=("Jervik",))
    assert calls == []


def test_a_choice_that_changes_real_words_is_refused(night, monkeypatch):
    run, names, _ = night
    monkeypatch.setattr(rl, "is_safe", lambda *a: False)
    assert run(ODD, {"hixfield": 1})["learned"] == 0 and names() == set()


def test_nothing_odd_asks_nothing(night):
    run, _, calls = night
    run(ODD[:2] + ["Send the report to everyone now."] * 5, {})
    assert calls == []


def test_the_same_words_are_not_asked_about_every_night(night):
    run, _, calls = night
    run(ODD, {})
    run(ODD, {})
    assert len(calls) == 1
    run(ODD + ["Try Hixfield now.", "Use Hixfield.", "Hixfield it is.",
               "Is Hexfeld up?", "Open Hicksfeld."], {})
    assert len(calls) == 2


def test_a_removed_name_stays_removed(night, tmp_path):
    run, names, _ = night
    run(ODD, {"hixfield": 1})
    Dictionary().save_to(tmp_path / "dict.json")
    run(ODD * 1 + [f"{t} Now {i}." for i, t in enumerate(ODD * 2)], {"hixfield": 1})
    assert names() == set()


def test_only_a_few_words_around_it_are_sent(night):
    run, _, calls = night
    run([f"elephant one two three four five six seven {t} a b c d e f g elephant {i}"
         for i, t in enumerate(ODD)], {})
    assert "Hixfield" in calls[0] and "elephant" not in calls[0]


def test_the_daemon_asks_once_a_day(monkeypatch, tmp_path):
    asked = []

    def boom(system, user, *, max_tokens):
        asked.append(user)
        raise RuntimeError("offline")
    monkeypatch.setattr(daemon, "make_cleanup_provider",
                        lambda cfg: SimpleNamespace(name="groq", complete=boom))
    monkeypatch.setattr(daemon, "log_exception", lambda *a, **k: None)
    monkeypatch.setattr(daemon, "NIGHT_CHECK_HOUR", 0)
    d = daemon.Daemon.__new__(daemon.Daemon)
    d.cfg = {"dictionary": {}}
    d.recorder = SimpleNamespace(is_recording=False)
    d.history = SimpleNamespace(recent=lambda n: [SimpleNamespace(final=t) for t in ODD + OTHER_WAYS])
    d._autolearner = AutoLearner(tmp_path / "s.json", tmp_path / "d.json")
    p = tmp_path / "state.json"
    d._night_check_once(p)
    assert asked == []                              # off by default
    (tmp_path / "work" / "Higgsfield").mkdir(parents=True)
    d.cfg["dictionary"].update(nightly_check=True, names_from=[str(tmp_path / "work")])
    d._night_check_once(p)
    d._night_check_once(p)
    assert len(asked) == 1                          # a failure waits a day too
    assert rl.load_state(p)["night"] == time.strftime("%Y-%m-%d")
