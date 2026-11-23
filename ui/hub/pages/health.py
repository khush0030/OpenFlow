"""Health page: is dictation working, and if not, why (events.jsonl).

Counts from health_report.summarize over the last week of events.py's
log: takes and how they ended, failures by reason, per-app paste rate,
latency, the speech-to-text mix and fallbacks, hangs and restarts.
"Copy diagnostics" puts a plain-text summary on the clipboard (counts,
reasons and app names; never what was said) for a bug report.

Built like Insights: cards in S.Reflow rows, computed on a worker only
when events.jsonl changed (or the day rolled over)."""
from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Callable

from PyQt6.QtCore import Qt, QTimer
from PyQt6.QtGui import QGuiApplication
from PyQt6.QtWidgets import QHBoxLayout, QVBoxLayout, QWidget

import events
import health_report as HR
from ui.hub import style as S
from ui.hub import workers
from ui.hub.page import Page
from ui.hub.pages import _charts as C
from ui.hub.pages.insights import _bar_grid, _big, _card, _card_head, _fill_bars, _text

TILE_PAIR = 420
MAX_APPS = 8
MAX_RESTARTS = 8
COPIED_MS = 1600


def _stamp(path: Path) -> tuple | None:
    """Changes whenever events.jsonl (or its backup) is written."""
    out = []
    for p in (path, path.with_name(path.name + ".1")):
        try:
            st = os.stat(p)
            out.append((st.st_mtime_ns, st.st_size))
        except OSError:
            out.append(None)
    return tuple(out)


def _compute(path: Path, now: float) -> HR.Health:
    return HR.summarize(HR.load(path, now=now), now=now)


class HealthPage(Page):
    key = "health"

    def __init__(self, ctx, now: Callable[[], float] | None = None,
                 events_path: Path | None = None) -> None:
        super().__init__(ctx)
        self.now = now or time.time
        self._events_path = Path(events_path) if events_path else None
        self.health = HR.Health()
        self._key_shown = None
        self._key_pending = None

        body = QWidget()
        root = QVBoxLayout(body)
        root.setContentsMargins(*S.PAGE_MARGINS)
        root.setSpacing(S.GAP)

        head = QHBoxLayout()
        head.addWidget(S.page_title("Health"), 0, Qt.AlignmentFlag.AlignBottom)
        head.addStretch(1)
        self.since_label = S.eyebrow("Last 7 days")
        head.addWidget(self.since_label, 0, Qt.AlignmentFlag.AlignBottom)
        head.addSpacing(12)
        self.copy_button = S.button("Copy diagnostics", kind="accent")
        self.copy_button.setToolTip("A plain-text summary for a bug report: counts, reasons "
                                    "and app names, never what you said.")
        self.copy_button.clicked.connect(self.copy_diagnostics)
        head.addWidget(self.copy_button, 0, Qt.AlignmentFlag.AlignBottom)
        root.addLayout(head)

        self.intro = _text(S.T_SMALL, S.MUTED, rich=False)
        self.intro.setText("How dependably OpenFlow worked on this Mac: every take, hang and "
                           "restart is noted in events.jsonl (counts only, never your words).")
        root.addWidget(self.intro)

        self.empty_card = _card()
        self.empty_card.body.addWidget(S.heading("Nothing recorded yet"))
        self.empty_note = _text(S.T_BODY, S.INK_SOFT, rich=False)
        self.empty_note.setText(
            "Health fills in as you dictate. Each take, and how it ended, shows up here.")
        self.empty_card.body.addWidget(self.empty_note)
        root.addWidget(self.empty_card)

        self.full = QWidget()
        full = QVBoxLayout(self.full)
        full.setContentsMargins(0, 0, 0, 0)
        full.setSpacing(S.GAP)
        root.addWidget(self.full)

        tiles = S.Reflow(S.WIDE)
        a, b = S.Reflow(TILE_PAIR), S.Reflow(TILE_PAIR)
        t1, self.takes_value, self.takes_sub = self._tile("Takes · 24 h / 7 days")
        t2, self.rate_value, self.rate_sub = self._tile("Pasted · 7 days")
        t3, self.p50_value, self.p50_sub = self._tile("Typical wait · p50")
        t4, self.p90_value, self.p90_sub = self._tile("Slow wait · p90")
        a.add(t1)
        a.add(t2)
        b.add(t3)
        b.add(t4)
        tiles.add(a)
        tiles.add(b)
        full.addWidget(tiles)

        r1 = S.Reflow(S.WIDE - 120)
        r1.add(self._failures_card())
        r1.add(self._apps_card())
        full.addWidget(r1)
        r2 = S.Reflow(S.WIDE - 120)
        r2.add(self._stt_card())
        r2.add(self._stability_card())
        full.addWidget(r2)
        root.addStretch(1)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.addWidget(C.scroll_page(body))
        self.full.hide()

    # ── builders ──
    def _tile(self, eyebrow: str):
        c = _card()
        value = _big("–")
        c.body.addWidget(value)
        eb = S.eyebrow(eyebrow)
        eb.setWordWrap(True)
        eb.setMinimumWidth(1)
        c.body.addWidget(eb)
        c.body.addSpacing(2)
        sub = _text(S.T_SMALL, S.MUTED, rich=False)
        c.body.addWidget(sub)
        c.body.addStretch(1)
        return c, value, sub

    def _failures_card(self) -> S.Card:
        c = _card()
        self.fail_eyebrow = S.eyebrow("")
        _card_head(c, "What went wrong", self.fail_eyebrow)
        self.fail_grid = _bar_grid()
        c.body.addLayout(self.fail_grid)
        self.fail_note = _text(S.T_SMALL, S.MUTED, rich=False)
        c.body.addWidget(self.fail_note)
        self.other_note = _text(S.T_SMALL, S.MUTED, rich=False)
        c.body.addWidget(self.other_note)
        c.body.addStretch(1)
        return c

    def _apps_card(self) -> S.Card:
        c = _card()
        _card_head(c, "By app", S.eyebrow("Pasted / total"))
        self.apps_grid = _bar_grid()
        c.body.addLayout(self.apps_grid)
        self.apps_note = _text(S.T_SMALL, S.MUTED, rich=False)
        c.body.addWidget(self.apps_note)
        c.body.addStretch(1)
        return c

    def _stt_card(self) -> S.Card:
        c = _card()
        self.stt_eyebrow = S.eyebrow("")
        _card_head(c, "Speech to text", self.stt_eyebrow)
        self.stt_grid = _bar_grid()
        c.body.addLayout(self.stt_grid)
        self.stt_note = _text(S.T_SMALL, S.MUTED, rich=False)
        c.body.addWidget(self.stt_note)
        c.body.addStretch(1)
        return c

    def _stability_card(self) -> S.Card:
        c = _card()
        self.stab_eyebrow = S.eyebrow("")
        _card_head(c, "Hangs & restarts", self.stab_eyebrow)
        self.hangs_label = _text(S.T_BODY, S.INK, rich=False)
        c.body.addWidget(self.hangs_label)
        c.body.addWidget(C.hairline())
        self.restarts_label = _text(S.T_SMALL, S.INK_SOFT, rich=False)
        c.body.addWidget(self.restarts_label)
        c.body.addStretch(1)
        return c

    # ── data ──
    @property
    def events_path(self) -> Path:
        return self._events_path or events.events_path()

    def shown(self, **kwargs) -> None:
        self._load()

    def _data_key(self, now: float) -> tuple:
        return _stamp(self.events_path), int(now // 3600)   # hourly: the 24 h window moves

    def _load(self) -> None:
        now = self.now()
        key = self._data_key(now)
        if key in (self._key_shown, self._key_pending):
            return
        self._key_pending = key
        path = self.events_path

        def done(data, error) -> None:
            if self._key_pending != key:
                return
            self._key_pending = None
            if error is not None:
                print(f"[hub.health] reload failed: {error!r}", flush=True)
                return
            self.apply(data)
            self._key_shown = key

        run = workers.run_in_thread if self._key_shown is None else workers.refresh_in_thread
        run(self, lambda: _compute(path, now), done)

    def reload(self) -> None:
        """Recompute now, on the calling (Qt) thread."""
        now = self.now()
        self.apply(_compute(self.events_path, now))
        self._key_shown, self._key_pending = self._data_key(now), None

    def apply(self, h: HR.Health) -> None:
        self.health = h
        self.empty_card.setVisible(h.empty)
        self.full.setVisible(not h.empty)
        if h.empty:
            return
        d, w = h.day, h.week
        self.takes_value.setText(f"{d.takes} / {w.takes}")
        self.takes_sub.setText(f"{w.cancelled} cancelled · {w.discarded} with nothing to paste")
        self.rate_value.setText(HR.fmt_pct(w.pasted_pct))
        self.rate_sub.setText(f"{w.pasted} of {w.landing} pasted · {w.card} on a card · "
                              f"{w.failed} failed" if w.landing else "No takes to paste yet")
        self.p50_value.setText(HR.fmt_s(h.p50))
        self.p90_value.setText(HR.fmt_s(h.p90))
        timed = f"key-up to text, {h.timed} pasted take{'s' if h.timed != 1 else ''}"
        self.p50_sub.setText(timed)
        self.p90_sub.setText("9 in 10 takes were this fast or faster")

        problems = h.failures + [(f"On a card: {r}", n) for r, n in h.cards]
        worst = max((n for _, n in problems), default=0)
        _fill_bars(self.fail_grid, [(r, 100.0 * n / worst, str(n), i == 0)
                                    for i, (r, n) in enumerate(problems)])
        self.fail_eyebrow.setText(f"{w.failed + w.card} of {w.landing}".upper() if w.landing else "")
        self.fail_note.setVisible(not problems)
        self.fail_note.setText("Every take that had words landed. Nothing failed this week.")
        other = [f"{n} {r.replace('_', ' ')}" for r, n in h.discards]
        if h.mic_busy:
            other.append(f"{h.mic_busy} mic busy")
        self.other_note.setVisible(bool(other))
        self.other_note.setText("Not transcribed: " + " · ".join(other) if other else "")

        apps = h.apps[:MAX_APPS]
        _fill_bars(self.apps_grid, [(a, 100.0 * p / n if n else 0.0, f"{p}/{n}", p < n)
                                    for a, p, n in apps])
        self.apps_note.setVisible(not apps)
        self.apps_note.setText("Apps show up once a take lands in them.")

        total = sum(n for _, n in h.stt)
        _fill_bars(self.stt_grid, [(label, 100.0 * n / total, str(n), i == 0)
                                   for i, (label, n) in enumerate(h.stt)])
        self.stt_eyebrow.setText(f"{h.fallbacks} fallback{'s' if h.fallbacks != 1 else ''}".upper())
        if h.fallbacks:
            paths = " · ".join(f"{n} × {p}" for p, n in h.fallback_paths)
            self.stt_note.setText(f"The first choice lost the race and another provider "
                                  f"answered: {paths}.")
        else:
            self.stt_note.setText("No fallbacks: the first choice answered every time."
                                  if total else "No transcribed takes yet.")

        n_hangs = sum(n for _, n, _ in h.hangs)
        self.stab_eyebrow.setText(f"{n_hangs} hang{'s' if n_hangs != 1 else ''} · "
                                  f"{len(h.restarts)} restart{'s' if len(h.restarts) != 1 else ''}"
                                  .upper())
        self.hangs_label.setText(
            "\n".join(f"{n} × {p} stuck (worst {w_s:.0f} s)" for p, n, w_s in h.hangs)
            if h.hangs else "No hangs this week.")
        if h.restarts:
            rows = [f"{HR.fmt_when(r.ts)} · {r.detail}" for r in h.restarts[:MAX_RESTARTS]]
            more = len(h.restarts) - MAX_RESTARTS
            if more > 0:
                rows.append(f"and {more} more")
            self.restarts_label.setText("\n".join(rows))
        else:
            self.restarts_label.setText(f"No unexpected restarts ({h.starts} start"
                                        f"{'s' if h.starts != 1 else ''}, all after a clean quit).")

    # ── diagnostics ──
    def diagnostics(self) -> str:
        return HR.diagnostics_text(_compute(self.events_path, self.now()))

    def copy_diagnostics(self) -> None:
        try:
            text = self.diagnostics()
            QGuiApplication.clipboard().setText(text)
            self.copy_button.setText("Copied")
        except Exception as e:  # noqa: BLE001 — never crash the window
            print(f"[hub.health] copy diagnostics failed: {e!r}", flush=True)
            self.copy_button.setText("Couldn't copy")
        QTimer.singleShot(COPIED_MS, self._reset_copy)

    def _reset_copy(self) -> None:
        try:
            self.copy_button.setText("Copy diagnostics")
        except RuntimeError:
            pass   # the page was rebuilt meanwhile
