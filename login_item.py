"""Launch at login via a per-user LaunchAgent (app-hub spec §5.6, §6.5).

Writes the same ~/Library/LaunchAgents/com.khushbuilds.openflow.plist that
scripts/install_macos.sh does. enable()/disable() only write or remove the
file, which launchd reads at the next login; load()/unload() talk to
launchctl and run only when a caller asks for them (loading a RunAtLoad
agent starts OpenFlow right away).

Next to it, a guard agent (GUARD_LABEL) runs `openflow supervise` every
GUARD_INTERVAL_S: if OpenFlow died or stopped answering, and the user didn't
quit it, it starts it again (supervisor.supervise_once). The login agent
itself can't supervise: it runs `open -a`, which exits at once, so launchd
has nothing to keep alive. The guard is written and removed with the login
agent; refresh_guard() (at daemon start) adds it for users who turned
Open at login on before it existed.

Before the 0.1.0 release the label was com.openflow.dictation (LEGACY_LABEL);
migrate_legacy() (run by refresh_guard) moves those plists to the new label.
"""
from __future__ import annotations

import os
import plistlib
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Callable

# Matches the app's bundle identifier (pyproject.toml [tool.openflow]).
LABEL = "com.khushbuilds.openflow"
LEGACY_LABEL = "com.openflow.dictation"
_LAUNCHCTL = "/bin/launchctl"
_REPO_ROOT = Path(__file__).resolve().parent
_HOME_LAUNCH_AGENTS = Path.home() / "Library" / "LaunchAgents"
LAUNCH_AGENTS_DIR = _HOME_LAUNCH_AGENTS   # tests redirect this (conftest)


GUARD_LABEL = f"{LABEL}.guard"
GUARD_INTERVAL_S = 60


def default_plist_path() -> Path:
    return LAUNCH_AGENTS_DIR / f"{LABEL}.plist"


def guard_plist_path() -> Path:
    return LAUNCH_AGENTS_DIR / f"{GUARD_LABEL}.plist"


def _default_log_dir() -> Path:
    return Path.home() / ".openflow"


# The installed app. Run from source, OpenFlow still starts this when it
# exists: a source daemon is a "Python" app in the Dock (quitting it took
# the menu bar and the widget down) and opens windows as Python too.
# OPENFLOW_FROM_SOURCE=1 keeps everything on the repo for development.
INSTALLED_APP = Path("/Applications/OpenFlow.app")


def use_installed_app() -> bool:
    """From source, should OpenFlow hand off to the installed app?"""
    return (not getattr(sys, "frozen", False)
            and not os.environ.get("OPENFLOW_FROM_SOURCE")
            and INSTALLED_APP.is_dir())


def program_arguments() -> list[str]:
    """How launchd starts OpenFlow. Frozen: `open -a <the running bundle>`,
    as install_macos.sh does: LaunchServices puts the app in the user's
    Aqua session (Cocoa refuses to start outside it). From source: the
    installed app if there is one, else the repo's entry point under the
    current interpreter."""
    if getattr(sys, "frozen", False):
        # sys.executable = .../OpenFlow.app/Contents/MacOS/openflow
        bundle = Path(sys.executable).resolve().parents[2]
        return ["/usr/bin/open", "-a", str(bundle)]
    if use_installed_app():
        return ["/usr/bin/open", "-a", str(INSTALLED_APP)]
    return [sys.executable, str(_REPO_ROOT / "openflow.py")]


def guard_program_arguments() -> list[str]:
    """`openflow supervise` from the same place program_arguments() starts
    OpenFlow. Run directly, not through `open`: it only checks and exits,
    and starts OpenFlow itself through LaunchServices when needed."""
    if getattr(sys, "frozen", False):
        return [str(Path(sys.executable).resolve()), "supervise"]
    if use_installed_app():
        return [str(INSTALLED_APP / "Contents" / "MacOS" / "openflow"), "supervise"]
    return [sys.executable, str(_REPO_ROOT / "openflow.py"), "supervise"]


def build_guard_plist(program: list[str], log_dir: Path) -> dict:
    data = {
        "Label": GUARD_LABEL,
        "ProgramArguments": list(program),
        # Not at load: the login agent starts OpenFlow then.
        "RunAtLoad": False,
        "StartInterval": GUARD_INTERVAL_S,
        "LimitLoadToSessionType": "Aqua",
        "ProcessType": "Background",
        "StandardOutPath": str(log_dir / "launchd.guard.log"),
        "StandardErrorPath": str(log_dir / "launchd.guard.log"),
    }
    if not getattr(sys, "frozen", False) and program and program[0] == sys.executable:
        data["WorkingDirectory"] = str(_REPO_ROOT)
    return data


def build_plist(program: list[str], log_dir: Path) -> dict:
    data = {
        "Label": LABEL,
        "ProgramArguments": list(program),
        "RunAtLoad": True,
        "KeepAlive": False,
        "StandardOutPath": str(log_dir / "launchd.out.log"),
        "StandardErrorPath": str(log_dir / "launchd.err.log"),
    }
    if not getattr(sys, "frozen", False) and program and program[0] == sys.executable:
        data["WorkingDirectory"] = str(_REPO_ROOT)  # .env is read from the CWD
    return data


def _legacy_paths() -> tuple[Path, Path]:
    return (LAUNCH_AGENTS_DIR / f"{LEGACY_LABEL}.plist",
            LAUNCH_AGENTS_DIR / f"{LEGACY_LABEL}.guard.plist")


def migrate_legacy(runner: Callable = subprocess.run, uid: int | None = None) -> bool:
    """Move Open at login from the pre-release label (LEGACY_LABEL) to LABEL:
    write the new plists when the old login agent was ours, then remove the
    old ones and unload the old guard. The old login agent isn't booted out:
    its `open -a` already exited, and launchd drops it at logout. True when
    anything was migrated."""
    old_login, old_guard = _legacy_paths()
    if not old_login.exists() and not old_guard.exists():
        return False
    data = _read_plist(old_login)
    if data is not None and data.get("Label") == LEGACY_LABEL:
        enable()
    for p in (old_login, old_guard):
        try:
            p.unlink()
        except FileNotFoundError:
            pass
    uid = os.getuid() if uid is None else uid
    if _launchctl_ok(["print", f"gui/{uid}/{LEGACY_LABEL}.guard"], runner):
        _launchctl(["bootout", f"gui/{uid}/{LEGACY_LABEL}.guard"], runner, "bootout legacy guard")
    print("[login_item] migrated Open at login to " + LABEL, flush=True)
    return True


def _guard_path_for(path: Path) -> Path:
    return path.parent / f"{GUARD_LABEL}.plist"


def enable(path: Path | None = None, program: list[str] | None = None,
           log_dir: Path | None = None) -> Path:
    """Write the LaunchAgent plist, and the guard's next to it, atomically.
    Returns the login agent's path."""
    path = Path(path or default_plist_path())
    log_dir = Path(log_dir or _default_log_dir())
    _write_plist(path, build_plist(program or program_arguments(), log_dir))
    _write_plist(_guard_path_for(path), build_guard_plist(guard_program_arguments(), log_dir))
    return path


def _write_plist(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{LABEL}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as f:
            plistlib.dump(data, f)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise


def disable(path: Path | None = None) -> bool:
    """Remove the plist and the guard's. True if there was one. (An agent
    launchd already loaded stays loaded until logout; the login agent isn't
    KeepAlive, and a loaded guard does nothing once its plist is gone, see
    guard_installed.)"""
    path = Path(path or default_plist_path())
    for legacy in _legacy_paths():
        try:
            legacy.unlink()
        except FileNotFoundError:
            pass
    try:
        _guard_path_for(path).unlink()
    except FileNotFoundError:
        pass
    try:
        path.unlink()
        return True
    except FileNotFoundError:
        return False


def guard_installed(path: Path | None = None) -> bool:
    """Is the guard's plist in place? `openflow supervise` checks this, so a
    guard launchd still has loaded after Open at login was turned off stops
    acting at once instead of at logout."""
    return Path(path or guard_plist_path()).exists()


def _read_plist(path: Path) -> dict | None:
    try:
        with open(path, "rb") as f:
            data = plistlib.load(f)
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def refresh_guard(runner: Callable = subprocess.run, uid: int | None = None,
                  log_dir: Path | None = None) -> bool:
    """Daemon start: with Open at login on, make sure the guard plist is
    current and loaded (it doesn't run at load, so loading it starts
    nothing). True when it is in place. Off: leaves everything alone."""
    try:
        migrate_legacy(runner, uid)
    except Exception as e:
        print(f"[login_item] legacy migration failed: {e}", flush=True)
    if not is_enabled():
        return False
    path = guard_plist_path()
    want = build_guard_plist(guard_program_arguments(), Path(log_dir or _default_log_dir()))
    changed = _read_plist(path) != want
    if changed:
        _write_plist(path, want)
    uid = os.getuid() if uid is None else uid
    loaded = _launchctl_ok(["print", f"gui/{uid}/{GUARD_LABEL}"], runner)
    if loaded and not changed:
        return True
    if loaded:
        _launchctl(["bootout", f"gui/{uid}/{GUARD_LABEL}"], runner, "bootout guard")
    ok = _launchctl(["bootstrap", f"gui/{uid}", str(path)], runner, "bootstrap guard")
    if ok:
        print(f"[login_item] guard {'updated' if changed else 'loaded'}", flush=True)
    return ok


def _launchctl_ok(args: list[str], runner: Callable) -> bool:
    """Quiet launchctl query: True on exit 0."""
    try:
        r = runner([_LAUNCHCTL, *args], capture_output=True, text=True)
    except Exception:
        return False
    return r.returncode == 0


def is_enabled(path: Path | None = None) -> bool:
    """Is our LaunchAgent plist installed? A corrupt or foreign file is not."""
    try:
        with open(Path(path or default_plist_path()), "rb") as f:
            data = plistlib.load(f)
    except Exception:
        return False
    return isinstance(data, dict) and data.get("Label") == LABEL


def _launchctl(args: list[str], runner: Callable, what: str) -> bool:
    try:
        r = runner([_LAUNCHCTL, *args], capture_output=True, text=True)
    except Exception as e:
        print(f"[login_item] launchctl {what} failed: {e}", flush=True)
        return False
    if r.returncode != 0:
        print(f"[login_item] launchctl {what} exit {r.returncode}: "
              f"{(r.stderr or '').strip()}", flush=True)
        return False
    return True


def load(path: Path | None = None, runner: Callable = subprocess.run,
         uid: int | None = None) -> bool:
    """`launchctl bootstrap gui/<uid> <plist>`: starts OpenFlow now (RunAtLoad)."""
    uid = os.getuid() if uid is None else uid
    plist = str(Path(path or default_plist_path()))
    return _launchctl(["bootstrap", f"gui/{uid}", plist], runner, "bootstrap")


def unload(runner: Callable = subprocess.run, uid: int | None = None) -> bool:
    """`launchctl bootout gui/<uid>/<label>`."""
    uid = os.getuid() if uid is None else uid
    return _launchctl(["bootout", f"gui/{uid}/{LABEL}"], runner, "bootout")
