"""Per-app tone: context hints in the cleanup prompt, [apps.tones] overrides,
and the daemon choosing the tone for the app it pastes into. No network."""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest

import config as cfg_mod
from ai import AIProcessor
from config_apply import plan_changes
from paste import PasteTarget
from prompts import app_kind, context_note
from state import DaemonState, LanguageMode, ToneMode


def system_prompt(monkeypatch, **kw) -> str:
    """The system prompt cleanup() would send, without sending it."""
    ai = AIProcessor()
    sent = {}
    monkeypatch.setattr(ai, "_call", lambda system, user, *_: sent.update(system=system) or user)
    ai.cleanup("hello there", **kw)
    return sent["system"]


# -- prompts -------------------------------------------------------------------

@pytest.mark.parametrize("app,kind", [
    ("Slack", "chat"), ("WhatsApp", "chat"), ("Mail", "email"), ("Mail.app", "email"),
    ("Microsoft Outlook", "email"), ("Cursor", "code"), ("Visual Studio Code", "code"),
    ("Code", "code"), ("iTerm2", "code"), ("Terminal", "code"),
    ("Notes", "doc"), ("Finder", None), ("", None), (None, None),
])
def test_app_kind(app, kind):
    assert app_kind(app) == kind


def test_chat_and_email_notes_only_for_open_register_tones():
    assert "chat app (Slack)" in context_note("Slack", "casual")
    assert "email (Mail)" in context_note("Mail", "professional")
    # email / slack / bullets already name a format: the user's tone wins.
    for mode in ("email", "slack", "bullets"):
        assert context_note("Slack", mode) is None
        assert context_note("Mail", mode) is None


def test_code_note_applies_to_every_cleanup_tone():
    for mode in ("casual", "professional", "email", "slack", "bullets"):
        assert "code tokens exactly" in context_note("Cursor", mode)


def test_cleanup_prompt_carries_the_app_note(monkeypatch):
    system = system_prompt(monkeypatch, mode="casual", context_app="Slack")
    assert "chat app (Slack)" in system


def test_cleanup_prompt_without_app_has_no_note(monkeypatch):
    system = system_prompt(monkeypatch, mode="casual", context_app=None)
    assert "chat app" not in system and "code editor" not in system


def test_raw_cleanup_never_calls_the_model(monkeypatch):
    ai = AIProcessor()
    monkeypatch.setattr(ai, "_call", lambda s, u, *_: pytest.fail("raw must not call the model"))
    assert ai.cleanup("as is", mode="raw", context_app="Slack") == "as is"


# -- config --------------------------------------------------------------------

def test_defaults_have_hints_on_and_no_overrides():
    assert cfg_mod.DEFAULTS["apps"] == {"context_hints": True, "tones": {}}


@pytest.mark.parametrize("name,bundle,expected", [
    ("Slack", "com.tinyspeck.slackmacgap", "casual"),
    ("slack", "", "casual"),
    ("Mail", "com.apple.mail", "professional"),       # by bundle id
    ("Notes", "com.apple.Notes", None),
    (None, None, None),
])
def test_app_tone_matching(name, bundle, expected):
    apps = {"tones": {"Slack": "casual", "com.apple.mail": "professional"}}
    assert cfg_mod.app_tone(apps, name, bundle) == expected


def test_app_tone_without_table():
    assert cfg_mod.app_tone({}, "Slack") is None
    assert cfg_mod.app_tone(None, "Slack") is None


def test_apps_table_round_trips_through_toml(tmp_path, monkeypatch):
    monkeypatch.setattr(cfg_mod, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(cfg_mod, "CONFIG_PATH", tmp_path / "config.toml")
    cfg_mod.save({"apps": {"tones": {"Visual Studio Code": "raw", "Slack": "casual"}}})
    apps = cfg_mod.read()["apps"]
    assert apps["context_hints"] is True
    assert cfg_mod.app_tone(apps, "Visual Studio Code") == "raw"


def test_apps_change_is_applied_live():
    old = {"apps": {"context_hints": True, "tones": {}}}
    new = {"apps": {"context_hints": True, "tones": {"Slack": "casual"}}}
    assert plan_changes(old, new).apps == new["apps"]
    assert plan_changes(old, old).apps is None


# -- daemon --------------------------------------------------------------------

class FakeAI:
    def __init__(self):
        self.calls = []

    def cleanup(self, text, mode="verbatim", context_app=None, **kw):
        self.calls.append((mode, context_app))
        return f"<{mode}>{text}"


class FakeDictionary:
    def correct(self, text, threshold=85):
        return text

    def initial_prompt(self, language="en"):
        return None


@pytest.fixture
def daemon(monkeypatch):
    import daemon as dm
    monkeypatch.setattr(dm, "print", lambda *a, **k: None, raising=False)
    monkeypatch.setattr(dm, "get_active_app", lambda: "FrontNow")
    d = object.__new__(dm.Daemon)
    d.cfg = {
        "general": {"default_tone": "verbatim"},
        "audio": {"sample_rate": 16000},
        "dictionary": {"fuzzy_threshold": 85, "inject_into_cleanup": False},
        "apps": {"context_hints": True, "tones": {"Slack": "casual", "Terminal": "raw"}},
        "cleanup": {"skip_max_words": 0},   # these tests are about the prompt, not the skip
    }
    d.state = DaemonState(tone=ToneMode.VERBATIM, language=LanguageMode.EN)
    d.ai = FakeAI()
    d.dictionary = FakeDictionary()
    d._style_examples = lambda: None
    return d


SLACK = PasteTarget(pid=1, name="Slack", bundle_id="com.tinyspeck.slackmacgap")
NOTES = PasteTarget(pid=2, name="Notes", bundle_id="com.apple.Notes")


def test_app_tone_replaces_the_default_tone(daemon):
    assert daemon._tone_for(SLACK) == ToneMode.CASUAL
    assert daemon._tone_for(NOTES) == ToneMode.VERBATIM
    assert daemon._tone_for(None) == ToneMode.VERBATIM


def test_session_tone_from_f6_wins_over_app_tone(daemon):
    daemon.state.tone = ToneMode.EMAIL       # cycled away from the default
    assert daemon._tone_for(SLACK) == ToneMode.EMAIL


def test_bad_app_tone_falls_back_with_a_warning(daemon):
    warned = []
    daemon._warn = warned.append
    daemon.cfg["apps"]["tones"]["Slack"] = "shouty"
    assert daemon._tone_for(SLACK) == ToneMode.VERBATIM
    assert warned


def test_post_process_sends_the_paste_target_as_context(daemon):
    out = daemon._post_process("hi", tone=ToneMode.CASUAL, target=SLACK)
    assert out == "<casual>hi"
    assert daemon.ai.calls == [("casual", "Slack")]


def test_post_process_without_target_uses_the_front_app(daemon):
    daemon._post_process("hi", tone=ToneMode.CASUAL)
    assert daemon.ai.calls == [("casual", "FrontNow")]


def test_context_hints_can_be_turned_off(daemon):
    daemon.cfg["apps"]["context_hints"] = False
    daemon._post_process("hi", tone=ToneMode.CASUAL, target=SLACK)
    assert daemon.ai.calls == [("casual", None)]


def test_raw_app_tone_also_makes_stt_verbatim(daemon):
    daemon.cfg["general"]["always_english_output"] = True
    tone = daemon._tone_for(PasteTarget(pid=3, name="Terminal"))
    assert tone == ToneMode.RAW
    assert daemon._stt_opts(tone).mode == "verbatim"


def test_stt_opts_carry_the_dictionary_as_keyterms(daemon):
    from dictionary import Dictionary, Term
    daemon.dictionary = Dictionary(terms=[Term("Promunch"), Term("Supabase"), Term("x" * 80)])
    assert daemon._stt_opts().keyterms == ("Promunch", "Supabase")   # too long: dropped


def test_stt_opts_without_dictionary_terms_send_none(daemon):
    assert daemon._stt_opts().keyterms == ()


def test_smart_reply_with_an_unspoken_word_is_not_pasted(daemon):
    daemon.ai.cleanup = lambda text, **kw: "Can you please send the invoice today?"
    out = daemon._post_process("um can you send the invoice today", tone=ToneMode.SMART)
    assert out == "Can you send the invoice today"          # local cleanup instead


def test_smart_reply_that_only_drops_and_fixes_is_pasted(daemon):
    daemon.ai.cleanup = lambda text, **kw: "Can you send the invoice today?"
    out = daemon._post_process("um can you can you send the invoice today",
                               tone=ToneMode.SMART)
    assert out == "Can you send the invoice today?"


def test_kept_take_moves_with_its_note(tmp_path):
    import json
    import takes
    src = tmp_path / "takes" / "123-a.wav"
    src.parent.mkdir()
    src.write_bytes(b"RIFF")
    kept = takes.keep_for_review(str(src), {"raw": "r", "final": "f"}, root=tmp_path / "kept")
    assert kept == tmp_path / "kept" / "123-a.wav" and kept.exists() and not src.exists()
    assert json.loads(kept.with_suffix(".json").read_text()) == {"raw": "r", "final": "f"}
    assert takes.keep_for_review(None, {}) is None


def test_translate_mode_never_sends_keyterms(daemon):
    # Saaras invents keyterms out of silence in translate mode.
    from dictionary import Dictionary, Term
    daemon.dictionary = Dictionary(terms=[Term("Promunch")])
    daemon.cfg["general"]["always_english_output"] = True
    opts = daemon._stt_opts(language=LanguageMode.AUTO)
    assert opts.mode == "translate" and opts.keyterms == ()


def _verbatim(daemon, reply):
    daemon.ai.cleanup = lambda text, mode=None, **kw: reply if mode == "verbatim_grammar" else text
    return daemon._post_process("let me know how does that work for the team", tone=ToneMode.VERBATIM)


def test_verbatim_fixes_grammar_and_punctuation(daemon):
    assert _verbatim(daemon, "Let me know how that works for the team.") == \
        "Let me know how that works for the team."


def test_verbatim_grammar_pass_never_adds_a_word(daemon):
    assert _verbatim(daemon, "Please let me know how that works for the whole team.") == \
        "let me know how does that work for the team"


def test_verbatim_grammar_pass_never_drops_much(daemon):
    assert _verbatim(daemon, "Let me know.") == "let me know how does that work for the team"


def test_verbatim_grammar_pass_can_be_turned_off(daemon):
    daemon.cfg["formatting"] = {"verbatim_grammar": False}
    assert _verbatim(daemon, "Let me know how that works for the team.") == \
        "let me know how does that work for the team"


def test_short_verbatim_take_skips_the_grammar_call(daemon):
    calls = []
    daemon.ai.cleanup = lambda text, mode=None, **kw: calls.append(mode) or text
    assert daemon._post_process("Can you host it on their own link?",
                                tone=ToneMode.VERBATIM) == "Can you host it on their own link?"
    assert calls == []


def test_short_verbatim_take_with_a_stumble_still_gets_the_grammar_call(daemon):
    daemon.ai.cleanup = lambda text, mode=None, **kw: "It is very slow."
    assert daemon._post_process("The it is very slow.", tone=ToneMode.VERBATIM) == \
        "It is very slow."


def test_clean_elevenlabs_take_skips_the_grammar_call(daemon):
    # ElevenLabs' clean mode already punctuates: no model call after key-up.
    calls = []
    daemon.ai.cleanup = lambda text, mode=None, **kw: calls.append(mode) or "Changed."
    text = "let me know how does that work for the team"
    assert daemon._post_process(text, tone=ToneMode.VERBATIM, clean_stt=True) == text
    assert calls == []


def test_clean_elevenlabs_take_still_gets_local_layout(daemon):
    out = daemon._post_process("Things I need: milk, eggs, bread and coffee.",
                               tone=ToneMode.VERBATIM, clean_stt=True)
    assert out == "Things I need:\n- Milk\n- Eggs\n- Bread\n- Coffee"


def test_clean_elevenlabs_take_cancels_its_prefetch(daemon):
    class Prefetch:
        cancelled = False

        def cancel(self):
            self.cancelled = True

        def result(self, *a, **k):
            raise AssertionError("prefetch used on a clean take")
    pf = Prefetch()
    daemon._post_process("let me know how does that work for the team",
                         tone=ToneMode.VERBATIM, clean_stt=True, prefetch=pf)
    assert pf.cancelled


def test_grammar_on_clean_stt_runs_the_pass_anyway(daemon):
    daemon.cfg["formatting"] = {"grammar_on_clean_stt": True}
    daemon.ai.cleanup = lambda text, mode=None, **kw: (
        "Let me know how that works for the team." if mode == "verbatim_grammar" else text)
    assert daemon._post_process("let me know how does that work for the team",
                                tone=ToneMode.VERBATIM, clean_stt=True) == \
        "Let me know how that works for the team."


def test_slow_grammar_call_is_abandoned_at_the_cap(daemon, monkeypatch):
    import threading
    import time
    import daemon as dm
    import llm
    monkeypatch.setattr(dm, "VERBATIM_CALL_CAP_S", 0.05)
    monkeypatch.setattr(dm, "VERBATIM_CALL_CAP_PER_K_S", 0.0)
    monkeypatch.setattr(dm, "log_exception", lambda *a, **k: None)
    release = threading.Event()

    def slow(text, mode=None, **kw):
        release.wait(2)
        return "Late."
    daemon.ai.cleanup = slow
    text = "let me know how does that work for the team"
    llm.trace_start()
    t0 = time.monotonic()
    try:
        assert daemon._post_process(text, tone=ToneMode.VERBATIM) == text
        assert time.monotonic() - t0 < 1.0
        assert llm.trace_result() == "none"
    finally:
        release.set()


def test_capped_call_carries_the_provider_back(monkeypatch):
    import daemon as dm
    import llm

    def call():
        llm.trace_note("groq")
        return "ok"
    llm.trace_start()
    assert dm._capped_call(call, "x", "t") == "ok"
    assert llm.trace_result() == "groq"
