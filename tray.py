"""macOS tray icon via rumps (NSStatusItem + NSMenu).

Subscribes to state.DaemonState for tone/language/recording changes and
hot-swaps the menu bar icon. UI mutations marshalled to main thread via
PyObjC AppHelper.callAfter — required because state.notify() can fire
from worker or hotkey threads.

The previous pystray implementation produced a daemon-healthy process
with no visible menu bar icon (memory obs 6208); rumps is the sanctioned
replacement (RECON §3 Conflict 1).
"""
from __future__ import annotations

import os
import subprocess
import sys
from enum import Enum
from pathlib import Path
from typing import Callable

import rumps

from state import DaemonState, RecordingState, ToneMode, LanguageMode
from ui.icons import tray_icon_is_template, tray_icon_resolved_path


# Backwards-compat shim — daemon.py still imports Status from this module.
# Menu bar › Models ([local] mode).
_MODEL_LABEL = {
    "cloud": "Cloud",
    "fallback": "Cloud, local backup",
    "local": "Local only (offline)",
}


class Status(str, Enum):
    IDLE = "idle"
    RECORDING = "recording"
    PROCESSING = "processing"


_STATUS_FROM_RECORDING = {
    RecordingState.IDLE:       "idle",
    RecordingState.RECORDING:  "recording",
    RecordingState.PROCESSING: "processing",
}

# Human labels for menu rendering.
_TONE_LABEL = {
    ToneMode.RAW:          "Raw",
    ToneMode.VERBATIM:     "Verbatim",
    ToneMode.SMART:        "Smart",
    ToneMode.CASUAL:       "Casual",
    ToneMode.PROFESSIONAL: "Professional",
    ToneMode.BULLETS:      "Bullet points",
    ToneMode.EMAIL:        "Email",
    ToneMode.SLACK:        "Slack",
}

_LANG_LABEL = {
    LanguageMode.AUTO:     "Auto",
    LanguageMode.EN:       "English",
    LanguageMode.HI:       "हिन्दी · Hindi",
    LanguageMode.HI_ROMAN: "Hindi (Roman)",
    LanguageMode.HINGLISH: "Hinglish",
    LanguageMode.HI_TO_EN: "Hindi → English",
    LanguageMode.EN_TO_HI: "English → Hindi",
}


def _call_on_main(fn: Callable[[], None]) -> None:
    """Marshal a UI mutation onto the main thread."""
    try:
        from PyObjCTools import AppHelper  # type: ignore
        AppHelper.callAfter(fn)
    except Exception:
        # Fallback: best-effort direct call.
        try:
            fn()
        except Exception as e:
            print(f"[tray] main-thread dispatch failed: {e}", flush=True)


class OpenFlowTray(rumps.App):
    """Tray app. Single instance owned by the daemon.

    Caller must invoke run_blocking() from the main thread (Cocoa
    requirement). All callbacks marshal back via AppHelper.callAfter.
    """

    def __init__(self, daemon) -> None:
        super().__init__(
            "OpenFlow",
            icon=str(tray_icon_resolved_path("idle")),
            template=tray_icon_is_template("idle"),
            quit_button=None,
        )
        self.daemon = daemon
        self.state: DaemonState = daemon.state
        self._tone_items: dict[ToneMode, rumps.MenuItem] = {}
        self._lang_items: dict[LanguageMode, rumps.MenuItem] = {}
        self._model_items: dict[str, rumps.MenuItem] = {}
        self._build_menu()
        self.state.subscribe(self._on_state_change)
        _install_reopen_handler()
        # Settings › General › Show in Dock: OpenFlow is a Dock app while it
        # runs, and quitting it there (or ⌘Q, or the menu) closes everything.
        self.set_dock(show_in_dock(getattr(daemon, "cfg", {}) or {}))
        rumps.events.before_quit.register(self._before_quit)
        # Sparkle auto-update (release builds only; logs and carries on
        # without it from source or if the framework won't load).
        _call_on_main(_start_updater)

    def set_dock(self, show: bool) -> None:
        _call_on_main(lambda: set_dock_icon(show))

    def _before_quit(self) -> None:
        """Any quit (Dock, ⌘Q, menu): stop the daemon and close the widget,
        overlay and OpenFlow window with it. Recorded first, so nothing
        (the widget, the LaunchAgent guard) brings OpenFlow back."""
        try:
            import supervisor
            supervisor.mark_user_quit()
        except Exception as e:
            print(f"[tray] could not record the quit: {e}", flush=True)
        try:
            self.daemon.shutdown()
            quit_ui = getattr(self.daemon, "close_ui", None)
            if quit_ui is not None:
                quit_ui()
        except Exception as e:
            print(f"[tray] quit cleanup failed: {e}", flush=True)
        notify_hub({"quit": True})

    # ── menu construction ────────────────────────────────────
    def _build_menu(self) -> None:
        for tone in ToneMode:
            mi = rumps.MenuItem(_TONE_LABEL[tone], callback=self._make_tone_cb(tone))
            mi.state = 1 if tone == self.state.tone else 0
            self._tone_items[tone] = mi

        for lang in LanguageMode:
            mi = rumps.MenuItem(_LANG_LABEL[lang], callback=self._make_lang_cb(lang))
            mi.state = 1 if lang == self.state.language else 0
            self._lang_items[lang] = mi

        for mode, label in _MODEL_LABEL.items():
            self._model_items[mode] = rumps.MenuItem(label, callback=self._make_models_cb(mode))
        self._tick_models()

        self.menu = [
            rumps.MenuItem("Open OpenFlow", callback=self._open_home),
            ("Tone", list(self._tone_items.values())),
            ("Language", list(self._lang_items.values())),
            ("Models", list(self._model_items.values())),
            None,
            rumps.MenuItem("History…", callback=self._open_history),
            rumps.MenuItem("Dictionary…", callback=self._open_dictionary),
            rumps.MenuItem("Settings…", callback=self._open_settings, key=","),
            rumps.MenuItem("Check for Updates…", callback=self._check_for_updates),
            None,
            rumps.MenuItem("Quit OpenFlow", callback=self._quit, key="q"),
        ]

    def _make_tone_cb(self, tone: ToneMode):
        def _cb(_sender):
            self.daemon.choose_tone(tone)   # applies and saves as the default
        return _cb

    def _make_lang_cb(self, lang: LanguageMode):
        def _cb(_sender):
            self.daemon.choose_language(lang)
        return _cb

    def _make_models_cb(self, mode: str):
        def _cb(_sender):
            self.daemon.choose_models(mode)
            self._tick_models()
        return _cb

    def _tick_models(self) -> None:
        get = getattr(self.daemon, "models_mode", None)
        current = get() if get is not None else "cloud"
        for mode, mi in self._model_items.items():
            mi.state = 1 if mode == current else 0

    def refresh_models(self) -> None:
        _call_on_main(self._tick_models)

    def _quit(self, _sender) -> None:
        try:
            self.daemon.shutdown()
        finally:
            rumps.quit_application()

    # ── the main window (its own process) ────────────────────
    # Each opens a page of the main window: see open_hub.
    def _check_for_updates(self, _sender) -> None:
        try:
            import updater
            if updater.check_for_updates():
                return
            msg = updater.unavailable_reason()
        except Exception as e:
            msg = str(e)
        rumps.alert(title="OpenFlow", message=f"Can't check for updates: {msg}", ok="OK")

    def _open_home(self, _sender) -> None:
        open_hub("home")

    def _open_dictionary(self, _sender) -> None:
        open_hub("dictionary")

    def _open_history(self, _sender) -> None:
        open_hub("history")

    def _open_settings(self, _sender) -> None:
        open_hub("settings")

    # ── state subscription ───────────────────────────────────
    def _on_state_change(self, state: DaemonState) -> None:
        _call_on_main(lambda: self._refresh(state))

    def _refresh(self, state: DaemonState) -> None:
        status = _STATUS_FROM_RECORDING.get(state.recording, "idle")
        try:
            self.template = tray_icon_is_template(status)  # recording's dot is coloured
            self.icon = str(tray_icon_resolved_path(status))
        except Exception as e:
            print(f"[tray] icon swap failed: {e}", flush=True)

        for tone, mi in self._tone_items.items():
            mi.state = 1 if tone == state.tone else 0
        for lang, mi in self._lang_items.items():
            mi.state = 1 if lang == state.language else 0

    # ── daemon-facing API (kept for compat with old TrayApp) ─
    def set_status(self, status: Status) -> None:
        """Compat shim. Prefer mutating daemon.state.recording + notify()."""
        try:
            self.template = tray_icon_is_template(status.value)
            self.icon = str(tray_icon_resolved_path(status.value))
        except Exception:
            pass

    def run_blocking(self) -> None:
        self.run()

    def stop(self) -> None:
        try:
            rumps.quit_application()
        except Exception:
            pass


# module → bundle CLI args mapping. Keep here so the bundle path stays
# explicit (avoids guessing dotted-name conventions inside PyInstaller).
_BUNDLE_SUBCOMMAND = {
    "ui.hub": ["hub"],
}
# Modules that, from source, run through cli.py rather than as a script.
_SOURCE_VIA_CLI = {"ui.hub"}
# From source a hub started with sys.executable shows in the Dock as
# "Python" with Python's icon. When the app is installed, open the hub
# through it instead (see login_item.INSTALLED_APP; OPENFLOW_FROM_SOURCE=1
# keeps the source hub for development).
from login_item import INSTALLED_APP  # noqa: E402


def _start_updater() -> None:
    try:
        import updater
        updater.start()
    except Exception as e:
        print(f"[tray] updater failed to start: {e}", flush=True)


def _spawn_ui_subprocess(module: str, *args: str) -> None:
    """Launch a PyQt6 UI surface as an independent process.

    Avoids dual-NSApp issues with rumps + PyQt6 in the same process.
    Inherits env so the child reads the same config + dictionary file.
    `args` follow the subcommand, e.g. ("ui.hub", "history").
    """
    env = os.environ.copy()
    # Strip LaunchServices per-instance vars — inherited, they make the
    # child's windows invisible (registered under the daemon's instance).
    for _k in ("__CFBundleIdentifier", "LaunchInstanceID",
               "XPC_SERVICE_NAME", "XPC_FLAGS"):
        env.pop(_k, None)
    frozen = getattr(sys, "frozen", False)
    use_installed = (not frozen and module in _BUNDLE_SUBCOMMAND
                     and not os.environ.get("OPENFLOW_FROM_SOURCE")
                     and INSTALLED_APP.is_dir())
    if frozen or use_installed:
        # PyInstaller bundle: route through LaunchServices — a directly
        # exec'd child of this daemon never gets its windows onscreen.
        sub = _BUNDLE_SUBCOMMAND.get(module)
        if not sub:
            print(f"[tray] no bundle subcommand for {module}", flush=True)
            return
        app_path = (str(Path(sys.executable).resolve().parents[2]) if frozen
                    else str(INSTALLED_APP))
        cmd = ["/usr/bin/open", "-n", "-a", app_path, "--args", *sub, *args]
        cwd = None
    else:
        repo_root = Path(__file__).resolve().parent
        if module in _SOURCE_VIA_CLI:
            cmd = [sys.executable, str(repo_root / "cli.py"), *_BUNDLE_SUBCOMMAND[module], *args]
        else:
            script = repo_root / (module.replace(".", "/") + ".py")
            cmd = [sys.executable, str(script), *args]
        cwd = str(repo_root)
    try:
        subprocess.Popen(cmd, env=env, cwd=cwd)
    except Exception as e:
        print(f"[tray] spawn {module} failed: {e}", flush=True)
        rumps.alert(title="OpenFlow", message=f"Could not open {module}: {e}", ok="OK")


_reopen_installed = False


# ── Dock presence ─────────────────────────────────────────────────────────
HUB_SOCK = Path(os.path.expanduser("~/.openflow")) / "hub.sock"


def show_in_dock(cfg: dict) -> bool:
    """[hub] show_in_dock (default on)."""
    return bool((cfg.get("hub") or {}).get("show_in_dock", True))


def set_dock_icon(show: bool, app=None) -> bool:
    """Regular activation policy (Dock icon, ⌘-Tab, Quit from the Dock) or
    accessory (menu bar only). The bundle is LSUIElement, so this is the
    only thing that puts the daemon in the Dock. Main thread only."""
    try:
        from AppKit import (NSApplication, NSApplicationActivationPolicyAccessory,  # type: ignore
                            NSApplicationActivationPolicyRegular)
        app = app or NSApplication.sharedApplication()
        app.setActivationPolicy_(NSApplicationActivationPolicyRegular if show
                                 else NSApplicationActivationPolicyAccessory)
        if show:
            _install_main_menu(app)
        return True
    except Exception as e:
        print(f"[tray] dock icon {'on' if show else 'off'} failed: {e}", flush=True)
        return False


def _install_main_menu(app) -> None:
    """A Dock app shows its menu in the menu bar when active; give it the
    app menu with Quit (⌘Q) so the standard quit works."""
    menu = app.mainMenu()
    if menu is not None and menu.numberOfItems() > 0:
        return
    from AppKit import NSMenu, NSMenuItem  # type: ignore
    main = NSMenu.alloc().init()
    app_item = NSMenuItem.alloc().init()
    main.addItem_(app_item)
    app_menu = NSMenu.alloc().initWithTitle_("OpenFlow")
    app_menu.addItemWithTitle_action_keyEquivalent_("Quit OpenFlow", "terminate:", "q")
    app_item.setSubmenu_(app_menu)
    app.setMainMenu_(main)


def notify_hub(msg: dict, sock_path: Path | None = None, timeout: float = 0.5) -> bool:
    """Send one JSON line to a running OpenFlow window (hub.sock):
    {"quit": true}, {"raise": true} or {"show": page}. False when no
    window process is listening."""
    import json
    import socket
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(timeout)
            s.connect(str(sock_path or HUB_SOCK))
            s.sendall((json.dumps(msg) + "\n").encode())
        return True
    except OSError:
        return False


def open_hub(page: str) -> None:
    """Show `page` in the main window. A running hub (shown or hidden) gets
    {"show": page} over hub.sock, which is instant; only when none answers
    is a new one launched (`open -n -a OpenFlow.app --args hub <page>`,
    ~0.7–1.2 s even when it just hands the page to a running hub)."""
    if not notify_hub({"show": page}):
        _spawn_ui_subprocess("ui.hub", page)


def _on_reopen() -> None:
    """Finder / Spotlight / Dock opened OpenFlow while it runs: bring the
    window forward on its current page, or open it on Home."""
    try:
        if not notify_hub({"raise": True}):
            _spawn_ui_subprocess("ui.hub", "home")
    except Exception as e:
        print(f"[tray] reopen failed: {e}", flush=True)


def _install_reopen_handler() -> None:
    """Teach rumps' NSApplication delegate `applicationShouldHandleReopen:
    hasVisibleWindows:`. rumps doesn't expose it, so add it to its delegate
    class (rumps.rumps.NSApp) with a PyObjC category, once per process."""
    global _reopen_installed
    if _reopen_installed:
        return
    try:
        import objc  # type: ignore
        from rumps.rumps import NSApp as _RumpsDelegate

        class NSApp(objc.Category(_RumpsDelegate)):  # noqa: F811  (category name = class name)
            @objc.typedSelector(b"Z@:@Z")
            def applicationShouldHandleReopen_hasVisibleWindows_(self, _app, _visible):
                _on_reopen()
                return False  # handled; nothing for AppKit to do

        _reopen_installed = True
    except Exception as e:
        print(f"[tray] reopen handler not installed: {e}", flush=True)


# Backwards-compat alias: daemon.py imports TrayApp.
TrayApp = OpenFlowTray
