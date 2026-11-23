"""Health page and health_report: offscreen, a fixture events.jsonl, fixed clock."""
from __future__ import annotations

import json
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PyQt6.QtGui import QGuiApplication
from PyQt6.QtWidgets import QApplication, QLabel

import health_report as HR
from ui.hub import app as hub
from ui.hub.context import HubContext
from ui.hub.page import FOOTER_PAGES
from ui.hub.pages.health import HealthPage

_app = QApplication.instance() or QApplication([])

NOW = 1_800_000_000.0
H = 3600.0


def take(ago_h, outcome="pasted", app="Slack", total=0.8, **kw):
    ev = {"ts": NOW - ago_h * H, "type": "take", "app": app, "tone": "verbatim", "lang": "en",
          "duration_s": 3.0, "words": 7, "stt_provider": "elevenlabs", "stt_path": "stream",
          "timings": {"total": total}, "cleanup_provider": "groq", "outcome": outcome,
          "paste_status": "pasted" if outcome == "pasted" else None, "error": None,
          "rerun": False}
    ev.update(kw)
    return ev


def fixture_events():
    evs = [take(1, total=0.5), take(2, total=0.7), take(3, total=0.9),
           take(5, app="Notes", total=1.1),
           take(30, app="Notes", total=2.0),                     # 7 d, not 24 h
           take(4, "card", app="ChatGPT", paste_status="clipboard"),
           take(6, "failed", app="Notes", error="TimeoutError: read timed out",
                stt_path=None),
           take(7, "failed", error="TimeoutError: other", stt_path=None),
           take(8, "cancelled", stt_path=None),
           take(9, "discarded:no_speech", stt_path=None),
           take(2, "pasted", stt_path="upload", stt_provider="sarvam", total=1.5),
           take(24 * 9, "failed", error="too old"),               # outside the week
           {"ts": NOW - 2 * H, "type": "stt_fallback", "failed": "stream", "won": "upload",
            "provider": "sarvam"},
           {"ts": NOW - 3 * H, "type": "hang", "probe": "main loop (hotkeys / NSApp)",
            "seconds": 8.2, "phase": "stuck"},
           {"ts": NOW - 3 * H + 30, "type": "hang", "probe": "main loop (hotkeys / NSApp)",
            "seconds": 31.0, "phase": "recovered"},
           {"ts": NOW - 10 * H, "type": "daemon_start", "previous_exit": "clean",
            "clean": True, "how": "quit"},
           {"ts": NOW - 3 * H + 40, "type": "daemon_start",
            "previous_exit": "restarted_by:widget:not answering for 20s", "clean": False,
            "restart": {"who": "widget", "why": "not answering for 20s", "pid": 99,
                        "action": "killed"}},
           {"ts": NOW - 1 * H, "type": "mic_busy", "error": "MicBusy: in use"}]
    return evs


@pytest.fixture
def events_file(tmp_path):
    p = tmp_path / "events.jsonl"
    p.write_text("".join(json.dumps(e) + "\n" for e in fixture_events()) + "garbage\n")
    return p


def make(path):
    page = HealthPage(HubContext(history_path=path.parent / "h.sqlite"),
                      now=lambda: NOW, events_path=path)
    page.resize(1044, 808)
    page.shown()
    return page


def texts(w) -> str:
    return "\n".join(l.text() for l in w.findChildren(QLabel) if l.isVisibleTo(w))


def test_summary_counts(events_file):
    h = HR.summarize(HR.load(events_file, now=NOW), now=NOW)
    assert (h.day.takes, h.week.takes) == (10, 11)
    assert (h.week.pasted, h.week.card, h.week.failed) == (6, 1, 2)
    assert h.week.cancelled == 1 and h.week.discarded == 1
    assert round(h.week.pasted_pct) == 67
    assert h.failures == [("TimeoutError", 2)]
    assert h.cards == [("clipboard", 1)]
    assert h.discards == [("no_speech", 1)]
    assert h.apps[0] == ("Slack", 4, 5)
    assert ("Notes", 2, 3) in h.apps and ("ChatGPT", 0, 1) in h.apps
    assert h.timed == 6 and h.p50 == 0.9 and h.p90 == 2.0
    assert dict(h.stt) == {"ElevenLabs stream": 6, "Sarvam upload": 1}
    assert h.fallbacks == 1
    assert h.hangs == [("main loop (hotkeys / NSApp)", 1, 31.0)]
    assert h.starts == 2 and len(h.restarts) == 1
    assert "killed and restarted by widget (pid 99)" in h.restarts[0].detail
    assert h.mic_busy == 1


def test_page_builds_from_the_events_file(events_file):
    page = make(events_file)
    assert page.full.isVisibleTo(page) and not page.empty_card.isVisibleTo(page)
    shown = texts(page)
    assert "10 / 11" in shown
    assert "67%" in shown
    assert "0.90 s" in shown and "2.00 s" in shown
    assert "TimeoutError" in shown and "On a card: clipboard" in shown
    assert "Slack" in shown and "4/5" in shown
    assert "1 FALLBACK" in shown
    assert "main loop (hotkeys / NSApp) stuck (worst 31 s)" in shown
    assert "not answering for 20s" in shown
    assert "1 mic busy" in shown
    page.deleteLater()


def test_empty_state(tmp_path):
    page = make(tmp_path / "events.jsonl")
    assert page.empty_card.isVisibleTo(page) and not page.full.isVisibleTo(page)
    page.deleteLater()


def test_copy_diagnostics_puts_a_plain_summary_on_the_clipboard(events_file):
    page = make(events_file)
    page.copy_diagnostics()
    text = QGuiApplication.clipboard().text()
    assert text.startswith("OpenFlow diagnostics")
    assert "Last 7 days: 11 takes · pasted 6/9 (67%)" in text
    assert "2 × TimeoutError" in text
    assert "Slack: 4/5" in text
    assert "killed and restarted by widget" in text
    assert "1 × main loop (hotkeys / NSApp) (worst 31.0 s)" in text
    assert page.copy_button.text() == "Copied"
    page.deleteLater()


def test_diagnostics_never_carry_text_even_if_an_event_did(tmp_path):
    # events.emit drops text fields; a hand-edited file still can't leak them.
    p = tmp_path / "events.jsonl"
    p.write_text(json.dumps(take(1, "failed", error="X", text="my secret words")) + "\n")
    out = HR.diagnostics_text(HR.summarize(HR.load(p, now=NOW), now=NOW))
    assert "secret" not in out


def test_reload_only_when_the_file_changed(events_file):
    page = make(events_file)
    first = page.health
    page.shown()
    assert page.health is first                       # unchanged: not recomputed
    with events_file.open("a") as f:
        f.write(json.dumps(take(0.5)) + "\n")
    page.shown()
    assert page.health is not first and page.health.day.takes == 11
    page.deleteLater()


def test_health_is_in_the_sidebar(tmp_path):
    assert any(key == "health" for key, *_ in FOOTER_PAGES)
    w = hub.HubWindow(HubContext(history_path=tmp_path / "h", dictionary_path=tmp_path / "d"),
                      geometry_path=tmp_path / "hub.json")
    assert "health" in w.nav_rows
    w.navigate("health")
    assert w.current_key == "health"
    w.deleteLater()
