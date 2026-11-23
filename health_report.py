"""Numbers for the hub's Health page, from events.jsonl (events.py).

Pure functions over event dicts; the only I/O is load(). No transcript
text is ever in the events, so nothing here can show or copy any.

What is counted, and how:
- A take "landed or failed" when its outcome is pasted, card or failed:
  the user said something and expected text. "% pasted" is pasted over
  those. Cancelled takes (the user's ✕ / Esc) and discarded ones (too
  short, no speech, no input, a made-up transcript) are listed apart.
- Latency is the take's `timings.total` (key-up to the text landing) over
  pasted live takes; re-runs (Undo / Retry) don't start at a key-up.
- Restarts are daemon_start events whose previous_exit isn't clean (or the
  first run with event logging).
"""
from __future__ import annotations

import math
import platform
import re
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Iterable, Sequence

import events

DAY_S = 24 * 3600
WEEK_S = 7 * DAY_S
LANDING = (events.PASTED, events.CARD, events.FAILED)
MAX_RECENT = 12            # recent problems in the diagnostics text
STT_LABELS = {"stream": "stream", "upload": "Sarvam upload", "groq": "Groq Whisper"}
PROVIDER_LABELS = {"elevenlabs": "ElevenLabs", "sarvam": "Sarvam"}
_EXC = re.compile(r"^([A-Za-z_][\w.]*(?:Error|Exception|Failed|Timeout|Refused))\b")


def load(path: Path | str | None = None, now: float | None = None) -> list[dict]:
    """The last week of events (and a little more), oldest first."""
    now = time.time() if now is None else now
    return events.read(path, since=now - WEEK_S - DAY_S)


def percentile(values: Sequence[float], q: float) -> float | None:
    """Nearest-rank percentile; None for no values."""
    vals = sorted(v for v in values if isinstance(v, (int, float)))
    if not vals:
        return None
    k = max(0, min(len(vals) - 1, math.ceil(q / 100.0 * len(vals)) - 1))
    return vals[k]


def reason_of(ev: dict) -> str:
    """A failure's group: the exception name, else the text before ': '."""
    err = str(ev.get("error") or "").strip()
    if not err:
        return "unknown"
    if err.startswith("STT failed:"):
        return err.split(" — ", 1)[0]
    m = _EXC.match(err)
    if m:
        return m.group(1)
    head = err.split(": ", 1)[0]
    return head if len(head) <= 60 else head[:59] + "…"


def stt_label(ev: dict) -> str | None:
    path = ev.get("stt_path")
    if not path:
        return None
    if path == "stream":
        provider = str(ev.get("stt_provider") or "sarvam")
        return f"{PROVIDER_LABELS.get(provider, provider)} stream"
    return STT_LABELS.get(path, str(path))


@dataclass
class Window:
    """Take counts over one window (24 h or 7 days)."""
    takes: int = 0
    pasted: int = 0
    card: int = 0
    failed: int = 0
    cancelled: int = 0
    discarded: int = 0

    @property
    def landing(self) -> int:
        return self.pasted + self.card + self.failed

    @property
    def pasted_pct(self) -> float | None:
        return 100.0 * self.pasted / self.landing if self.landing else None


@dataclass
class Restart:
    ts: float
    previous_exit: str
    detail: str


@dataclass
class Health:
    now: float = 0.0
    day: Window = field(default_factory=Window)
    week: Window = field(default_factory=Window)
    failures: list[tuple[str, int]] = field(default_factory=list)      # 7 d, failed takes
    cards: list[tuple[str, int]] = field(default_factory=list)         # 7 d, paste_status
    discards: list[tuple[str, int]] = field(default_factory=list)      # 7 d, why
    apps: list[tuple[str, int, int]] = field(default_factory=list)     # (app, pasted, landing)
    p50: float | None = None
    p90: float | None = None
    timed: int = 0
    stt: list[tuple[str, int]] = field(default_factory=list)
    fallbacks: int = 0
    fallback_paths: list[tuple[str, int]] = field(default_factory=list)
    hangs: list[tuple[str, int, float]] = field(default_factory=list)  # (probe, n, worst s)
    starts: int = 0
    restarts: list[Restart] = field(default_factory=list)
    mic_busy: int = 0
    recent: list[dict] = field(default_factory=list)                   # recent problem takes
    first_ts: float | None = None

    @property
    def empty(self) -> bool:
        return not (self.week.takes or self.starts or self.hangs or self.mic_busy)


def _count(w: Window, outcome: str) -> None:
    w.takes += 1
    base = outcome.split(":", 1)[0]
    if base == events.PASTED:
        w.pasted += 1
    elif base == events.CARD:
        w.card += 1
    elif base == events.FAILED:
        w.failed += 1
    elif base == events.CANCELLED:
        w.cancelled += 1
    else:
        w.discarded += 1


def summarize(evs: Iterable[dict], now: float | None = None) -> Health:
    now = time.time() if now is None else now
    h = Health(now=now)
    failures, cards, discards, stt, fb = Counter(), Counter(), Counter(), Counter(), Counter()
    apps: dict[str, list[int]] = {}
    hang_n, hang_worst = Counter(), {}
    totals: list[float] = []
    for ev in evs:
        try:
            ts = float(ev.get("ts") or 0)
        except (TypeError, ValueError):
            continue
        age = now - ts
        if age < 0 or age > WEEK_S:
            continue
        h.first_ts = ts if h.first_ts is None else min(h.first_ts, ts)
        kind = ev.get("type")
        if kind == events.TAKE:
            outcome = str(ev.get("outcome") or "")
            _count(h.week, outcome)
            if age <= DAY_S:
                _count(h.day, outcome)
            base, _, why = outcome.partition(":")
            if base == events.FAILED:
                failures[reason_of(ev)] += 1
            elif base == events.CARD:
                cards[str(ev.get("paste_status") or "not pasted")] += 1
            elif base == events.DISCARDED:
                discards[why or "other"] += 1
            if base in LANDING:
                app = ev.get("app") or "Unknown app"
                row = apps.setdefault(app, [0, 0])
                row[1] += 1
                row[0] += base == events.PASTED
                label = stt_label(ev)
                if label:
                    stt[label] += 1
            if base == events.PASTED and not ev.get("rerun"):
                total = (ev.get("timings") or {}).get("total")
                if isinstance(total, (int, float)):
                    totals.append(float(total))
            if base in (events.FAILED, events.CARD):
                h.recent.append(ev)
        elif kind == events.STT_FALLBACK:
            h.fallbacks += 1
            fb[f"{ev.get('failed') or '?'} → {ev.get('won') or '?'}"] += 1
        elif kind == events.HANG:
            probe = str(ev.get("probe") or "?")
            secs = float(ev.get("seconds") or 0)
            if ev.get("phase", "stuck") == "stuck":
                hang_n[probe] += 1
            hang_worst[probe] = max(hang_worst.get(probe, 0.0), secs)
        elif kind == events.DAEMON_START:
            h.starts += 1
            prev = str(ev.get("previous_exit") or "")
            if prev not in (events.CLEAN, events.FIRST_RUN):
                h.restarts.append(Restart(ts, prev, events.describe_exit(ev)))
        elif kind == events.MIC_BUSY:
            h.mic_busy += 1
    h.failures = failures.most_common()
    h.cards = cards.most_common()
    h.discards = discards.most_common()
    h.stt = stt.most_common()
    h.fallback_paths = fb.most_common()
    h.apps = sorted(((a, p, n) for a, (p, n) in apps.items()), key=lambda r: (-r[2], r[0]))
    h.hangs = sorted(((p, n, hang_worst.get(p, 0.0)) for p, n in hang_n.items()),
                     key=lambda r: -r[1])
    h.p50, h.p90, h.timed = percentile(totals, 50), percentile(totals, 90), len(totals)
    h.recent = sorted(h.recent, key=lambda e: float(e.get("ts") or 0))[-MAX_RECENT:]
    h.restarts.reverse()            # newest first
    return h


# ── formatting ───────────────────────────────────────────────────────────
def fmt_pct(v: float | None) -> str:
    return "–" if v is None else f"{v:.0f}%"


def fmt_s(v: float | None) -> str:
    return "–" if v is None else f"{v:.2f} s"


def fmt_when(ts: float) -> str:
    d = datetime.fromtimestamp(ts)
    return f"{d:%b} {d.day}, {d:%H:%M}"


def _window_line(name: str, w: Window) -> str:
    return (f"{name}: {w.takes} takes · pasted {w.pasted}/{w.landing} ({fmt_pct(w.pasted_pct)})"
            f" · card {w.card} · failed {w.failed} · cancelled {w.cancelled}"
            f" · discarded {w.discarded}")


def diagnostics_text(h: Health, app_version: str | None = None) -> str:
    """Plain-text summary for "Copy diagnostics". Counts, reasons, timings
    and app names only: never what was said."""
    lines = [f"OpenFlow diagnostics · {fmt_when(h.now)}"]
    sysline = f"macOS {platform.mac_ver()[0] or '?'} · Python {platform.python_version()}"
    if app_version:
        sysline = f"OpenFlow {app_version} · " + sysline
    lines += [sysline, "", _window_line("Last 24 h", h.day), _window_line("Last 7 days", h.week),
              f"Latency (key-up to text, pasted live takes, 7 d): p50 {fmt_s(h.p50)} · "
              f"p90 {fmt_s(h.p90)} · {h.timed} timed", ""]

    def block(title: str, rows) -> None:
        lines.append(title)
        rows = [f"  {r}" for r in rows]
        lines.extend(rows or ["  none"])
        lines.append("")

    block("Failures by reason (7 d):", (f"{n} × {r}" for r, n in h.failures))
    block("Shown on a card instead of pasted (7 d):", (f"{n} × {r}" for r, n in h.cards))
    block("Discarded (7 d):", (f"{n} × {r}" for r, n in h.discards))
    block("By app, pasted / total (7 d):",
          (f"{a}: {p}/{n}" for a, p, n in h.apps))
    block(f"Speech-to-text (7 d), {h.fallbacks} fallback(s):",
          [f"{n} × {label}" for label, n in h.stt]
          + [f"fallback {n} × {path}" for path, n in h.fallback_paths])
    block("Hangs (7 d):", (f"{n} × {p} (worst {w:.1f} s)" for p, n, w in h.hangs))
    block(f"Restarts (7 d), {h.starts} start(s):",
          (f"{fmt_when(r.ts)} · {r.detail}" for r in h.restarts))
    if h.mic_busy:
        lines += [f"Microphone busy: {h.mic_busy} time(s) (7 d)", ""]
    block("Recent problem takes:",
          (f"{fmt_when(float(e.get('ts') or 0))} · {e.get('app') or '?'} · {e.get('outcome')}"
           + (f" · {e.get('paste_status')}" if e.get("outcome") == events.CARD else "")
           + (f" · {e.get('error')}" if e.get("error") else "")
           + (f" · stt {e.get('stt_path')}" if e.get("stt_path") else "")
           for e in reversed(h.recent)))
    return "\n".join(lines).rstrip() + "\n"
