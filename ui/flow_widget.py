"""Flow widget — OpenFlow's on-screen control.

Spec:   docs/superpowers/specs/2026-09-30-flow-widget-design.md
Mockup: docs/design/flow-widget-mockup.html

A pure view. It renders the state the daemon sends over widget_channel and
sends user actions back. Sizes and placement come from ui.widget_geometry,
colours from ui.widget_theme, strings from ui.widget_copy.
"""
from __future__ import annotations

import html
import math
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from PyQt6.QtCore import (QAbstractAnimation, QEasingCurve, QObject, QParallelAnimationGroup,
                          QPoint, QPointF, QPropertyAnimation, QRect, QRectF,
                          QSequentialAnimationGroup, Qt, QTimer, QUrl, QVariantAnimation,
                          pyqtSignal)
from PyQt6.QtGui import (QColor, QCursor, QDesktopServices, QFont, QGuiApplication,
                         QIcon, QPainter, QPainterPath, QPen, QPixmap)
from PyQt6.QtWidgets import (QApplication, QFrame, QGraphicsDropShadowEffect,
                             QHBoxLayout, QLabel, QMenu, QPushButton, QScrollArea,
                             QVBoxLayout, QWidget)

import supervisor
from openflow_logger import get_logger, log_exception
from ui import widget_copy as copy
from ui.fonts import load_fonts
from ui.hover_relay import HoverRelay
from ui.screens import ScreenTracker
from ui.vibrancy import pin_overlay
from ui.widget_geometry import (DRAG_THRESHOLD, POSITIONS, Rect, clamp_to_screen,
                                nearest_dock, popup_max_height, popup_rect, widget_rect)
from ui.widget_geometry import WIDGET_SCALE as S
from ui.widget_theme import APPEARANCES, FONT_SERIF, FONT_UI, Theme, resolve
from widget_channel import SOCKET_PATH, WidgetClient

M = 16  # transparent margin around every shape: room for the drop shadow
DOT_SHAPE = (0.45, 0.7, 0.9, 1.0, 0.85, 0.65, 0.4)
# Mic loudness window for the waveform, in dBFS: below FLOOR the dots stay
# flat, at CEIL they're full height. Fitted to the user's own takes
# (40 kept takes, 2026-11-17): room noise -55…-45 dB, speech -38…-30 dB
# (median -35), peaks -25. The old -55 floor let room noise twitch the dots;
# now noise stays flat, normal speech fills ~60%, a raised voice tops out.
LEVEL_FLOOR_DB = -50.0
LEVEL_CEIL_DB = -24.0
# The voice is clearly heard from here (the quiet end of speech): at and
# above it the dots are solid, below it they fade — "talk until the dots
# are solid" is the whole volume guide.
LEVEL_HEARD_DB = -42.0
LEVEL_DIM_ALPHA = 105
# Smoothing per frame (time constants, s): rise fast so a syllable shows at
# once, fall slower so the motion reads instead of flickering. The mic level
# arrives ~20x a second as single-block RMS; easing it every 16 ms frame is
# what keeps the dots from stepping.
LEVEL_ATTACK_S = 0.05
LEVEL_RELEASE_S = 0.22


def level_from_rms(rms: float) -> float:
    """Mic RMS (0–1) → waveform level (0–1) on a loudness (dB) scale."""
    if rms <= 0:
        return 0.0
    db = 20 * math.log10(rms)
    return max(0.0, min(1.0, (db - LEVEL_FLOOR_DB) / (LEVEL_CEIL_DB - LEVEL_FLOOR_DB)))


LEVEL_HEARD = level_from_rms(10 ** (LEVEL_HEARD_DB / 20))


def ease_level(current: float, target: float, dt: float) -> float:
    """One frame of the level's easing toward `target` over `dt` seconds."""
    if dt <= 0:
        return current
    tau = LEVEL_ATTACK_S if target > current else LEVEL_RELEASE_S
    return current + (target - current) * (1.0 - math.exp(-dt / tau))


def level_alpha(level: float) -> int:
    """Dot opacity for a level: faded while the voice is too quiet to be
    heard clearly, solid once it is."""
    lo = LEVEL_HEARD * 0.3
    f = max(0.0, min(1.0, (level - lo) / (LEVEL_HEARD - lo)))
    return int(LEVEL_DIM_ALPHA + (255 - LEVEL_DIM_ALPHA) * f)
def hands_free_breath(t: float) -> float:
    """Hands-free ring opacity at t seconds: 0.45 → 1 → 0.45 every BREATH_S."""
    return 0.45 + 0.55 * (0.5 - 0.5 * math.cos(2 * math.pi * t / BREATH_S))


RECORDING_VIEWS = ("recording", "silent", "processing")
HANDS_FREE_VIEWS = ("recording", "silent")  # where a hands-free session shows its ring
ANIMATED_VIEWS = ("recording", "processing")  # views that need the frame timer
FOLLOW_MS = 2000  # safety-net re-check of its display; focus events do the rest
                  # at once (ui/screens.py FocusWatch, spec 2026-10-05-footprint)
# ── motion system ──
# Motion (user decision 2026-10-01): the widget morphs and its contents grow in
# together; the hover tooltip follows once the mic is there; pop-ups slide out
# from the widget and fade away when dismissed.
# One set of numbers for everything that moves (polish 2026-10-11: cancel and
# the other transitions looked janky). Growing / arriving takes MORPH_MS or
# POPUP_IN_MS; shrinking / leaving is a little quicker (COLLAPSE_MS,
# POPUP_OUT_MS). One curve everywhere, OutCubic (≈ the spec's
# cubic-bezier(.2,.8,.2,1)): it answers at once and settles softly, and
# nothing accelerates into a hard stop. Every motion starts from what is on
# screen right now, so an interruption bends the motion instead of jumping.
MORPH_MS = 220
COLLAPSE_MS = 160
POPUP_IN_MS = 200
POPUP_OUT_MS = 140
TOOLTIP_DELAY_MS = 150
SWAP_DELAY_MS = 90  # a pop-up replacing another waits while the old one fades
CONTENT_OUT = 0.5   # leaving contents are gone by this fraction of a morph…
CONTENT_IN_DELAY = 0.25  # …and arriving ones start here (if something is leaving)
FRAME_MS = 16       # frame timers (waveform, timer lines): in step with the morph
EASE = QEasingCurve.Type.OutCubic
_EASE = QEasingCurve(EASE)
SLIDE = 8  # how far a pop-up slides in from the widget, in points


def ease(u: float) -> float:
    """The motion curve at progress u (clamped to 0…1)."""
    return _EASE.valueForProgress(max(0.0, min(1.0, u)))


def lerp(a: float, b: float, t: float) -> float:
    return a + (b - a) * t


def lerp_rect(a: QRectF, b: QRectF, t: float) -> QRectF:
    return QRectF(lerp(a.x(), b.x(), t), lerp(a.y(), b.y(), t),
                  lerp(a.width(), b.width(), t), lerp(a.height(), b.height(), t))


def _running(anim: QAbstractAnimation | None) -> bool:
    return anim is not None and anim.state() != QAbstractAnimation.State.Stopped
# Hands-free (double-tap) sessions: an accent ring around the recording pill
# breathes 0.45 ↔ 1 opacity, and the first session per run shows a hint.
BREATH_S = 1.6
RING_GAP = 2.5    # ring ↔ pill, × S
RING_WIDTH = 1.5  # × S
HANDS_FREE_HINT_MS = 2500
MIC_SETTINGS_URLS = (
    "x-apple.systempreferences:com.apple.Sound-Settings.extension?input",
    "x-apple.systempreferences:com.apple.preference.sound",
)


# ── helpers ───────────────────────────────────────────────────────────────
def qc(rgba) -> QColor:
    return QColor(*rgba)


def css(rgba) -> str:
    r, g, b, a = rgba
    return f"rgba({r},{g},{b},{a / 255:.3f})"


def ui_font(size: float, weight: int = 400) -> QFont:
    f = QFont(FONT_UI)
    f.setPointSizeF(size)
    f.setWeight(QFont.Weight(weight))
    return f


def serif_font(size: float) -> QFont:
    f = QFont(FONT_SERIF)
    f.setPointSizeF(size)
    f.setWeight(QFont.Weight.Normal)
    try:  # Qt ≥ 6.7: pin Fraunces' optical size as in the mockup
        f.setVariableAxis(QFont.Tag("opsz"), 18.0)
    except Exception:
        pass
    return f


def make_overlay(w: QWidget) -> None:
    """Frameless, always-on-top, never takes focus."""
    # NoDropShadowWindowHint: we paint our own soft shadow; macOS's native one
    # traces the transparent window's pixels into a grey ghost outline.
    w.setWindowFlags(Qt.WindowType.FramelessWindowHint | Qt.WindowType.Tool
                     | Qt.WindowType.WindowStaysOnTopHint
                     | Qt.WindowType.WindowDoesNotAcceptFocus
                     | Qt.WindowType.NoDropShadowWindowHint)
    w.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
    w.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
    # Qt.Tool becomes an NSPanel that hides whenever the app is inactive, and
    # OpenFlow is never the active app: without this nothing ever shows.
    w.setAttribute(Qt.WidgetAttribute.WA_MacAlwaysShowToolWindow)


# The widget runs under LaunchServices in the app bundle, where print()
# output goes nowhere; diagnostics go to ~/.openflow/openflow.log instead.
_log = get_logger("flow_widget")


def _pin(w: QWidget) -> None:
    if not pin_overlay(w):
        _log.warning("pin_overlay failed for %s; it may not show on every Space",
                     type(w).__name__)


def add_shadow(w: QWidget, theme: Theme) -> None:
    eff = QGraphicsDropShadowEffect(w)
    eff.setBlurRadius(28)
    eff.setOffset(0, 8)
    eff.setColor(qc(theme.shadow))
    w.setGraphicsEffect(eff)


def window_geometry(rect: Rect) -> QRect:
    return QRect(round(rect.x) - M, round(rect.y) - M,
                 round(rect.w) + 2 * M, round(rect.h) + 2 * M)


def shape_rect(w: QWidget) -> QRectF:
    return QRectF(M, M, w.width() - 2 * M, w.height() - 2 * M)


def headline(text: str, theme: Theme) -> QLabel:
    lbl = QLabel(text)
    lbl.setFont(serif_font(15.5))
    lbl.setStyleSheet(f"color:{css(theme.text)};background:transparent;")
    return lbl


def solid_button(text: str, theme: Theme, on_click, size: float = 14) -> QPushButton:
    b = QPushButton(text)
    b.setCursor(Qt.CursorShape.PointingHandCursor)
    b.setFocusPolicy(Qt.FocusPolicy.NoFocus)
    b.setFont(ui_font(size, 600))
    b.setStyleSheet(
        f"QPushButton{{background:{css(theme.button_bg)};color:{css(theme.button_text)};"
        f"border:none;border-radius:15px;padding:6px 13px;}}"
        f"QPushButton:hover{{background:{css(theme.button_hover)};}}")
    b.clicked.connect(on_click)
    return b


def open_mic_settings() -> None:
    for url in MIC_SETTINGS_URLS:
        if QDesktopServices.openUrl(QUrl(url)):
            return


# ── right-click menu ─────────────────────────────────────────────────────
HIDE_MS = 60 * 60 * 1000  # "Hide for 1 hour"
# 24-unit line icons, as in the approved menu mockup (2026-10-01).
_MENU_ICONS = {
    "clock": '<circle cx="12" cy="13" r="7"/><path d="M12 10v3l2 2"/><path d="M5 4L3 6M19 4l2 2"/>',
    "gear": '<circle cx="12" cy="12" r="3"/><path d="M12 3v3M12 18v3M3 12h3M18 12h3M5.6 5.6l2.1 2.1M16.3 16.3l2.1 2.1M5.6 18.4l2.1-2.1M16.3 7.7l2.1-2.1"/>',
    "mic": '<rect x="9" y="3" width="6" height="11" rx="3"/><path d="M5 11a7 7 0 0 0 14 0"/><path d="M12 18v3"/>',
    "tone": '<path d="M5 7h14"/><path d="M5 12h10"/><path d="M5 17h6"/>',
    "dock": '<rect x="3" y="5" width="18" height="14" rx="2"/><path d="M8 19v-6"/>',
    "palette": '<circle cx="12" cy="12" r="8"/><path d="M12 4a8 8 0 0 0 0 16"/>',
    "list": '<rect x="5" y="4" width="14" height="17" rx="2"/><path d="M9 9h6M9 13h6M9 17h4"/>',
    "paste": '<rect x="5" y="5" width="12" height="16" rx="2"/><path d="M9 3h4a1 1 0 0 1 1 1v2H8V4a1 1 0 0 1 1-1z"/><path d="M13 13h7M17 10l3 3-3 3"/>',
    "tick": '<path d="M5 12.5l4.5 4.5L19 7"/>',
}


def menu_icon(name: str | None, rgba, size: int = 18) -> QIcon:
    """A line icon in the given colour, drawn at 2x for Retina; None = blank
    (keeps labels aligned in a list where only the current item is ticked)."""
    pix = QPixmap(size * 2, size * 2)
    pix.setDevicePixelRatio(2.0)
    pix.fill(Qt.GlobalColor.transparent)
    if name is not None:
        from PyQt6.QtCore import QByteArray
        from PyQt6.QtSvg import QSvgRenderer
        r, g, b = rgba[:3]
        svg = (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" '
               f'stroke="rgb({r},{g},{b})" stroke-width="1.8" stroke-linecap="round" '
               f'stroke-linejoin="round">{_MENU_ICONS[name]}</svg>')
        p = QPainter(pix)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        QSvgRenderer(QByteArray(svg.encode())).render(p, QRectF(0, 0, size, size))
        p.end()
    return QIcon(pix)


def input_devices() -> list[str]:
    """Names of the Mac's microphones, as CoreAudio (and so the recorder) knows them."""
    try:
        from PyQt6.QtMultimedia import QMediaDevices
        return [d.description() for d in QMediaDevices.audioInputs()]
    except Exception:
        return []


# ── pop-ups ───────────────────────────────────────────────────────────────
class Surface(QWidget):
    """Base for pop-ups: rounded surface, hairline border, drop shadow."""

    def __init__(self, theme: Theme, radius: float | None = None) -> None:
        super().__init__(None)
        make_overlay(self)
        self.theme = theme
        self.radius = radius  # None = fully rounded pill
        self.fill: QColor | None = None  # None = the theme's surface, with a hairline
        self.target_rect: Rect | None = None
        self.enter_delay_ms = 0
        self._motion: QAbstractAnimation | None = None
        add_shadow(self, theme)

    def shape_size(self) -> tuple[float, float]:
        self.adjustSize()
        hint = self.sizeHint()
        return (hint.width() - 2 * M, hint.height() - 2 * M)

    def show_at(self, rect: Rect, slide: tuple[float, float] = (0, 0),
                animate: bool = True) -> None:
        """First call: wait enter_delay_ms, then fade in while sliding `slide`
        points into place. Later calls (re-placement) leave a pop-up that is
        already where it should be alone (its entrance keeps playing), and
        glide one that must move from where it is now (or jump: animate=False,
        e.g. to another display)."""
        old, self.target_rect = self.target_rect, rect
        geo = window_geometry(rect)
        if self.isVisible():
            if old == rect:
                return
            if self._motion is not None:
                self._motion.stop()
            if not animate:
                self.setWindowOpacity(1.0)
                self.setGeometry(geo)
                return
            self.resize(geo.size())
            fade = QPropertyAnimation(self, b"windowOpacity", self)
            fade.setStartValue(self.windowOpacity())
            fade.setEndValue(1.0)
            move = QPropertyAnimation(self, b"pos", self)
            move.setStartValue(self.pos())
            move.setEndValue(geo.topLeft())
            glide = QParallelAnimationGroup(self)
            for anim in (fade, move):
                anim.setDuration(POPUP_IN_MS)
                anim.setEasingCurve(EASE)
                glide.addAnimation(anim)
            self._motion = glide
            glide.start()
            return
        start = geo.translated(round(slide[0]), round(slide[1]))
        self.setGeometry(start)
        self.setWindowOpacity(0.0)
        self.show()
        QTimer.singleShot(0, lambda: _pin(self))
        fade = QPropertyAnimation(self, b"windowOpacity", self)
        fade.setStartValue(0.0)
        fade.setEndValue(1.0)
        move = QPropertyAnimation(self, b"pos", self)
        move.setStartValue(start.topLeft())
        move.setEndValue(geo.topLeft())
        enter = QParallelAnimationGroup(self)
        for anim in (fade, move):
            anim.setDuration(POPUP_IN_MS)
            anim.setEasingCurve(EASE)
            enter.addAnimation(anim)
        seq = QSequentialAnimationGroup(self)
        if self.enter_delay_ms:
            seq.addPause(self.enter_delay_ms)
        seq.addAnimation(enter)
        self._motion = seq
        seq.start()

    def dismiss(self) -> None:
        """Fade out, then close and delete."""
        if self._motion is not None:
            self._motion.stop()
        if not self.isVisible() or self.windowOpacity() == 0.0:
            self.close()
            self.deleteLater()
            return
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        fade = QPropertyAnimation(self, b"windowOpacity", self)
        fade.setStartValue(self.windowOpacity())
        fade.setEndValue(0.0)
        fade.setDuration(POPUP_OUT_MS)
        # Same curve as everything else: InCubic held the pop-up near full
        # opacity, then dropped it in the last frames, which read as a snap.
        fade.setEasingCurve(EASE)
        fade.finished.connect(self.close)
        fade.finished.connect(self.deleteLater)
        self._motion = fade
        fade.start()

    def paintEvent(self, _e) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        r = shape_rect(self)
        rad = r.height() / 2 if self.radius is None else self.radius
        if self.fill is None:
            p.setPen(QPen(qc(self.theme.hairline), 1))
            p.setBrush(qc(self.theme.surface))
        else:
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(self.fill)
        p.drawRoundedRect(r.adjusted(0.5, 0.5, -0.5, -0.5), rad, rad)
        self.paint_extra(p, r)

    def paint_extra(self, p: QPainter, r: QRectF) -> None:
        pass


class Tooltip(Surface):
    """'Dictate' (Fraunces) + the key in a chip, white on the widget's red."""

    def __init__(self, theme: Theme, title: str, hint: str) -> None:
        super().__init__(theme)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.enter_delay_ms = TOOLTIP_DELAY_MS  # the mic grows in first
        # Not scaled with the widget: at 86% "Dictate" was too small to read
        # (user decision 2026-10-01), so it's larger than the original 15.5.
        # Red like the mic button, the key in a soft chip (option C, user
        # decision 2026-10-01).
        self.fill = qc(theme.accent)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(M + 16, M + 8, M + 8, M + 8)
        lay.setSpacing(9)
        title_label = headline(title, theme)
        title_label.setFont(serif_font(18))
        title_label.setStyleSheet("color:#FFFFFF;background:transparent;")
        lay.addWidget(title_label, 0, Qt.AlignmentFlag.AlignVCenter)
        self.hint_label = QLabel(hint)
        self.hint_label.setFont(ui_font(14, 500))
        self.hint_label.setStyleSheet("color:#FFFFFF;background:rgba(255,255,255,0.2);"
                                      "border-radius:12px;padding:3px 10px;")
        lay.addWidget(self.hint_label, 0, Qt.AlignmentFlag.AlignVCenter)


def chip_button(text: str, on_click) -> QPushButton:
    """A soft white chip on the widget's red, like the Dictate tooltip's key."""
    b = QPushButton(text)
    b.setCursor(Qt.CursorShape.PointingHandCursor)
    b.setFocusPolicy(Qt.FocusPolicy.NoFocus)
    b.setFont(ui_font(14, 600))
    b.setStyleSheet(
        "QPushButton{background:rgba(255,255,255,0.2);color:#FFFFFF;"
        "border:none;border-radius:13px;padding:4px 12px;}"
        "QPushButton:hover{background:rgba(255,255,255,0.32);}"
        "QPushButton:pressed{background:rgba(255,255,255,0.42);}")
    b.clicked.connect(on_click)
    return b


class Toast(Surface):
    """Headline + one chip button, styled like the Tooltip (white Fraunces on
    the widget's red, user feedback 2026-10-02: the cream toast with a black
    button didn't match); optional shrinking timer line on the bottom edge.
    No button_text: the headline alone ("Restarting…")."""

    def __init__(self, theme: Theme, title: str, button_text: str | None, on_button=None,
                 timer_s: float | None = None) -> None:
        super().__init__(theme)
        self.fill = qc(theme.accent)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(M + 16, M + 6, M + 7, M + 6)
        lay.setSpacing(10)
        title_label = headline(title, theme)
        title_label.setFont(serif_font(18))
        title_label.setStyleSheet("color:#FFFFFF;background:transparent;")
        lay.addWidget(title_label, 0, Qt.AlignmentFlag.AlignVCenter)
        self.title_label = title_label
        self.button = None
        if button_text:
            self.button = chip_button(button_text, on_button)
            lay.addWidget(self.button, 0, Qt.AlignmentFlag.AlignVCenter)
        else:
            lay.setContentsMargins(M + 16, M + 9, M + 16, M + 9)
        self._timer_s = timer_s
        self._t0 = time.monotonic()
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._tick)
        if timer_s:
            self._timer.start(FRAME_MS)

    def _tick(self) -> None:
        self.update()
        if time.monotonic() - self._t0 >= self._timer_s:
            self._timer.stop()  # bar is empty; nothing left to animate

    def paint_extra(self, p: QPainter, r: QRectF) -> None:
        if not self._timer_s:
            return
        frac = max(0.0, 1.0 - (time.monotonic() - self._t0) / self._timer_s)
        clip = QPainterPath()
        clip.addRoundedRect(r, r.height() / 2, r.height() / 2)
        p.setClipPath(clip)
        bar = QColor(255, 255, 255, 150)
        p.fillRect(QRectF(r.left(), r.bottom() - 2, r.width() * frac, 2), bar)


class MarkIcon(QWidget):
    """The OpenFlow mark: two open rings around a terracotta dot."""

    def __init__(self, theme: Theme) -> None:
        super().__init__()
        self.theme = theme
        self.setFixedSize(16, 16)

    def paintEvent(self, _e) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        pen = QPen(qc(self.theme.text), 1.3)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        p.setPen(pen)
        p.drawArc(QRectF(2.5, 2.5, 11, 11), 30 * 16, 300 * 16)
        p.drawArc(QRectF(5, 5, 6, 6), -80 * 16, 290 * 16)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(qc(self.theme.accent))
        p.drawEllipse(QPointF(8, 8), 1.6, 1.6)


class PulseDot(QWidget):
    def __init__(self, theme: Theme) -> None:
        super().__init__()
        self.theme = theme
        self.setFixedSize(14, 14)
        self._t0 = time.monotonic()
        t = QTimer(self)
        t.timeout.connect(self.update)
        t.start(FRAME_MS)

    def paintEvent(self, _e) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        phase = ((time.monotonic() - self._t0) % 1.6) / 1.6
        ring = qc(self.theme.accent)
        ring.setAlpha(int(150 * (1 - phase)))
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(ring)
        p.drawEllipse(QPointF(7, 7), 3.5 + 3.5 * phase, 3.5 + 3.5 * phase)
        p.setBrush(qc(self.theme.accent))
        p.drawEllipse(QPointF(7, 7), 3.5, 3.5)


class CountdownClose(QWidget):
    """✕ with a terracotta ring that empties over `seconds`; paused while hovered."""

    def __init__(self, theme: Theme, seconds: float, on_close) -> None:
        super().__init__()
        self.theme = theme
        self.seconds = seconds
        self._on_close = on_close
        self.setFixedSize(22, 22)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.paused = False
        self._elapsed = 0.0
        self._last = time.monotonic()
        self._fired = False
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._step)
        self._timer.start(FRAME_MS)

    def _fire(self) -> None:
        if not self._fired:
            self._fired = True
            self._timer.stop()
            self.update()
            self._on_close()

    def _step(self) -> None:
        now = time.monotonic()
        if not self.paused:
            self._elapsed += now - self._last
        self._last = now
        if self._elapsed >= self.seconds:
            self._fire()
        self.update()

    def mouseReleaseEvent(self, e) -> None:
        if e.button() == Qt.MouseButton.LeftButton:
            self._fire()

    def paintEvent(self, _e) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        r = QRectF(1, 1, 20, 20)
        p.setPen(QPen(qc(self.theme.hairline), 1.5))
        p.drawEllipse(r)
        frac = max(0.0, 1.0 - self._elapsed / self.seconds)
        pen = QPen(qc(self.theme.accent), 1.5)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        p.setPen(pen)
        p.drawArc(r, 90 * 16, int(frac * 360 * 16))
        p.setPen(QPen(qc(self.theme.text), 1.4))
        c = QPointF(11, 11)
        p.drawLine(c + QPointF(-3, -3), c + QPointF(3, 3))
        p.drawLine(c + QPointF(-3, 3), c + QPointF(3, -3))


class Card(Surface):
    """Couldn't-paste card (state 6)."""
    W = 340

    BODY_W = W - 32  # inside the 16 pt side margins

    def __init__(self, theme: Theme, text: str, on_copy, on_dismiss,
                 max_height: float | None = None, not_pasted: bool = False,
                 queued: bool = False, recovered: bool = False) -> None:
        super().__init__(theme, radius=18)
        self.setFixedWidth(self.W + 2 * M)
        muted = f"color:{css(theme.muted)};background:transparent;"
        v = QVBoxLayout(self)
        v.setContentsMargins(M + 16, M + 14, M + 16, M + 14)
        v.setSpacing(0)

        head = QHBoxLayout()
        head.setSpacing(9)
        head.addWidget(MarkIcon(theme))
        heading = QLabel(copy.CARD_RECOVERED_HEADING if recovered else
                         copy.CARD_QUEUED_HEADING if queued else
                         copy.CARD_NOT_PASTED_HEADING if not_pasted else copy.CARD_HEADING)
        heading.setFont(ui_font(12, 500))
        heading.setStyleSheet(muted)
        head.addWidget(heading, 1)
        self.close_button = CountdownClose(theme, 15.0, on_dismiss)
        head.addWidget(self.close_button)
        v.addLayout(head)
        v.addSpacing(12)

        self.body_label = QLabel(f'<div style="line-height:150%">{html.escape(text)}</div>')
        self.body_label.setTextFormat(Qt.TextFormat.RichText)
        self.body_label.setWordWrap(True)
        self.body_label.setFont(serif_font(16))
        self.body_label.setStyleSheet(f"color:{css(theme.text)};background:transparent;")
        # The transcript scrolls inside the card so ✕ and Copy always stay visible.
        self.body_scroll = QScrollArea()
        self.body_scroll.setWidget(self.body_label)
        self.body_scroll.setWidgetResizable(True)
        self.body_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.body_scroll.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.body_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.body_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.body_scroll.setStyleSheet("QScrollArea{background:transparent;border:none;}")
        self.body_scroll.viewport().setStyleSheet("background:transparent;")
        thumb = css(theme.muted[:3] + (90,))
        self.body_scroll.verticalScrollBar().setStyleSheet(
            f"QScrollBar:vertical{{background:transparent;width:6px;margin:0;}}"
            f"QScrollBar::handle:vertical{{background:{thumb};border-radius:3px;min-height:24px;}}"
            f"QScrollBar::add-line:vertical,QScrollBar::sub-line:vertical{{height:0;}}"
            f"QScrollBar::add-page:vertical,QScrollBar::sub-page:vertical{{background:transparent;}}")
        v.addWidget(self.body_scroll)
        v.addSpacing(14)

        rule = QWidget()
        rule.setFixedHeight(1)
        rule.setStyleSheet(f"background:{css(theme.hairline)};")
        v.addWidget(rule)
        v.addSpacing(11)

        foot = QHBoxLayout()
        foot.setSpacing(7)
        foot.addWidget(PulseDot(theme))
        hint = QLabel(copy.CARD_RECOVERED_HINT if recovered else
                      copy.CARD_QUEUED_HINT if queued else
                      copy.CARD_NOT_PASTED_HINT if not_pasted else copy.CARD_HINT)
        hint.setFont(ui_font(12))
        hint.setStyleSheet(muted)
        foot.addWidget(hint, 1)
        self.copy_button = solid_button(copy.COPY, theme, on_copy, size=12.5)
        foot.addWidget(self.copy_button)
        v.addLayout(foot)
        self._fit_body(max_height)

    def _fit_body(self, max_height: float | None) -> None:
        """Body at its natural height, capped so the whole card is ≤ max_height."""
        natural = self.body_label.heightForWidth(self.BODY_W)
        self.body_scroll.setFixedHeight(natural)
        if max_height is None:
            return
        chrome = self.shape_size()[1] - natural
        self.body_scroll.setFixedHeight(max(24, min(natural, int(max_height - chrome))))

    def shape_size(self) -> tuple[float, float]:
        lay = self.layout()
        total_w = self.W + 2 * M
        h = lay.heightForWidth(total_w) if lay.hasHeightForWidth() else self.sizeHint().height()
        return (self.W, h - 2 * M)

    def enterEvent(self, _e) -> None:
        self.close_button.paused = True

    def leaveEvent(self, _e) -> None:
        self.close_button.paused = False


class DockZone(QWidget):
    """Dashed landing spot shown while dragging; solid terracotta when nearest."""

    def __init__(self, theme: Theme) -> None:
        super().__init__(None)
        make_overlay(self)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.theme = theme
        self.hot = False

    def show_at(self, rect: Rect) -> None:
        self.setGeometry(window_geometry(Rect(rect.x - 3, rect.y - 3, rect.w + 6, rect.h + 6)))
        self.show()
        QTimer.singleShot(0, lambda: _pin(self))

    def set_hot(self, hot: bool) -> None:
        if hot != self.hot:
            self.hot = hot
            self.update()

    def paintEvent(self, _e) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        r = shape_rect(self).adjusted(1, 1, -1, -1)
        rad = min(r.width(), r.height()) / 2
        if self.hot:
            fill = qc(self.theme.accent)
            fill.setAlpha(90)
            pen = QPen(qc(self.theme.accent), 1.5)
        else:
            fill = QColor(26, 24, 20, 46)
            pen = QPen(QColor(250, 247, 242, 190), 1.5, Qt.PenStyle.DashLine)
        p.setPen(pen)
        p.setBrush(fill)
        p.drawRoundedRect(r, rad, rad)


def _contents(view: str) -> str | None:
    """What a view draws inside its shape; None for the bare idle handle."""
    if view == "hover":
        return "mic"
    if view in RECORDING_VIEWS:
        return "controls"
    return None


def _look(view: str, th: Theme) -> tuple[float, ...]:
    """How the pill looks in a view: fill RGBA, border RGBA, shadow (0–1).
    The bar and the hover pill are the widget's red; the recording pill is
    the surface with a hairline and a soft shadow. The bar is flat in every
    view that shows it (idle, and behind a card or toast)."""
    if view in RECORDING_VIEWS:
        return (*th.surface, *th.hairline, 1.0)
    return (*th.accent, *th.accent, 1.0 if view == "hover" else 0.0)


# ── the widget ────────────────────────────────────────────────────────────
class FlowWidget(QWidget):
    """Idle handle, Dictate pill, or recording pill.

    Motion: one progress animation (_anim, 0 → 1) drives every change of
    view or place. Each change starts from what is on screen right now (the
    painted shape, its colours, each content's opacity) and eases to the new
    view, so an interrupted change bends instead of jumping. For a change in
    place the window is resized once, to cover both shapes, and the shape is
    animated inside it (no window resize per frame, which jitters a
    translucent window and its shadow); it shrinks to the final shape once the
    motion settles. Only a move across the screen (a new dock) moves the
    window itself every frame.
    """

    def __init__(self, app: "FlowApp") -> None:
        super().__init__(None)
        make_overlay(self)
        self.setMouseTracking(True)
        self.app = app
        self.view = "idle"
        self.hands_free = False  # recording without holding the key (double-tap)
        self.target_rect: Rect | None = None
        self.dragging = False
        self._hot: str | None = None
        self._level = 0.0           # eased, drawn
        self._level_target = 0.0    # latest from the mic
        self._level_at = time.monotonic()
        self._t0 = time.monotonic()
        self._press: QPointF | None = None
        self._press_origin = QPoint()
        # What is painted: the shape (window coordinates), its look while it
        # changes (None = the view's own look) and each content's opacity.
        self._shape = QRectF()
        self._painted_global = QRectF()
        self._look_now_: tuple[float, ...] | None = None
        self._shown_view = "idle"  # the view whose look is on screen when settled
        self._content = {"mic": 0.0, "controls": 0.0, "ring": 0.0}
        self._controls_view = "recording"  # dots style, kept while they fade out
        # The motion in progress: from → to (global shape rects, looks, opacities).
        self._from = self._to = QRectF()
        self._from_look: tuple[float, ...] = ()
        self._to_look: tuple[float, ...] = ()
        self._content_from = dict(self._content)
        self._want: frozenset[str] = frozenset()
        self._fly = False
        self._anim = QVariantAnimation(self)
        self._anim.setStartValue(0.0)
        self._anim.setEndValue(1.0)
        self._anim.setDuration(MORPH_MS)
        self._anim.valueChanged.connect(self._on_progress)  # linear; eased per channel
        self._anim.finished.connect(self._settle)
        self._fade = QPropertyAnimation(self, b"windowOpacity", self)  # (re)appearing
        self._fade.setDuration(POPUP_IN_MS)
        self._fade.setEasingCurve(EASE)
        # Runs only while the waveform or shimmer animates (the morph repaints
        # itself), so the always-on process doesn't wake 60×/s when idle.
        self._frames = QTimer(self)
        self._frames.setTimerType(Qt.TimerType.PreciseTimer)
        self._frames.timeout.connect(self._on_frame)
        add_shadow(self, app.theme)
        self.sync_shadow()

    # state + geometry
    @property
    def vertical(self) -> bool:
        return self.app.position != "bottom"

    def set_view(self, view: str, hot: str | None = None) -> None:
        self.view = view
        self._hot = hot
        if view in RECORDING_VIEWS:
            self._controls_view = view
        self._begin(self.target_rect, animate=True)  # restyle in place; move_to follows
        self._sync_frames()
        self.update()

    def set_hands_free(self, on: bool) -> None:
        if on != self.hands_free:
            self.hands_free = on
            self._begin(self.target_rect, animate=True)  # the ring fades in / out
            self._sync_frames()
            self.update()

    def _ring_on(self) -> bool:
        return self.hands_free and self.view in HANDS_FREE_VIEWS

    def _wanted(self) -> frozenset[str]:
        """The contents the current view shows when settled."""
        want = {_contents(self.view)} - {None}
        if self._ring_on():
            want.add("ring")
        return frozenset(want)

    @property
    def reveal(self) -> float:
        """Opacity of the current view's contents (1 = fully grown in)."""
        kind = _contents(self.view)
        return 1.0 if kind is None else self._content[kind]

    @reveal.setter
    def reveal(self, value: float) -> None:
        kind = _contents(self.view)
        if kind is not None:
            self._content[kind] = value
            self.update()

    def sync_shadow(self) -> None:
        # The idle bar is flat (user decision 2026-10-01); the larger pills
        # keep their soft shadow so they lift off the content beneath. The
        # shadow fades with the morph instead of popping on or off.
        eff = self.graphicsEffect()
        if not isinstance(eff, QGraphicsDropShadowEffect):
            return
        s = self._look_now()[8]
        col = qc(self.app.theme.shadow)
        col.setAlpha(round(col.alpha() * s))
        eff.setColor(col)
        eff.setEnabled(s > 0.001 or self._look_target()[8] > 0)

    def _sync_frames(self) -> None:
        want = self.isVisible() and (self.view in ANIMATED_VIEWS or self._ring_on())
        if want and not self._frames.isActive():
            self._frames.start(FRAME_MS)
        elif not want and self._frames.isActive():
            self._frames.stop()

    def showEvent(self, _e) -> None:
        self._sync_frames()

    def hideEvent(self, _e) -> None:
        self._fade.stop()
        self._sync_frames()
        self.app.cancel_drag()  # a hidden widget never gets its mouse release

    def set_level(self, rms: float) -> None:
        # Only the target: the drawn level eases toward it every frame.
        self._advance_level()
        self._level_target = level_from_rms(rms)

    def _advance_level(self, now: float | None = None) -> None:
        now = time.monotonic() if now is None else now
        dt = min(0.1, now - self._level_at)    # a stalled frame doesn't jump
        self._level_at = now
        self._level = ease_level(self._level, self._level_target, dt)

    def move_to(self, rect: Rect, animate: bool) -> None:
        self.target_rect = rect
        self._begin(rect, animate)

    def show_pinned(self) -> None:
        """Show (fading in) if hidden."""
        if not self.isVisible():
            self.finish_motion()
            self.setWindowOpacity(0.0)
            self.show()
            QTimer.singleShot(0, lambda: _pin(self))
            self._fade.stop()
            self._fade.setStartValue(0.0)
            self._fade.setEndValue(1.0)
            self._fade.start()

    # motion
    def _look_target(self) -> tuple[float, ...]:
        return _look(self.view, self.app.theme)

    def _look_now(self) -> tuple[float, ...]:
        """The look on screen now: mid-motion the blend, else the settled view's
        (set_view has already changed self.view when a motion starts)."""
        if self._look_now_ is not None:
            return self._look_now_
        return _look(self._shown_view, self.app.theme)

    @staticmethod
    def _shape_for(rect: Rect) -> QRectF:
        """The shape's global rect for a widget rect, on whole points (as the
        window is placed), so a settled shape lines up with the pixel grid."""
        return QRectF(window_geometry(rect)).adjusted(M, M, -M, -M)

    def shape_global(self) -> QRectF:
        """The shape as painted right now, in global coordinates."""
        local = self._shape if not self._shape.isEmpty() else shape_rect(self)
        return local.translated(QPointF(self.geometry().topLeft()))

    def _set_window(self, g: QRectF) -> None:
        """Place the window around global rect g (+ the shadow margin)."""
        x0, y0 = math.floor(g.left() + 1e-6), math.floor(g.top() + 1e-6)
        x1, y1 = math.ceil(g.right() - 1e-6), math.ceil(g.bottom() - 1e-6)
        geo = QRect(x0 - M, y0 - M, x1 - x0 + 2 * M, y1 - y0 + 2 * M)
        if geo != self.geometry():
            self.setGeometry(geo)
            if self.isVisible():
                # Paint at the new origin before the next frame shows, so the
                # shape never draws for a frame at the old offset.
                self._shape = self._shape_local_at(geo)
                self.repaint()

    def _shape_local_at(self, geo: QRect) -> QRectF:
        """Keep the painted shape where it is on screen when the window moves."""
        if self._shape.isEmpty():
            return QRectF(M, M, geo.width() - 2 * M, geo.height() - 2 * M)
        return self._painted_global.translated(-QPointF(geo.topLeft()))

    def _begin(self, rect: Rect | None, animate: bool) -> None:
        """Start (or retarget) the motion toward `rect` and the current view."""
        want, look = self._wanted(), self._look_target()
        if rect is None:  # never placed yet: nothing on screen to animate
            self._want, self._to_look, self._shown_view = want, look, self.view
            self._content = {k: float(k in want) for k in self._content}
            return
        to = self._shape_for(rect)
        if _running(self._anim):
            if to == self._to and look == self._to_look and want == self._want:
                return  # e.g. the daemon repeating a state: let the motion finish
        elif (to == self.shape_global() and look == self._look_now()
              and all(self._content[k] == float(k in want) for k in self._content)):
            self._to, self._to_look, self._want = to, look, want
            self._shown_view = self.view
            return  # already there
        cur = self.shape_global()
        self._painted_global = cur
        self._from, self._to = cur, to
        self._from_look, self._to_look = self._look_now(), look
        self._content_from, self._want = dict(self._content), want
        self._anim.stop()
        if not (animate and self.isVisible()):
            self._settle()
            return
        grow = to.width() * to.height() >= cur.width() * cur.height()
        self._anim.setDuration(MORPH_MS if grow else COLLAPSE_MS)
        self._fly = not cur.intersects(to)  # a new dock: the window travels
        if not self._fly:
            self._set_window(cur.united(to))
        self._anim.start()
        self._on_progress(0.0)

    def _on_progress(self, value) -> None:
        u = float(value)
        e = ease(u)
        g = lerp_rect(self._from, self._to, e)
        self._painted_global = g
        if self._fly:
            self._set_window(g)
        self._shape = g.translated(-QPointF(self.geometry().topLeft()))
        self._look_now_ = tuple(lerp(a, b, e) for a, b in zip(self._from_look, self._to_look))
        # Contents: the old ones fade and shrink away in the first half; the
        # new ones fade and grow in (after a beat, if something is leaving).
        leaving = any(self._content_from[k] > 0.05 for k in ("mic", "controls")
                      if k not in self._want)
        for k, a0 in self._content_from.items():
            if k in self._want:
                d = CONTENT_IN_DELAY if leaving and k != "ring" else 0.0
                self._content[k] = a0 + (1.0 - a0) * ease((u - d) / (1.0 - d))
            else:
                self._content[k] = a0 * (1.0 - ease(u / CONTENT_OUT))
        self.sync_shadow()
        self.update()

    def _settle(self) -> None:
        """End of a motion: everything exactly at the target."""
        self._fly = False
        self._look_now_ = None
        self._shown_view = self.view
        self._content = {k: float(k in self._want) for k in self._content}
        if not self._to.isEmpty():
            self._painted_global = self._to
            self._set_window(self._to)
            self._shape = self._to.translated(-QPointF(self.geometry().topLeft()))
        self.sync_shadow()
        self.update()

    def finish_motion(self) -> None:
        """Jump to the end of any motion in progress (drag start, tests)."""
        if _running(self._anim):
            self._anim.stop()
            self._settle()

    def _grow(self, alpha: float) -> float:
        """Scale for contents growing in (or shrinking away): 60% → 100%."""
        return 0.6 + 0.4 * alpha

    def _on_frame(self) -> None:
        if self.view in RECORDING_VIEWS:
            self._advance_level()
            self.update()

    # hit testing (window coordinates)
    def _final_shape(self) -> QRectF:
        """Shape rect at the end of the morph, so hit targets don't shift mid-animation."""
        t = self.target_rect
        if t is None:
            return shape_rect(self)
        return self._shape_for(t).translated(-QPointF(self.geometry().topLeft()))

    def _button_centers(self, r: QRectF) -> tuple[QPointF, QPointF]:
        c = r.center()
        inset = min(r.width(), r.height()) / 2  # concentric with the pill's round ends
        if self.vertical:
            return QPointF(c.x(), r.top() + inset), QPointF(c.x(), r.bottom() - inset)
        return QPointF(r.left() + inset, c.y()), QPointF(r.right() - inset, c.y())

    def hit(self, pos: QPointF) -> str | None:
        r = self._final_shape()
        if self.view == "hover":
            return "dictate" if r.contains(pos) else None
        if self.view in ("recording", "silent"):
            x, ok = self._button_centers(r)
            if math.hypot(pos.x() - x.x(), pos.y() - x.y()) <= 11 * S:
                return "x"
            if math.hypot(pos.x() - ok.x(), pos.y() - ok.y()) <= 11 * S:
                return "ok"
        if self.view == "processing":
            # The pill still shows ✕ while the take is transcribed: it must
            # cancel (the daemon then discards the result), not be a dead
            # button that lets the text paste anyway.
            x, _ok = self._button_centers(r)
            if math.hypot(pos.x() - x.x(), pos.y() - x.y()) <= 11 * S:
                return "x"
        return None

    # painting
    def paintEvent(self, _e) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        th = self.app.theme
        r = self._shape if not self._shape.isEmpty() else shape_rect(self)
        look = self._look_now()
        fill = QColor(*(round(c) for c in look[0:4]))
        border = QColor(*(round(c) for c in look[4:8]))
        self._pill(p, r, fill, border)
        mic, controls = self._content["mic"], self._content["controls"]
        if mic > 0.004:
            self._paint_mic(p, r, mic)
        if controls > 0.004:
            self._paint_controls(p, r, th, controls)

    def _pill(self, p: QPainter, r: QRectF, fill: QColor, border: QColor) -> None:
        # Fully rounded in every view (the idle bar's 4 pt × scale corners are
        # within a hair of half its width), so a morph never squares off.
        rad = min(r.width(), r.height()) / 2
        p.setPen(QPen(border, 1))
        p.setBrush(fill)
        p.drawRoundedRect(r.adjusted(0.5, 0.5, -0.5, -0.5), rad, rad)

    @staticmethod
    def _dictate_colors(th: Theme) -> tuple[QColor, QColor]:
        """(pill fill, mic colour). Always red while hovered: the red tooltip
        (option C) shows for the whole hover, including when the pointer is in
        the window's transparent margin rather than on the pill."""
        return qc(th.accent), QColor(250, 247, 242)

    def _paint_mic(self, p: QPainter, r: QRectF, alpha: float) -> None:
        _fill, icon = self._dictate_colors(self.app.theme)
        p.save()
        p.setOpacity(alpha)
        p.translate(r.center())
        k = 20 * S / 24 * self._grow(alpha)  # 24-unit glyph (as in the mockup SVG) → 20 pt × scale
        p.scale(k, k)
        p.translate(-12, -12)
        # "B · Solid mic" (user pick 2026-10-01): filled capsule, stroked stand + stem
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(icon)
        p.drawRoundedRect(QRectF(8, 2.5, 8, 13), 4, 4)
        pen = QPen(icon, 2.2)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        p.setPen(pen)
        p.setBrush(Qt.BrushStyle.NoBrush)
        arc = QPainterPath(QPointF(4.5, 11))
        arc.arcTo(QRectF(4.5, 3.5, 15, 15), 180, 180)  # radius 7.5, bottom half
        p.drawPath(arc)
        p.drawLine(QPointF(12, 18.5), QPointF(12, 21.5))
        p.restore()

    def _paint_controls(self, p: QPainter, r: QRectF, th: Theme, alpha: float) -> None:
        p.save()
        x, ok = self._button_centers(r)
        p.setOpacity(alpha)
        g = S * self._grow(alpha)  # buttons grow in with the morph
        # ✕ cancel
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(qc(th.secondary_bg))
        p.drawEllipse(x, 10 * g, 10 * g)
        pen = QPen(qc(th.secondary_text), 1.6 * g)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        p.setPen(pen)
        p.drawLine(x + QPointF(-3.5, -3.5) * g, x + QPointF(3.5, 3.5) * g)
        p.drawLine(x + QPointF(-3.5, 3.5) * g, x + QPointF(3.5, -3.5) * g)
        # ✓ confirm
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(qc(th.accent))
        p.drawEllipse(ok, 10 * g, 10 * g)
        pen = QPen(QColor(250, 247, 242), 1.8 * g)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        p.setPen(pen)
        p.setBrush(Qt.BrushStyle.NoBrush)
        tick = QPainterPath(ok + QPointF(-4, 0) * g)
        tick.lineTo(ok + QPointF(-1, 3) * g)
        tick.lineTo(ok + QPointF(4, -3) * g)
        p.drawPath(tick)
        # waveform: 7 dots, 2.5 thick, 3 apart (× scale)
        t = time.monotonic() - self._t0
        n = len(DOT_SHAPE)
        thick, pitch = 2.5 * S, 5.5 * S
        span = n * thick + (n - 1) * (pitch - thick)
        c = r.center()
        p.setPen(Qt.PenStyle.NoPen)
        style = self._controls_view
        for i, shape in enumerate(DOT_SHAPE):
            if style == "recording":
                # A slow, small sway so it reads as alive; the height is the voice.
                sway = 0.94 + 0.06 * math.sin(t * 5 + i * 0.9)
                length = S * (3 + self._level * 13 * shape * sway)
                a = level_alpha(self._level)
            elif style == "silent":
                length, a = 3 * S, 77
            else:  # processing: travelling opacity wave
                length = 3 * S
                a = int(255 * (0.25 + 0.75 * max(0.0, math.sin(t / 0.14 - i * 0.7))))
            col = qc(th.text)
            col.setAlpha(a)
            p.setBrush(col)
            offset = -span / 2 + i * pitch
            if self.vertical:
                dot = QRectF(c.x() - length / 2, c.y() + offset, length, thick)
            else:
                dot = QRectF(c.x() + offset, c.y() - length / 2, thick, length)
            p.drawRoundedRect(dot, thick / 2, thick / 2)
        p.restore()
        ring = self._content["ring"]
        if ring > 0.004:
            self._paint_ring(p, r, th, t, ring)

    def _paint_ring(self, p: QPainter, r: QRectF, th: Theme, t: float,
                    alpha: float = 1.0) -> None:
        """Hands-free marker: a thin accent ring just outside the pill."""
        g = RING_GAP * S
        ring = r.adjusted(-g, -g, g, g)
        rad = min(ring.width(), ring.height()) / 2
        p.save()
        p.setOpacity(alpha * hands_free_breath(t))
        p.setPen(QPen(qc(th.accent), RING_WIDTH * S))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawRoundedRect(ring, rad, rad)
        p.restore()

    # mouse
    def mousePressEvent(self, e) -> None:
        if e.button() != Qt.MouseButton.LeftButton:
            return
        self._press = e.globalPosition()
        self._press_origin = self.pos()
        self.dragging = False

    def mouseMoveEvent(self, e) -> None:
        if self._press is None:
            hot = self.hit(e.position())
            if hot != self._hot:
                self._hot = hot
                self.update()
            return
        d = e.globalPosition() - self._press
        if not self.dragging and math.hypot(d.x(), d.y()) > DRAG_THRESHOLD:
            self.dragging = True
            before = self.pos()
            self.finish_motion()  # the window may have been sized for a morph
            self._press_origin += self.pos() - before
            self.app.begin_drag()
        if self.dragging:
            self.move(self._press_origin.x() + round(d.x()),
                      self._press_origin.y() + round(d.y()))
            self.app.drag_moved(e.globalPosition())

    def mouseReleaseEvent(self, e) -> None:
        if e.button() != Qt.MouseButton.LeftButton or self._press is None:
            return
        dragged = self.dragging
        self._press = None
        self.dragging = False
        if dragged:
            self.app.end_drag(e.globalPosition())
        else:
            self.click(e.position())

    def click(self, pos: QPointF) -> None:
        hit = self.hit(pos)
        if hit == "dictate":
            self.app.send("start")
        elif hit == "x":
            self.app.send("cancel")
        elif hit == "ok":
            self.app.send("confirm")

    def enterEvent(self, _e) -> None:
        if self.view == "idle":
            self.app.set_hover(True)

    def leaveEvent(self, _e) -> None:
        if self.dragging:
            return
        if self._hot is not None:
            self._hot = None
            self.update()
        if self.view == "hover":
            self.app.set_hover(False)

    def contextMenuEvent(self, e) -> None:
        self.app.show_menu(e.globalPos())


# ── controller ────────────────────────────────────────────────────────────
class FlowApp(QObject):
    """Owns the windows, talks to the daemon, applies placement and appearance."""

    message = pyqtSignal(dict)

    def __init__(self, qapp: QApplication) -> None:
        super().__init__()
        self.qapp = qapp
        self.position = "right"
        self.appearance = "paper"
        self.hold_key = "cmd_r"
        self.tone = "smart"      # ticks in the right-click menu
        self.mic = "default"
        self._hidden = False      # "Hide for 1 hour"
        self._unhide_timer = QTimer(self)
        self._unhide_timer.setSingleShot(True)
        self._unhide_timer.timeout.connect(self._unhide)
        self.state = "idle"
        self.text = ""
        self.reason = ""          # error: "" = Retry, "no_audio" = Mic settings
        self.hands_free = False
        # The hands-free hint shows for the first session after launch only.
        self._hint_seen = False
        self._hint_on = False
        self._hint_timer = QTimer(self)
        self._hint_timer.setSingleShot(True)
        self._hint_timer.setInterval(HANDS_FREE_HINT_MS)
        self._hint_timer.timeout.connect(self._end_hint)
        self.theme = resolve(self.appearance, self._system_dark())
        self.widget = FlowWidget(self)
        self.popup: Surface | None = None
        self._popup_key: tuple | None = None
        self._pending_config: dict | None = None  # config that arrived mid-drag
        self.zones: dict[str, DockZone] = {}
        self._screen: Rect | None = None
        self._screens = ScreenTracker(on_change=self._follow_screen)  # displays added/removed/resized
        # OpenFlow is never the active app, so Qt sends no hover events;
        # the relay feeds them from a global mouse monitor (ui/hover_relay.py).
        self._hover = HoverRelay(lambda: [w for w in (self.widget, self.popup) if w is not None])
        if QGuiApplication.platformName() == "cocoa" and not self._hover.install():
            _log.warning("hover relay unavailable; hover only works while OpenFlow is active")
        # Socket callbacks arrive on a background thread; the signal hops to the UI thread.
        self.message.connect(self._on_message)
        self.client = WidgetClient(
            SOCKET_PATH, on_message=self.message.emit,
            on_disconnect=lambda: self.message.emit({"type": "_disconnected"}))
        # Crash recovery: relaunch a daemon that dropped, kill one that
        # stopped answering (supervisor.py). None, RESTARTING or STOPPED.
        self.supervision: str | None = None
        self.restarter = make_restarter()
        self._pinger = None
        if QGuiApplication.platformName() == "cocoa":
            self._pinger = supervisor.Pinger(
                lambda ok: self.message.emit({"type": "_ping", "ok": ok}))
            self._pinger.start()
        retry = QTimer(self)
        retry.timeout.connect(self._try_connect)
        retry.start(1000)
        follow = QTimer(self)
        follow.timeout.connect(self._follow_screen)
        follow.start(FOLLOW_MS)
        try:
            qapp.styleHints().colorSchemeChanged.connect(lambda *_: self.apply_appearance())
        except Exception:
            pass
        self._try_connect()

    # connection
    def _try_connect(self) -> None:
        if self.client.connected:
            return
        if self.client.connect():
            _log.info("connected to daemon")
            self.restarter.connected()
            self._set_supervision(None)
            return
        if supervisor.user_quit():
            _log.info("OpenFlow was quit; widget exiting")
            QApplication.quit()
            return
        status = self.restarter.poll()
        if status == supervisor.QUIT:
            _log.info("daemon answers but its widget socket doesn't; quitting "
                      "(it respawns us)")
            QApplication.quit()
            return
        self._set_supervision(status)

    def _set_supervision(self, status: str | None) -> None:
        """Show "Restarting…" / "OpenFlow stopped · Restart" by the idle
        handle, or clear it once the daemon is back."""
        if status == self.supervision:
            return
        _log.info("supervision: %s", status or "daemon back")
        self.supervision = status
        if status is None:
            self._close_popup()  # the daemon's config + state show the widget again
            return
        self.cancel_drag()
        self.state, self.text, self.reason = "idle", "", ""
        self._set_hands_free(False)
        self.widget.set_view("idle")
        self.relayout()  # a visible widget collapses calmly; a hidden one just appears
        self.widget.show_pinned()

    def restart_daemon(self) -> None:
        """Restart on "OpenFlow stopped"."""
        _log.info("user asked to restart OpenFlow")
        self._set_supervision(self.restarter.restart_now())

    def send(self, action: str, value: str | None = None) -> None:
        msg = {"action": action}
        if value is not None:
            msg["value"] = value
        self.client.send(msg)

    def _on_message(self, m: dict) -> None:
        # Never raise out of a Qt slot: PyQt6 aborts the process.
        try:
            self._dispatch(m)
        except Exception as e:
            log_exception("flow_widget", "widget message handler failed", e)

    def _dispatch(self, m: dict) -> None:
        kind = m.get("type")
        if kind == "_disconnected":
            if supervisor.user_quit():
                _log.info("lost the daemon connection after a quit; exiting")
                QApplication.quit()
                return
            if self.supervision is not None:
                _log.info("lost the daemon connection; restarting it")
                return   # already saying so (we stopped a hung daemon)
            _log.info("lost the daemon connection; hiding and reconnecting")
            self._close_popup()
            self.widget.hide()
        elif kind == "_ping":
            self.restarter.hang.note(m.get("ok"))
            if self.client.connected:
                status = self.restarter.watch()
                if status is not None:
                    self._set_supervision(status)
        elif kind == "exit":
            _log.info("daemon asked the widget to exit")
            QApplication.quit()
        elif kind == "level":
            self.widget.set_level(float(m.get("rms", 0.0)))
        elif kind == "config":
            if self.widget.dragging:
                # don't yank the widget mid-drag; replayed at the drop
                self._pending_config = {**(self._pending_config or {}), **m}
                return
            if self.widget.isVisible() and self._config_unchanged(m):
                return  # e.g. the daemon echoing a drop: keep the 220 ms morph
            self._apply_config(m)
            self.relayout(animate=False)
            self._show_widget()
        elif kind == "state":
            self.state = m.get("state", "idle")
            self.text = m.get("text", "")
            self.reason = m.get("reason", "")
            self._set_hands_free(bool(m.get("hands_free")))
            if self.widget.dragging:
                return  # don't yank the widget mid-drag; end_drag applies it
            self._apply_state_view()
            self.relayout()
            self._show_widget()

    def _config_unchanged(self, m: dict) -> bool:
        pos = m["position"] if m.get("position") in POSITIONS else self.position
        look = m["appearance"] if m.get("appearance") in APPEARANCES else self.appearance
        return (pos, look, m.get("hold_key") or self.hold_key,
                m.get("tone") or self.tone, m.get("mic") or self.mic) == \
            (self.position, self.appearance, self.hold_key, self.tone, self.mic)

    def _apply_config(self, m: dict) -> None:
        if m.get("position") in POSITIONS:
            self.position = m["position"]
        if m.get("appearance") in APPEARANCES:
            self.appearance = m["appearance"]
        self.hold_key = m.get("hold_key") or self.hold_key
        self.tone = m.get("tone") or self.tone
        self.mic = m.get("mic") or self.mic
        self.theme = resolve(self.appearance, self._system_dark())
        add_shadow(self.widget, self.theme)
        self.widget.sync_shadow()

    def _apply_pending(self) -> None:
        """Apply config/state that arrived while a drag was in progress."""
        if self._pending_config is not None:
            self._apply_config(self._pending_config)
            self._pending_config = None
        self._apply_state_view()

    def _apply_state_view(self) -> None:
        self.widget.set_hands_free(self.hands_free)
        if not (self.widget.view == "hover" and self.state == "idle"):
            self.widget.set_view(self.state)

    def _set_hands_free(self, on: bool) -> None:
        self.hands_free = on
        if on and not self._hint_seen and self.state == "recording":
            self._hint_seen = True
            self._hint_on = True
            self._hint_timer.start()
        elif not on or self.state != "recording":
            # Session over, or "Can't hear you" takes the pop-up slot.
            self._hint_on = False
            self._hint_timer.stop()

    def _end_hint(self) -> None:
        self._hint_on = False
        if self.widget.target_rect is not None and not self.widget.dragging:
            self._sync_popup(self.widget.target_rect)

    # placement
    def _system_dark(self) -> bool:
        try:
            return QGuiApplication.styleHints().colorScheme() == Qt.ColorScheme.Dark
        except Exception:
            return False

    def _screen_rect(self) -> Rect:
        """Usable area of the focused window's display (ui/screens.py)."""
        return self._screens.area(self.widget.view)

    def relayout(self, animate: bool = True) -> None:
        screen = self._screen_rect()
        animate = animate and screen == self._screen  # never fly between displays
        self._screen = screen
        rect = widget_rect(self.widget.view, self.position, self._screen)
        self.widget.move_to(rect, animate)
        self._sync_popup(rect, animate)

    def _follow_screen(self) -> None:
        if self.widget.dragging or not self.widget.isVisible():
            return
        if self._screen_rect() != self._screen:
            self.relayout(animate=False)

    def set_hover(self, on: bool) -> None:
        if on and self.state == "idle":
            self.widget.set_view("hover", hot="dictate")
        elif not on and self.widget.view == "hover":
            self.widget.set_view(self.state)
        else:
            return
        self.relayout()

    # pop-ups
    def _close_popup(self) -> None:
        if self.popup is not None:
            self.popup.dismiss()
            self.popup = None
            self._popup_key = None

    def _make_popup(self, max_height: float) -> Surface | None:
        v, th = self.widget.view, self.theme
        if self.supervision == supervisor.RESTARTING:
            return Toast(th, copy.RESTARTING, None)
        if self.supervision == supervisor.STOPPED:
            return Toast(th, copy.STOPPED, copy.RESTART, self.restart_daemon)
        if v == "hover":
            return Tooltip(th, copy.DICTATE, copy.hold_label(self.hold_key))
        if v == "recording" and self._hint_on:
            return Tooltip(th, copy.HANDS_FREE, copy.finish_label(self.hold_key))
        if v == "silent":
            return Toast(th, copy.CANT_HEAR, copy.MIC_SETTINGS, open_mic_settings)
        if v == "cancelled":
            return Toast(th, copy.CANCELLED, copy.UNDO, lambda: self.send("undo"), timer_s=5.0)
        if v == "error" and self.reason == "no_audio":
            # The take was silent end to end: nothing to retry; check the mic.
            return Toast(th, copy.CANT_HEAR, copy.MIC_SETTINGS, open_mic_settings)
        if v == "error" and self.reason == "mic_busy":
            # The mic never opened (CoreAudio stalled): nothing was recorded.
            return Toast(th, copy.MIC_BUSY, None)
        if v == "error" and self.reason == "write_failed":
            # Edit / command: heard you, the model call failed; text untouched.
            return Toast(th, copy.WRITE_ERROR, copy.RETRY, lambda: self.send("retry"))
        if v == "error" and self.reason in ("saved", "offline"):
            # Never lose a word: the take is on disk; Retry, or History later.
            title = copy.OFFLINE_SAVED if self.reason == "offline" else copy.SAVED
            return Toast(th, title, copy.RETRY, lambda: self.send("retry"))
        if v == "error":
            return Toast(th, copy.ERROR, copy.RETRY, lambda: self.send("retry"))
        if v == "card":
            return Card(th, self.text, lambda: self.send("copy"), lambda: self.send("dismiss"),
                        max_height=max_height, not_pasted=self.reason == "not_pasted",
                        queued=self.reason == "queued",
                        recovered=self.reason == "recovered")
        return None

    def _sync_popup(self, anchor: Rect, animate: bool = True) -> None:
        """Rebuild the pop-up for the current view, placed from the widget's
        final rect (never mid-animation) so it can't overlap the widget."""
        screen = self._screen or self._screen_rect()
        max_h = popup_max_height(anchor, screen, self.position)
        key = (self.widget.view, self.text, self.reason, self.theme.name, self.hold_key,
               self.position, max_h, self._hint_on, self.supervision)
        if self.popup is None or key != self._popup_key:
            swapping = self.popup is not None and self.popup.windowOpacity() > 0.0
            self._close_popup()
            popup = self._make_popup(max_h)
            if popup is None:
                return
            if swapping:
                # Fade the old one mostly out before the new one slides in,
                # rather than crossfading two pop-ups' text in one place.
                popup.enter_delay_ms = max(popup.enter_delay_ms, SWAP_DELAY_MS)
            self.popup, self._popup_key = popup, key
        # Unchanged pop-ups are only moved, so timers and hover-pause survive.
        rect = popup_rect(anchor, self.popup.shape_size(), self.position)
        # slide out from the widget: start a little toward it
        slide = {"left": (-SLIDE, 0), "bottom": (0, SLIDE)}.get(self.position, (SLIDE, 0))
        self.popup.show_at(clamp_to_screen(rect, screen, self.position), slide, animate)

    # drag to dock
    def begin_drag(self) -> None:
        self._close_popup()
        screen = self._screen or self._screen_rect()
        for pos in POSITIONS:
            zone = DockZone(self.theme)
            zone.show_at(widget_rect(self.widget.view, pos, screen))
            self.zones[pos] = zone
        self.widget.raise_()

    def drag_moved(self, gpos: QPointF) -> None:
        near = nearest_dock(gpos.x(), gpos.y(), self.widget.view,
                            self._screen or self._screen_rect())
        for pos, zone in self.zones.items():
            zone.set_hot(pos == near)

    def end_drag(self, gpos: QPointF) -> None:
        near = nearest_dock(gpos.x(), gpos.y(), self.widget.view,
                            self._screen or self._screen_rect())
        self._close_zones()
        self._apply_pending()  # before the drop, so the user's dock choice wins
        if near != self.position:
            self.position = near
            self.send("set_position", near)
        self.relayout(animate=True)

    def cancel_drag(self) -> None:
        """Abandon a press/drag that will never get its release (widget hidden)."""
        w = self.widget
        w._press = None
        if not w.dragging and not self.zones:
            return
        w.dragging = False
        self._close_zones()
        self._apply_pending()
        if w.isVisible():
            self.relayout(animate=False)

    def _close_zones(self) -> None:
        for zone in self.zones.values():
            zone.close()
            zone.deleteLater()
        self.zones.clear()

    # widget visibility ("Hide for 1 hour")
    def _show_widget(self) -> None:
        """Show the widget unless it's hidden and there's nothing to show:
        recordings and results still appear while hidden."""
        if self._hidden and self.state == "idle":
            self._close_popup()
            self.widget.hide()
        else:
            self.widget.show_pinned()

    def hide_for(self, ms: int) -> None:
        self._hidden = True
        self._unhide_timer.start(ms)
        self._show_widget()

    def _unhide(self) -> None:
        self._hidden = False
        self._unhide_timer.stop()
        if self.client.connected:
            self.relayout(animate=False)
            self._show_widget()

    # right-click menu (user-approved mockup, 2026-10-01)
    def _style_menu(self, menu: QMenu) -> None:
        th = self.theme
        menu.setWindowFlags(menu.windowFlags() | Qt.WindowType.FramelessWindowHint
                            | Qt.WindowType.NoDropShadowWindowHint)
        menu.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        menu.setStyleSheet(
            f'QMenu{{background:{css(th.surface)};color:{css(th.text)};'
            f'border:1px solid {css(th.hairline)};border-radius:14px;padding:6px;'
            f'font-family:"{FONT_UI}";font-size:14px;}}'
            f'QMenu::item{{padding:7px 28px 7px 8px;border-radius:8px;background:transparent;}}'
            f'QMenu::item:selected{{background:{css(th.text[:3] + (15,))};}}'
            f'QMenu::icon{{padding-left:8px;}}'
            f'QMenu::indicator{{width:0;height:0;}}'
            f'QMenu::separator{{height:1px;background:{css(th.hairline)};margin:5px 8px;}}')

    def _choice_menu(self, parent: QMenu, title: str, icon: str,
                     options: list[tuple[str, str]], current: str, on_pick) -> QMenu:
        """A submenu of choices, the current one ticked in terracotta."""
        sub = QMenu(title, parent)
        self._style_menu(sub)
        sub.setIcon(menu_icon(icon, self.theme.text))
        tick = menu_icon("tick", self.theme.accent)
        blank = menu_icon(None, self.theme.text)
        for value, label in options:
            act = sub.addAction(tick if value == current else blank, label)
            act.setCheckable(True)
            act.setChecked(value == current)
            act.triggered.connect(lambda _=False, v=value: on_pick(v))
        parent.addMenu(sub)
        return sub

    def build_menu(self) -> QMenu:
        menu = QMenu()
        self._style_menu(menu)
        ink = self.theme.text

        def item(icon: str, label: str, fn) -> None:
            menu.addAction(menu_icon(icon, ink), label).triggered.connect(lambda _=False: fn())

        item("clock", copy.MENU_HIDE, lambda: self.hide_for(HIDE_MS))
        item("gear", copy.MENU_SETTINGS, lambda: self.send("open_settings"))
        menu.addSeparator()
        mics = [("default", copy.MENU_MIC_DEFAULT)] + [(n, n) for n in input_devices()]
        self._choice_menu(menu, copy.MENU_MIC, "mic", mics, self.mic,
                          lambda v: self.send("set_mic", v))
        self._choice_menu(menu, copy.MENU_TONE, "tone", list(copy.TONE_LABELS.items()),
                          self.tone, lambda v: self.send("set_tone", v))
        self._choice_menu(menu, copy.MENU_POSITION, "dock", list(copy.POSITION_LABELS.items()),
                          self.position, lambda v: self.choose("position", v))
        self._choice_menu(menu, copy.MENU_APPEARANCE, "palette",
                          list(copy.APPEARANCE_LABELS.items()), self.appearance,
                          lambda v: self.choose("appearance", v))
        menu.addSeparator()
        item("list", copy.MENU_HISTORY, lambda: self.send("open_history"))
        item("paste", copy.MENU_PASTE_LAST, lambda: self.send("paste_last"))
        return menu

    def show_menu(self, gpos: QPoint) -> None:
        self.build_menu().exec(gpos)

    def choose(self, kind: str, value: str) -> None:
        if kind == "appearance" and value in APPEARANCES:
            self.appearance = value
            self.apply_appearance()
            self.send("set_appearance", value)
        elif kind == "position" and value in POSITIONS:
            self.position = value
            self.relayout()
            self.send("set_position", value)

    def apply_appearance(self) -> None:
        self.theme = resolve(self.appearance, self._system_dark())
        add_shadow(self.widget, self.theme)
        self.widget.sync_shadow()
        self.widget.update()
        if self.widget.target_rect is not None:
            self._sync_popup(self.widget.target_rect)


def make_restarter() -> supervisor.Restarter:
    """The widget's supervisor (tests swap in a fake)."""
    return supervisor.Restarter(supervisor.HangWatch())


def _accessory_app() -> None:
    """No Dock icon, and macOS never activates us when a window shows."""
    try:
        from AppKit import NSApplication  # type: ignore
        NSApplication.sharedApplication().setActivationPolicy_(1)
    except Exception as e:
        log_exception("flow_widget", "activation-policy set failed", e)


def main() -> int:
    qapp = QApplication.instance() or QApplication(sys.argv)
    qapp.setQuitOnLastWindowClosed(False)
    _accessory_app()
    load_fonts()
    _log.info("flow widget starting (pid %d)", os.getpid())
    app = FlowApp(qapp)  # noqa: F841 — must live as long as the event loop
    code = qapp.exec()
    _log.info("flow widget exiting (code %d)", code)
    return code


if __name__ == "__main__":
    sys.exit(main())
