"""updater: from source Sparkle is off and nothing breaks."""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import updater


def test_from_source_sparkle_is_off(monkeypatch):
    monkeypatch.delattr(sys, "frozen", raising=False)
    monkeypatch.setattr(updater, "_controller", None)
    assert updater.framework_path() is None
    assert updater.start() is False
    assert not updater.available()
    assert updater.check_for_updates() is False
    assert "source" in updater.unavailable_reason()


def test_frozen_without_framework_is_off(monkeypatch, tmp_path):
    exe = tmp_path / "OpenFlow.app" / "Contents" / "MacOS" / "openflow"
    exe.parent.mkdir(parents=True)
    exe.write_text("")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(exe))
    monkeypatch.setattr(updater, "_controller", None)
    assert updater.framework_path() is None
    assert updater.start() is False
