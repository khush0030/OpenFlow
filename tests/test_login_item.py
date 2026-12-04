"""Launch at login: the LaunchAgent plist (spec §5.6, §6.5).
Uses tmp paths only; launchctl is never run (a fake runner records calls)."""
from __future__ import annotations

import os
import plistlib
import sys
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest

import login_item


@pytest.fixture
def plist(tmp_path):
    return tmp_path / "LaunchAgents" / "com.khushbuilds.openflow.plist"


def test_default_path_is_the_install_script_one():
    assert login_item.LABEL == "com.khushbuilds.openflow"
    assert login_item._HOME_LAUNCH_AGENTS == Path.home() / "Library/LaunchAgents"
    assert login_item.default_plist_path() == (
        login_item.LAUNCH_AGENTS_DIR / "com.khushbuilds.openflow.plist")


def test_suite_never_points_at_the_real_launch_agents():
    assert login_item.LAUNCH_AGENTS_DIR != login_item._HOME_LAUNCH_AGENTS


def test_frozen_launches_the_running_bundle_through_open(monkeypatch):
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable",
                        "/Applications/OpenFlow.app/Contents/MacOS/openflow")
    assert login_item.program_arguments() == [
        "/usr/bin/open", "-a", "/Applications/OpenFlow.app"]


def test_dev_launches_the_installed_app_when_there_is_one(monkeypatch, tmp_path):
    # From source the daemon showed in the Dock as "Python"; quitting that
    # killed the menu bar app and the widget. The installed app is a menu
    # bar-only app with OpenFlow's name.
    app = tmp_path / "OpenFlow.app"
    app.mkdir()
    monkeypatch.delattr(sys, "frozen", raising=False)
    monkeypatch.setattr(login_item, "INSTALLED_APP", app)
    monkeypatch.delenv("OPENFLOW_FROM_SOURCE", raising=False)
    assert login_item.program_arguments() == ["/usr/bin/open", "-a", str(app)]


def test_dev_can_force_the_repo(monkeypatch, tmp_path):
    app = tmp_path / "OpenFlow.app"
    app.mkdir()
    monkeypatch.delattr(sys, "frozen", raising=False)
    monkeypatch.setattr(login_item, "INSTALLED_APP", app)
    monkeypatch.setenv("OPENFLOW_FROM_SOURCE", "1")
    assert login_item.program_arguments()[0] == sys.executable


def test_dev_launches_the_repo(monkeypatch, tmp_path):
    monkeypatch.delattr(sys, "frozen", raising=False)
    monkeypatch.setattr(login_item, "INSTALLED_APP", tmp_path / "missing.app")
    args = login_item.program_arguments()
    assert args[0] == sys.executable
    assert args[1].endswith("openflow.py") and Path(args[1]).exists()


def test_enable_writes_the_install_script_plist(plist, tmp_path):
    assert not login_item.is_enabled(plist)
    login_item.enable(plist, program=["/usr/bin/open", "-a", "/Applications/OpenFlow.app"],
                      log_dir=tmp_path / "logs")
    with open(plist, "rb") as f:
        data = plistlib.load(f)
    assert data == {
        "Label": "com.khushbuilds.openflow",
        "ProgramArguments": ["/usr/bin/open", "-a", "/Applications/OpenFlow.app"],
        "RunAtLoad": True,
        "KeepAlive": False,
        "StandardOutPath": str(tmp_path / "logs" / "launchd.out.log"),
        "StandardErrorPath": str(tmp_path / "logs" / "launchd.err.log"),
    }
    assert login_item.is_enabled(plist)
    # The guard is written next to it; no temp file is left.
    assert sorted(p.name for p in plist.parent.iterdir()) == [
        "com.khushbuilds.openflow.guard.plist", plist.name]


def test_enable_dev_sets_working_directory(plist, monkeypatch, tmp_path):
    monkeypatch.delattr(sys, "frozen", raising=False)
    monkeypatch.setattr(login_item, "INSTALLED_APP", tmp_path / "missing.app")
    login_item.enable(plist)
    with open(plist, "rb") as f:
        data = plistlib.load(f)
    assert data["WorkingDirectory"] == str(Path(login_item.__file__).resolve().parent)


def test_disable_removes_it(plist):
    login_item.enable(plist, program=["/bin/true"])
    assert login_item.disable(plist) is True
    assert not plist.exists() and not login_item.is_enabled(plist)
    assert login_item.disable(plist) is False      # already off


def test_foreign_or_corrupt_plist_is_not_enabled(plist):
    plist.parent.mkdir(parents=True)
    plist.write_bytes(b"not a plist")
    assert login_item.is_enabled(plist) is False
    with open(plist, "wb") as f:
        plistlib.dump({"Label": "something.else"}, f)
    assert login_item.is_enabled(plist) is False


def test_enable_and_disable_never_run_launchctl(plist, monkeypatch):
    monkeypatch.setattr(login_item.subprocess, "run",
                        lambda *a, **k: pytest.fail("launchctl must not run"))
    login_item.enable(plist, program=["/bin/true"])
    login_item.disable(plist)


def test_load_and_unload_call_launchctl_only_when_asked(plist):
    calls = []

    def runner(cmd, **kw):
        calls.append(cmd)

        class R:
            returncode = 0
            stderr = ""
        return R()

    login_item.enable(plist, program=["/bin/true"])
    assert login_item.load(plist, runner=runner, uid=501) is True
    assert login_item.unload(runner=runner, uid=501) is True
    assert calls == [
        ["/bin/launchctl", "bootstrap", "gui/501", str(plist)],
        ["/bin/launchctl", "bootout", "gui/501/com.khushbuilds.openflow"],
    ]


def test_load_reports_failure(plist):
    class R:
        returncode = 5
        stderr = "Bootstrap failed: 5: Input/output error"
    assert login_item.load(plist, runner=lambda cmd, **kw: R(), uid=501) is False


# -- Supervision: the guard agent (reliability audit 2026-10-11) -------------

def _guard(plist):
    with open(plist.parent / "com.khushbuilds.openflow.guard.plist", "rb") as f:
        return plistlib.load(f)


def test_enable_writes_the_guard_next_to_it(plist, tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable",
                        "/Applications/OpenFlow.app/Contents/MacOS/openflow")
    login_item.enable(plist, log_dir=tmp_path / "logs")
    g = _guard(plist)
    assert g["Label"] == "com.khushbuilds.openflow.guard"
    assert g["ProgramArguments"][-1] == "supervise"
    assert g["ProgramArguments"][0].endswith("OpenFlow.app/Contents/MacOS/openflow")
    assert g["StartInterval"] == login_item.GUARD_INTERVAL_S
    assert g["RunAtLoad"] is False            # the login agent starts OpenFlow
    assert g["LimitLoadToSessionType"] == "Aqua"
    assert "KeepAlive" not in g
    # The login agent itself is unchanged: `open -a`, not supervised.
    with open(plist, "rb") as f:
        main = plistlib.load(f)
    assert main["KeepAlive"] is False and main["ProgramArguments"][0] == "/usr/bin/open"


def test_guard_runs_the_installed_app_from_source(monkeypatch, tmp_path):
    monkeypatch.delattr(sys, "frozen", raising=False)
    monkeypatch.delenv("OPENFLOW_FROM_SOURCE", raising=False)
    app = tmp_path / "OpenFlow.app"
    app.mkdir()
    monkeypatch.setattr(login_item, "INSTALLED_APP", app)
    assert login_item.guard_program_arguments() == [
        str(app / "Contents/MacOS/openflow"), "supervise"]
    monkeypatch.setattr(login_item, "INSTALLED_APP", tmp_path / "missing.app")
    args = login_item.guard_program_arguments()
    assert args[0] == sys.executable and args[-1] == "supervise"


def test_disable_removes_the_guard_too(plist):
    login_item.enable(plist, program=["/bin/true"])
    assert login_item.guard_installed(plist.parent / "com.khushbuilds.openflow.guard.plist")
    login_item.disable(plist)
    assert list(plist.parent.iterdir()) == []


class _Launchctl:
    def __init__(self, loaded: bool) -> None:
        self.loaded = loaded
        self.calls: list[list[str]] = []

    def __call__(self, cmd, **kw):
        self.calls.append(cmd[1:])
        outer = self

        class R:
            returncode = 0 if (cmd[1] != "print" or outer.loaded) else 113
            stderr = ""
        return R()


def test_refresh_guard_does_nothing_when_login_is_off():
    run = _Launchctl(loaded=False)
    assert login_item.refresh_guard(runner=run, uid=501) is False
    assert run.calls == []
    assert not login_item.guard_plist_path().exists()


def test_refresh_guard_adds_and_loads_a_missing_guard(tmp_path):
    login_item.enable(program=["/bin/true"], log_dir=tmp_path)
    login_item.guard_plist_path().unlink()          # enabled before the guard existed
    run = _Launchctl(loaded=False)
    assert login_item.refresh_guard(runner=run, uid=501, log_dir=tmp_path) is True
    assert login_item.guard_plist_path().exists()
    assert run.calls == [["print", "gui/501/com.khushbuilds.openflow.guard"],
                         ["bootstrap", "gui/501", str(login_item.guard_plist_path())]]


def test_refresh_guard_leaves_a_current_loaded_guard_alone(tmp_path):
    login_item.enable(program=["/bin/true"], log_dir=tmp_path)
    run = _Launchctl(loaded=True)
    assert login_item.refresh_guard(runner=run, uid=501, log_dir=tmp_path) is True
    assert run.calls == [["print", "gui/501/com.khushbuilds.openflow.guard"]]


def test_refresh_guard_reloads_a_changed_guard(tmp_path):
    login_item.enable(program=["/bin/true"], log_dir=tmp_path)
    login_item.guard_plist_path().write_bytes(plistlib.dumps({"Label": "old"}))
    run = _Launchctl(loaded=True)
    assert login_item.refresh_guard(runner=run, uid=501, log_dir=tmp_path) is True
    assert [c[0] for c in run.calls] == ["print", "bootout", "bootstrap"]
    assert _guard(login_item.default_plist_path())["StartInterval"] == login_item.GUARD_INTERVAL_S


def test_migrates_the_pre_release_label(tmp_path):
    d = login_item.LAUNCH_AGENTS_DIR
    d.mkdir(parents=True, exist_ok=True)
    old = d / "com.openflow.dictation.plist"
    old_guard = d / "com.openflow.dictation.guard.plist"
    with open(old, "wb") as f:
        plistlib.dump({"Label": "com.openflow.dictation", "ProgramArguments": ["/bin/true"]}, f)
    with open(old_guard, "wb") as f:
        plistlib.dump({"Label": "com.openflow.dictation.guard"}, f)
    calls = []

    class R:
        returncode = 0
        stderr = ""

    def runner(cmd, **_kw):
        calls.append(cmd[1:])
        return R()

    assert login_item.migrate_legacy(runner, uid=501)
    assert not old.exists() and not old_guard.exists()
    assert login_item.is_enabled()
    assert login_item.guard_installed()
    assert ["bootout", "gui/501/com.openflow.dictation.guard"] in calls
    assert not login_item.migrate_legacy(runner, uid=501)
