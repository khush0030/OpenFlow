"""The "fix that" box (fixword.py): what OpenFlow heard, and what it should
have been. Enter saves, Esc or clicking away closes it.

Its own process, like the edit overlay: it connects to the daemon's socket,
gets {"type": "show", "heard": ...}, answers {"type": "fix", "heard", "term"}
and quits on {"type": "close"} or a hang-up. The daemon does the rest."""
from __future__ import annotations

import os
import sys
from typing import Callable, Optional

from PyQt6.QtCore import QEvent, QObject, QPoint, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QColor, QCursor, QFont, QPainter, QPainterPath
from PyQt6.QtWidgets import (
    QApplication, QGridLayout, QLabel, QLineEdit, QVBoxLayout, QWidget,
)

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from openflow_logger import log_exception
from ui.fonts import load_fonts
from ui.stylesheet import build_stylesheet
from ui.tokens import Color, Font, Radius, Space
from ui.widget_theme import ACCENT
from widget_channel import FIX_BOX_SOCKET_PATH, WidgetClient

WIDTH = 380
MAX_CHARS = 48
HEARD = "Heard"
SHOULD_BE = "Should be"
HINT = "↩ Fix and remember · esc Cancel"
HINT_NOTHING = "Nothing was selected. Type both and I'll remember."


class FixBox(QWidget):
    def __init__(self, heard: str, on_save: Callable[[str, str], None],
                 on_cancel: Callable[[], None]) -> None:
        super().__init__(None)
        self._on_save, self._on_cancel = on_save, on_cancel
        self._was_active = False
        self.setWindowFlags(Qt.WindowType.FramelessWindowHint
                            | Qt.WindowType.WindowStaysOnTopHint)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setFixedWidth(WIDTH)
        self.setWindowTitle("Fix a word")

        outer = QVBoxLayout(self)
        outer.setContentsMargins(Space.LG, Space.LG, Space.LG, Space.LG)
        outer.setSpacing(Space.MD)
        grid = QGridLayout()
        grid.setHorizontalSpacing(Space.MD)
        grid.setVerticalSpacing(Space.SM)
        self.heard = self._row(grid, 0, HEARD, heard)
        self.term = self._row(grid, 1, SHOULD_BE, "")
        accent = "rgb(%d, %d, %d)" % tuple(ACCENT[:3])
        self.term.setStyleSheet(f"QLineEdit:focus {{ border: 2px solid {accent}; }}")
        outer.addLayout(grid)
        self.hint = self._label(HINT if heard else HINT_NOTHING)
        outer.addWidget(self.hint)
        (self.term if heard else self.heard).setFocus()

    def _label(self, text: str) -> QLabel:
        lbl = QLabel(text, self)
        lbl.setFont(QFont(Font.BODY, Font.SIZE_BODY_SM))
        lbl.setStyleSheet(f"color: {Color.INK_MUTED}; background: transparent;")
        return lbl

    def _row(self, grid: QGridLayout, row: int, name: str, text: str) -> QLineEdit:
        box = QLineEdit(text, self)
        box.setMaxLength(MAX_CHARS)
        box.setAccessibleName(name)
        box.returnPressed.connect(self.save)
        grid.addWidget(self._label(name), row, 0)
        grid.addWidget(box, row, 1)
        return box

    def save(self) -> None:
        term = self.term.text().strip()
        if not term:
            self.term.setFocus()
            return
        self._on_save(self.heard.text().strip(), term)

    def place(self) -> None:
        """Near the pointer (the word was just selected there), on screen."""
        self.adjustSize()
        at = QCursor.pos()
        screen = QApplication.screenAt(at) or QApplication.primaryScreen()
        if screen is None:
            return
        g = screen.availableGeometry()
        x = min(max(at.x() - self.width() // 2, g.left() + 8), g.right() - self.width() - 8)
        y = at.y() + 24
        if y + self.height() > g.bottom() - 8:
            y = at.y() - self.height() - 24
        self.move(QPoint(x, max(y, g.top() + 8)))

    def paintEvent(self, _ev) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        path = QPainterPath()
        path.addRoundedRect(0.5, 0.5, self.width() - 1.0, self.height() - 1.0,
                            Radius.XL, Radius.XL)
        p.fillPath(path, QColor(Color.PAPER))
        p.setPen(QColor(Color.PAPER_DEEPER))
        p.drawPath(path)

    def keyPressEvent(self, event) -> None:
        if event.key() == Qt.Key.Key_Escape:
            self._on_cancel()
            return
        super().keyPressEvent(event)

    def changeEvent(self, event) -> None:
        if event.type() == QEvent.Type.ActivationChange:
            if self.isActiveWindow():
                self._was_active = True
            elif self._was_active:
                self._on_cancel()       # clicked away
        super().changeEvent(event)


def bring_forward() -> None:
    """The box is typed into at once, so its process must become the active app."""
    try:
        from AppKit import NSApplication  # type: ignore
        NSApplication.sharedApplication().activateIgnoringOtherApps_(True)
    except Exception as e:
        log_exception("fix_box", "could not come to the front", e)


class FixLink(QObject):
    """The box lives as long as its connection to the daemon."""

    message = pyqtSignal(dict)      # socket thread -> UI thread

    def __init__(self, path: str = FIX_BOX_SOCKET_PATH,
                 quit: Optional[Callable[[], None]] = None,
                 activate: Callable[[], None] = bring_forward) -> None:
        super().__init__()
        self._quit = quit or QApplication.quit
        self._activate = activate
        self._finished = False
        self.box: Optional[FixBox] = None
        self.message.connect(self._on_message)
        self.client = WidgetClient(
            path, on_message=self.message.emit,
            on_disconnect=lambda: self.message.emit({"type": "_disconnected"}))

    def open(self) -> bool:
        return self.client.connect()

    def _on_message(self, msg: dict) -> None:
        kind = msg.get("type")
        if kind == "show" and self.box is None:
            self.box = FixBox(str(msg.get("heard") or ""), self._save, self.finish)
            self.box.place()
            self.box.show()
            self._front()
        elif kind == "focus":
            self._front()
        elif kind in ("close", "exit", "_disconnected"):
            self.finish()

    def _front(self) -> None:
        if self.box is not None:
            self._activate()
            self.box.raise_()
            self.box.activateWindow()

    def _save(self, heard: str, term: str) -> None:
        if self._finished:
            return
        if self.box is not None:
            self.box._was_active = False    # hiding is not clicking away
            self.box.hide()         # gone at once; the daemon's "close" ends us
        self.client.send({"type": "fix", "heard": heard, "term": term})
        QTimer.singleShot(1000, self.finish)

    def finish(self) -> None:
        if self._finished:
            return
        self._finished = True
        if self.box is not None:
            self.box.close()
            self.box = None
        self.client.close()
        self._quit()


def main() -> int:
    app = QApplication.instance() or QApplication(sys.argv)
    load_fonts()
    app.setStyleSheet(build_stylesheet())
    link = FixLink()
    if not link.open():
        print("[fix-box] daemon not reachable — exiting", file=sys.stderr)
        return 1
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
