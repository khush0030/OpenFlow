"""Smart's fast path (tidy.py): local cleanup, which takes need the model,
and what happens when Groq is out of quota. No network."""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import httpx
import pytest

import llm
import tidy
from state import ToneMode
from test_daemon_formatting import ASHTON, ASHTON_LIST, daemon  # noqa: F401


@pytest.mark.parametrize("heard, want", [
    ("I think it it looks good.", "I think it looks good."),
    ("Update the the cities.", "Update the cities."),
    ("I, I need the deck.", "I need the deck."),
    ("Um, can you find it?", "Can you find it?"),
    ("There is one issue though. Mm. What next?", "There is one issue though. What next?"),
])
def test_local_drops_fillers_and_stutters(heard, want):
    assert tidy.local(heard) == want


@pytest.mark.parametrize("text", [
    "I know that that works.", "He had had enough.", "If you like it, it works.",
    "Log in in the app.", "I told you you should go.", "Wait... what?",
])
def test_local_leaves_real_doubles(text):
    assert tidy.local(text) == text


@pytest.mark.parametrize("text", [
    "Can you send me the deck by Friday?",
    "Give me the link for the file.",
    "Now the Playwright connection is working. Can you test out some things?",
    "So, um, it will only cost $1, right?",
])
def test_clean_takes_need_no_model(text):
    assert tidy.why_model(text) is None


@pytest.mark.parametrize("text, why", [
    ("Meet on Tuesday, no wait, Wednesday.", "correction"),
    ("I need you to, I need you to call him.", "repeat"),
    ("I, we got the two screenshots.", "restart"),
    ("So what are, what is the issue here?", "restart"),
    ("Remind me for the next, um, for next Monday.", "hesitant"),
    ("Make it like very urgent.", "filler"),
])
def test_messy_takes_need_the_model(text, why):
    assert tidy.why_model(text) == why


def test_lost_too_much():
    src = "Send the invoice to Rahul, copy Priya, and attach the signed contract from March."
    assert not tidy.lost_too_much(src, src)
    assert tidy.lost_too_much(src, "Send the invoice.")
    assert not tidy.lost_too_much("Send it to Rahul, sorry, I mean Rohit.", "Send it to Rohit.")


def test_word_forms_are_not_new_words_but_other_words_are():
    assert tidy.unspoken("make it seem very urgency", ["urgent", "deadline"]) == ["deadline"]


def test_only_the_swapped_word_is_put_back():
    src = "We have emailed them to enter this club, um, you know, on Friday."
    out = "We have emailed them to join this club on Friday."
    assert tidy.undo_unspoken(src, out, ["join"]) == (
        "We have emailed them to enter this club on Friday.")


def test_undo_keeps_line_breaks():
    assert tidy.undo_unspoken("One a. Two b.", "One a.\n\nTwo great b.", ["great"]) == (
        "One a.\n\nTwo b.")


def test_plain_hyphens():
    assert tidy.plain_hyphens("30-day plan", "30\u2011day plan") == "30-day plan"


# -- In the daemon ---------------------------------------------------------------

def test_clean_smart_take_pastes_without_a_model(daemon):  # noqa: F811
    text = "Can you send me the the deck by Friday?"
    assert daemon._post_process(text, tone=ToneMode.SMART) == "Can you send me the deck by Friday?"
    assert daemon.ai.cleanups == []


def test_clean_smart_list_is_laid_out_locally(daemon):  # noqa: F811
    assert daemon._post_process(ASHTON, tone=ToneMode.SMART) == ASHTON_LIST
    assert daemon.ai.cleanups == []


def test_messy_rerun_and_switched_off_ask_the_model(daemon):  # noqa: F811
    clean = "Can you send me the deck by Friday?"
    daemon.ai.cleanup = lambda text, mode, **kw: calls.append(text) or text
    calls = []
    daemon._post_process("I need you to, I need you to call him.", tone=ToneMode.SMART)
    daemon._post_process(clean, tone=ToneMode.SMART, skip_trivial=False)
    daemon.cfg["cleanup"] = {"smart_only_messy": False}
    daemon._post_process(clean, tone=ToneMode.SMART)
    assert len(calls) == 3


@pytest.mark.parametrize("reply", [RuntimeError("429"), "Call him."])
def test_failed_or_summarised_reply_pastes_the_local_cleanup(daemon, reply):  # noqa: F811
    def cleanup(text, mode, **kw):
        if isinstance(reply, Exception):
            raise reply
        return reply
    daemon.ai.cleanup = cleanup
    out = daemon._post_process(
        "Um, call him like about the invoice, the signed contract, the budget and the launch.",
        tone=ToneMode.SMART)
    assert out == "Call him like about the invoice, the signed contract, the budget and the launch."


# -- Quota -------------------------------------------------------------------------

@pytest.fixture
def groq(monkeypatch):
    monkeypatch.setattr(llm, "_cooling", {})
    seen, out_of_quota = [], {"fast"}

    def handler(request):
        import json
        model = json.loads(request.content)["model"]
        seen.append(model)
        if model in out_of_quota:
            return httpx.Response(429, headers={"retry-after": "864"}, text="requests per day")
        return httpx.Response(200, json={"choices": [{"message": {"content": model}}]})
    client = httpx.Client(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(llm, "_http", lambda: client)
    cfg = {"cleanup": {"groq_verbatim_model": "main", "groq_spare_model": "spare"}}
    primary = llm.OpenAICompatChat("groq", "https://x.test/v1", "fast", "k")
    return llm.make_smart_provider(cfg, primary), seen, out_of_quota


def test_model_out_of_quota_is_asked_once_then_skipped(groq):
    provider, seen, _ = groq
    assert provider.complete("s", "u", max_tokens=5) == "main"
    assert provider.complete("s", "u", max_tokens=5) == "main"
    assert seen == ["fast", "main", "main"]


def test_all_models_out_of_quota_fails_at_once_without_a_request(groq):
    provider, seen, out = groq
    out.update({"main", "spare"})
    for _ in range(2):
        with pytest.raises(llm.LLMError):
            provider.complete("s", "u", max_tokens=5)
    assert seen == ["fast", "main", "spare"]


def test_a_model_is_asked_again_after_its_cooldown(groq):
    provider, seen, out = groq
    provider.complete("s", "u", max_tokens=5)
    out.clear()
    llm._cooling[("groq", "fast")] = 0.0
    assert provider.complete("s", "u", max_tokens=5) == "fast"
