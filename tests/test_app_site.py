"""Sites in a browser (app_context.py): Gmail, WhatsApp Web, ChatGPT... are
told apart by the window title, and the prompts, [apps.tones] and command
mode see the site, not "Google Chrome". No network, no AX."""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest

import app_context as ac
import command_mode as cm
from paste import PasteTarget
from prompts import app_kind, context_note


@pytest.mark.parametrize("title, site", [
    ("Inbox (12) - someone@gmail.com - Gmail - Google Chrome - Khush (Oltaflock )", "Gmail"),
    ("Re: invoice - someone@gmail.com - Gmail", "Gmail"),
    ("(3) WhatsApp - Google Chrome", "WhatsApp"),
    ("WhatsApp", "WhatsApp"),
    ("general (Channel) - Oltaflock - Slack - Google Chrome", "Slack"),
    ("ChatGPT - Google Chrome", "ChatGPT"),
    ("Python help - ChatGPT", "ChatGPT"),
    ("Planning the launch - Claude - Google Chrome", "Claude"),
    ("Google Gemini", "Gemini"),
    ("Q4 plan - Google Docs - Google Chrome", "Google Docs"),
    ("Mail - Khush - Outlook", "Outlook"),
    ("(2) Messaging | LinkedIn", "LinkedIn"),
    ("Roadmap - Notion", "Notion"),
    ("Roadmap · Notion", "Notion"),
])
def test_sites_from_window_titles(title, site):
    assert ac.site_for(title) == site


@pytest.mark.parametrize("title", [
    "Boland Desk · XL Boland Travel - Google Chrome - Khush (Oltaflock )",
    "Anthropic releases Claude 5 — The Verge - Google Chrome",
    "How to use Slack better: 10 tips - Medium",
    "",
    None,
])
def test_pages_that_only_mention_a_site_are_not_it(title):
    assert ac.site_for(title) == ""


def test_only_browsers_get_a_site():
    assert ac.resolve("Google Chrome", "com.google.Chrome", "x - Gmail").site == "Gmail"
    assert ac.resolve("Safari", None, "ChatGPT").describe() == "ChatGPT in Safari"
    # A native app's window title is never read as a site.
    assert ac.resolve("Code", "com.microsoft.VSCode", "notes - Gmail").site == ""
    assert ac.resolve(None) is None


def test_window_title_never_raises_on_a_bad_pid():
    assert ac.window_title(0) == ""
    assert ac.window_title(-1) == ""


@pytest.mark.parametrize("name, kind", [
    ("Gmail", "email"), ("WhatsApp", "chat"), ("Slack", "chat"), ("LinkedIn", "chat"),
    ("ChatGPT", "ai"), ("Claude", "ai"), ("Perplexity", "ai"),
    ("Notion", "doc"), ("Google Docs", "doc"),
])
def test_site_names_have_kinds(name, kind):
    assert app_kind(name) == kind


def test_ai_prompt_note_applies_in_every_tone():
    # Preserve-scope: even the grammar pass must not shorten a prompt.
    for mode in ("verbatim_grammar", "smart", "casual"):
        note = context_note("ChatGPT", mode)
        assert note and "ChatGPT" in note and "summarize" in note


def test_doc_note_only_in_style_tones():
    assert context_note("Notion", "professional")
    assert context_note("Notion", "verbatim_grammar") is None


def test_command_mode_sees_the_site():
    t = PasteTarget(pid=0, name="Google Chrome", bundle_id="com.google.Chrome", site="Gmail")
    system, _ = cm.build_prompt("reply saying yes", cm.CommandContext(
        app=str(t.site or t.name)))
    assert "email (Gmail)" in system


# -- the daemon ---------------------------------------------------------------

import daemon as dm
from state import DaemonState, ToneMode


def _daemon(apps=None, default="verbatim"):
    d = object.__new__(dm.Daemon)
    d.cfg = {"general": {"default_tone": default}, "apps": apps or {}}
    d.state = DaemonState()
    d.state.tone = ToneMode(default)
    return d


def test_context_app_is_the_site_in_a_browser():
    d = _daemon()
    t = PasteTarget(pid=1, name="Google Chrome", bundle_id="com.google.Chrome", site="Gmail")
    assert d._context_app(t) == "Gmail"
    assert d._context_app(PasteTarget(pid=1, name="Code")) == "Code"


def test_apps_tones_by_site_before_the_browser():
    d = _daemon({"tones": {"Gmail": "professional", "Google Chrome": "casual"}})
    gmail = PasteTarget(pid=1, name="Google Chrome", bundle_id="com.google.Chrome", site="Gmail")
    other = PasteTarget(pid=1, name="Google Chrome", bundle_id="com.google.Chrome")
    assert d._tone_for(gmail) == ToneMode.PROFESSIONAL
    assert d._tone_for(other) == ToneMode.CASUAL
