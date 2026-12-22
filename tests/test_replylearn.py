"""Learning names from Claude Code's replies (replylearn.py). Temp files
only: never the real ~/.claude or ~/.openflow."""
from __future__ import annotations

import json
import os
import sys
import time
from datetime import datetime, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest

import replylearn as rl
from autolearn import AutoLearner
from dictionary import Dictionary

NOW = time.time()
SAID = "Can you post this on Hixfield for me today?"
REPLY = "Done, it is on Higgsfield now."
SAID2 = "Now make another one on Hixfield please."
BOTH = ((NOW, SAID), (NOW + 2000, SAID2))


@pytest.fixture
def env(tmp_path):
    learner = AutoLearner(tmp_path / "sug.json", tmp_path / "dict.json")
    root = tmp_path / "projects"

    def talk(convo, *turns, ts=NOW):
        p = root / "proj" / f"{convo}.jsonl"
        p.parent.mkdir(parents=True, exist_ok=True)
        stamp = datetime.fromtimestamp(ts + 5, timezone.utc).isoformat()
        with open(p, "a") as f:
            for who, text in turns:
                f.write(json.dumps({"type": who, "timestamp": stamp,
                                    "message": {"content": [{"type": "text", "text": text}]}},
                                   separators=(",", ":")) + "\n")
        return p

    def scan(said=((NOW, SAID),), **kw):
        return rl.ReplyLearner(learner, tmp_path / "state.json", transcripts=root).scan(
            list(said), **kw)

    def names():
        return {t.canonical for t in Dictionary.load_from(tmp_path / "dict.json").terms}
    return talk, scan, names, learner


@pytest.mark.parametrize("said, reply, want", [
    (SAID, REPLY, [("hixfield", "Higgsfield")]),
    ("Install olama on my machine.", "Ollama's installer is ready.", [("olama", "Ollama")]),
    ("Search Google for me now.", "Google's results are in.", []),       # an ending
    ("Prioritize the list.", "Prioritizing the list.", []),
    ("Open Higgsfield again.", REPLY, []),                               # heard right
    ("Post it on Hixfield.", "See `Higgsfield` in src/Higgsfield.py", []),  # code
    ("Send the report.", REPLY, []),
    ("Ask Jarvik about it.", "Jarvik and Jervik both have access.", []),
])
def test_find_fixes(said, reply, want):
    assert rl.find_fixes(said, reply) == want


def test_one_conversation_waits_without_asking(env):
    talk, scan, names, learner = env
    talk("a", ("user", SAID), ("assistant", REPLY))
    assert scan() == {"learned": 0}
    assert scan() == {"learned": 0}
    assert names() == set() and learner.suggestions() == []


def test_two_conversations_learn_it(env):
    talk, scan, names, learner = env
    talk("a", ("user", SAID), ("assistant", REPLY))
    scan()
    talk("b", ("user", SAID2), ("assistant", REPLY), ts=NOW + 2000)
    assert scan(BOTH)["learned"] == 1
    assert names() == {"Higgsfield"} and learner.suggestions() == []


def test_the_users_own_folder_name_needs_one(env, tmp_path):
    talk, scan, names, _ = env
    (tmp_path / "work" / "Higgsfield").mkdir(parents=True)
    talk("a", ("user", SAID), ("assistant", REPLY))
    scan(names_from=[str(tmp_path / "work"), "/nonexistent"])
    assert names() == {"Higgsfield"}


def test_a_name_the_user_removed_stays_removed(env, tmp_path):
    talk, scan, names, _ = env
    talk("a", ("user", SAID), ("assistant", REPLY))
    talk("b", ("user", SAID2), ("assistant", REPLY), ts=NOW + 2000)
    assert scan(BOTH)["learned"] == 1
    Dictionary().save_to(tmp_path / "dict.json")
    talk("c", ("user", SAID), ("assistant", REPLY))
    scan(BOTH)
    assert names() == set()


def test_a_copy_of_a_conversation_is_not_a_second_opinion(env):
    talk, scan, names, _ = env
    for c in ("a", "copy-of-a"):
        talk(c, ("user", SAID), ("assistant", REPLY))
    assert scan() == {"learned": 0} and names() == set()


def test_typed_messages_and_old_dictations_are_ignored(env, tmp_path):
    talk, scan, _, _ = env
    talk("a", ("user", "I typed Hixfield here myself."), ("assistant", REPLY))
    talk("b", ("user", SAID), ("assistant", REPLY), ts=NOW + 7200)
    assert scan() == {"learned": 0}
    assert rl.load_state(tmp_path / "state.json")["seen"] == {}


def test_a_reply_that_arrives_after_the_scan_is_read_next_time(env, tmp_path):
    def evidence():
        return rl.load_state(tmp_path / "state.json")["seen"]

    talk, scan, _, _ = env
    talk("a", ("user", SAID))
    scan()
    assert evidence() == {}
    talk("a", ("assistant", REPLY))
    scan()
    assert "hixfield" in evidence()["Higgsfield"]


def test_a_removed_way_of_hearing_it_stays_removed(env, tmp_path):
    talk, scan, names, _ = env
    path = tmp_path / "dict.json"
    talk("a", ("user", SAID), ("assistant", REPLY))
    talk("b", ("user", SAID2), ("assistant", REPLY), ts=NOW + 2000)
    scan(BOTH)
    d = Dictionary.load_from(path)
    d.terms[0].phonetic_hints = []
    d.save_to(path)
    scan(BOTH)
    assert Dictionary.load_from(path).terms[0].phonetic_hints == []


def test_nothing_is_left_waiting_for_a_yes(env):
    talk, scan, names, learner = env
    learner.observe("hixfield", "Higgsfield")       # fixed by hand, once
    learner.observe("cash free", "Cashfree")        # English: not safe alone
    assert len(learner.suggestions()) == 2
    assert scan() == {"learned": 1}
    assert names() == {"Higgsfield"} and learner.suggestions() == []
    assert learner.observe("cash free", "Cashfree") == "learned"   # fixed twice


def test_safety():
    d = Dictionary()
    assert rl.is_safe(d, "hixfield", "Higgsfield", ["Use Hicksfield.", "Nothing here."])
    assert not rl.is_safe(d, "cash free", "Cashfree", [])
    # Said this often, "Hicksfield" may be somebody's name.
    assert not rl.is_safe(d, "hixfield", "Higgsfield", ["Use Hicksfield."] * rl.OWN_NAME_COUNT)


def test_off_by_default():
    import config
    assert config.DEFAULTS["dictionary"]["learn_from_claude_code"] is False
