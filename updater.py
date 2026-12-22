"""Sparkle 2 auto-update, loaded through PyObjC.

The release build embeds Sparkle.framework in OpenFlow.app/Contents/Frameworks
(scripts/embed_sparkle.sh); Info.plist carries SUFeedURL, SUPublicEDKey and
the check schedule (openflow.spec). start() creates an
SPUStandardUpdaterController on the main thread, which then checks the
GitHub Releases appcast on its own schedule. check_for_updates() backs the
menu bar's "Check for Updates…".

Run from source, or when the framework is missing or fails to load, this
logs once and does nothing: OpenFlow runs without auto-update.
"""
from __future__ import annotations

import sys
from pathlib import Path

_controller = None
_error: str | None = None


def framework_path() -> Path | None:
    """Sparkle.framework inside the running bundle, or None from source."""
    if not getattr(sys, "frozen", False):
        return None
    # sys.executable = .../OpenFlow.app/Contents/MacOS/openflow
    fw = Path(sys.executable).resolve().parents[1] / "Frameworks" / "Sparkle.framework"
    return fw if fw.is_dir() else None


def load_controller_class():
    """Load Sparkle.framework and return SPUStandardUpdaterController."""
    fw = framework_path()
    if fw is None:
        raise RuntimeError("Sparkle.framework is not bundled (running from source?)")
    import objc  # type: ignore
    # scan_classes=False: the default wraps every class in the process in a
    # Python object (75k of them, 100+ MB that never comes back).
    objc.loadBundle("Sparkle", bundle_path=str(fw), module_globals={}, scan_classes=False)
    cls = objc.lookUpClass("SPUStandardUpdaterController")
    return cls


def start() -> bool:
    """Create the updater controller (main thread). True when Sparkle runs."""
    global _controller, _error
    if _controller is not None:
        return True
    try:
        cls = load_controller_class()
        _controller = cls.alloc().initWithStartingUpdater_updaterDelegate_userDriverDelegate_(
            True, None, None)
        if _controller is None:
            raise RuntimeError("SPUStandardUpdaterController init returned nil")
        print("[updater] Sparkle started", flush=True)
        return True
    except Exception as e:
        _error = str(e)
        _controller = None
        print(f"[updater] auto-update off: {e}", flush=True)
        return False


def available() -> bool:
    return _controller is not None


def check_for_updates() -> bool:
    """User-initiated check (Sparkle shows its own window). False when
    Sparkle isn't running."""
    if _controller is None:
        return False
    _controller.checkForUpdates_(None)
    return True


def unavailable_reason() -> str:
    return _error or "Updates are available in the installed OpenFlow app."
