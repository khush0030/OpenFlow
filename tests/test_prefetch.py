"""Verbatim's grammar pass during the take (prefetch.py)."""
from __future__ import annotations

import threading

import pytest

from prefetch import GrammarPrefetch
from state import ToneMode
from stream_stt import join_finals

S1 = "So I was thinking we could ship the new widget this week."
S2 = "The tests are all green now and the build is signed."
TAIL = "Sounds good?"


class Cleaner:
    """Uppercases a piece (a visible 'cleaned' mark); records what it got."""

    def __init__(self, gate: threading.Event | None = None, fail=False):
        self.got: list[str] = []
        self.gate = gate
        self.fail = fail

    def __call__(self, text: str) -> str:
        self.got.append(text)
        if self.gate is not None:
            self.gate.wait(2)
        if self.fail:
            raise RuntimeError("no provider")
        return text.upper()


def settle(p: GrammarPrefetch) -> None:
    """Wait for the piece out (if any) and any it chains into."""
    for _ in range(200):
        with p._lock:
            if not p._busy:
                return
        threading.Event().wait(0.01)
    raise AssertionError("prefetch never settled")


def feed(p: GrammarPrefetch, finals: list[str]) -> None:
    """Finals landing slower than the model answers."""
    for i in range(1, len(finals) + 1):
        p.on_finals(finals[:i])
        settle(p)


def make(clean, **kw):
    return GrammarPrefetch(clean, tone="verbatim", language="en", **kw)


def result(p, finals, tail=lambda t: t, **kw):
    kw = {"tone": "verbatim", "language": "en", **kw}
    return p.result(join_finals(finals), clean_tail=tail, **kw)


def test_finished_sentences_are_cleaned_during_the_take():
    clean = Cleaner()
    p = make(clean)
    finals = [S1, S2, TAIL]
    feed(p, finals)
    tails = []
    out = result(p, finals, tail=lambda t: tails.append(t) or t)
    assert out == f"{S1.upper()} {S2.upper()} {TAIL}"
    assert clean.got == [S1, S2] and tails == [TAIL]


def test_a_short_run_waits_for_more_words():
    clean = Cleaner()
    p = make(clean)
    p.on_finals(["Okay."])
    assert clean.got == []
    p.on_finals(["Okay.", S2])
    out = result(p, ["Okay.", S2])
    assert clean.got == [f"Okay. {S2}"] and out == f"OKAY. {S2.upper()}"


def test_a_run_that_stops_mid_sentence_waits():
    clean = Cleaner()
    p = make(clean)
    p.on_finals(["I think you just came to mind and I wonder if."])
    assert clean.got == []


def test_one_piece_out_at_a_time_the_next_takes_what_landed_meanwhile():
    gate = threading.Event()
    clean = Cleaner(gate)
    p = make(clean)
    p.on_finals([S1])
    p.on_finals([S1, S2])          # lands while S1 is out
    p.on_finals([S1, S2, S1])
    gate.set()
    settle(p)
    out = result(p, [S1, S2, S1])
    assert clean.got == [S1, f"{S2} {S1}"]
    assert out == f"{S1.upper()} {S2.upper()} {S1.upper()}"


@pytest.mark.parametrize("change", [
    {"tone": "smart"},
    {"language": "hi"},
])
def test_modes_changed_since_key_down_use_the_whole_take_pass(change):
    p = make(Cleaner())
    feed(p, [S1, S2])
    assert result(p, [S1, S2], **change) is None


def test_a_transcript_that_isnt_the_finals_uses_the_whole_take_pass():
    p = make(Cleaner())
    feed(p, [S1, S2])
    assert p.result("something from batch", tone="verbatim", language="en",
                    clean_tail=lambda t: t) is None


def test_nothing_sent_means_the_whole_take_pass():
    p = make(Cleaner())
    p.on_finals(["Okay."])
    assert result(p, ["Okay."]) is None


def test_a_failed_piece_means_the_whole_take_pass():
    p = make(Cleaner(fail=True))
    feed(p, [S1])
    assert result(p, [S1]) is None


def test_cancel_sends_nothing_more():
    clean = Cleaner()
    p = make(clean)
    p.cancel()
    feed(p, [S1, S2])
    assert clean.got == []


# -- In the daemon ------------------------------------------------------------

@pytest.fixture
def daemon(monkeypatch):
    import daemon as dm
    from state import DaemonState, LanguageMode
    monkeypatch.setattr(dm, "print", lambda *a, **k: None, raising=False)
    monkeypatch.setattr(dm, "get_active_app", lambda: "FrontNow")

    class Dict:
        terms = ()

        def correct(self, text, threshold=85):
            return text.replace("Alta Flock", "Oltaflock")

    d = object.__new__(dm.Daemon)
    d.cfg = {"general": {"default_tone": "verbatim"}, "audio": {"sample_rate": 16000},
             "dictionary": {"fuzzy_threshold": 85, "inject_into_cleanup": False},
             "apps": {}, "cleanup": {"skip_max_words": 0}}
    d.state = DaemonState(tone=ToneMode.VERBATIM, language=LanguageMode.EN)
    d.dictionary = Dict()
    d._style_examples = lambda: None
    d.calls = []

    class AI:
        def cleanup(self, text, mode=None, **kw):
            d.calls.append(text)
            return text
    d.ai = AI()
    return d


def test_daemon_pastes_the_pieces_and_only_cleans_the_tail(daemon):
    p = daemon._grammar_prefetch(ToneMode.VERBATIM, None)
    a = "Hi Sahaj, this is Khush from Alta Flock and we have a project coming."
    finals = [a, "Talk tomorrow?"]
    feed(p, finals)
    out = daemon._post_process(join_finals(finals), tone=ToneMode.VERBATIM, prefetch=p)
    assert out == "Hi Sahaj, this is Khush from Oltaflock and we have a project coming. " \
        "Talk tomorrow?"
    # The piece went to the model during the take, dictionary first; the
    # two-word tail skipped it.
    assert daemon.calls == ["Hi Sahaj, this is Khush from Oltaflock and we have a project coming."]


def test_daemon_falls_back_to_one_pass_when_the_prefetch_cant_be_used(daemon):
    p = daemon._grammar_prefetch(ToneMode.VERBATIM, None)
    feed(p, [S1, S2])
    other = "A different transcript that came from the batch fallback instead."
    out = daemon._post_process(other, tone=ToneMode.VERBATIM, prefetch=p)
    assert out == other and daemon.calls[-1] == other


def test_no_prefetch_outside_verbatim(daemon):
    assert daemon._grammar_prefetch(ToneMode.SMART, None) is None
    daemon.cfg["formatting"] = {"verbatim_grammar": False}
    assert daemon._grammar_prefetch(ToneMode.VERBATIM, None) is None
