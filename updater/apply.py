"""Installs a downloaded, verified update.

The running app can't overwrite itself, so it hands over to the platform's
own installer and exits:

Windows (format "windows-setup"):
    GoProAgent-Setup-<v>.exe --update --install --quiet [--resume-agent]
    Setup stops this app, unpacks the new version next to the old one,
    self-tests it, swaps it in (the old one is restored if that fails), and
    starts it with --after-update <v>. No admin rights needed (per-user install).

Linux (format "deb", the /opt/goproagent package):
    pkexec apt-get install <file>.deb   (the system's graphical password dialog)
    then starts /usr/bin/goproagent --after-update <v>, or --update-failed if
    it was cancelled or failed. dpkg replaces the files atomically and keeps
    the old version if the install fails.

Either way the new app checks that it really is version <v> before the update
counts as successful (store.resolve_pending). User data in
~/.signlanguage-agent (recordings, settings, logs) is never touched.
Unverified files are never run: the SHA-256 is checked again right before
the installer starts.
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

from . import net
from .store import DATA_DIR, LOG_FILE, State

logger = logging.getLogger("gopro-agent.updater")

DEB_PREFIX = "/opt/goproagent/"

# Runs detached; the app has already exited when it relaunches it.
# $1 deb file, $2 expected version, $3 log file, $4 "--autostart" or "".
LINUX_HELPER = r'''
deb="$1"; ver="$2"; log="$3"; resume="$4"
echo "$(date '+%F %T') installing $deb" >> "$log"
if pkexec /usr/bin/apt-get install -y "$deb" >> "$log" 2>&1; then
    echo "$(date '+%F %T') apt-get finished" >> "$log"
    exec /usr/bin/goproagent --after-update "$ver" $resume
else
    rc=$?
    echo "$(date '+%F %T') apt-get failed or was cancelled (exit $rc)" >> "$log"
    if [ "$rc" = 126 ] || [ "$rc" = 127 ]; then msg="the password prompt was cancelled."; else msg="the package manager reported an error (see update.log)."; fi
    exec /usr/bin/goproagent --update-failed "$msg"
fi
'''


class InstallError(Exception):
    pass


def install_kind(executable: str | None = None, frozen: bool | None = None) -> str | None:
    """How this copy can be updated: "windows-setup", "deb", or None if it
    can't update itself (running from source or a portable copy)."""
    frozen = getattr(sys, "frozen", False) if frozen is None else frozen
    if not frozen:
        return None
    exe = Path(executable or sys.executable)
    if os.name == "nt":
        import installer

        try:
            exe.resolve().relative_to(installer.install_dir().resolve())
        except ValueError:
            return None
        return "windows-setup"
    if str(exe).startswith(DEB_PREFIX):
        return "deb"
    return None


def why_not_installable(kind: str | None, package: dict | None) -> str | None:
    """None if `package` can be installed here, else a sentence saying why not."""
    if package is None:
        return "There is no installer for this computer in that release."
    if kind is None:
        return ("This copy was not installed with the Setup program or the .deb package "
                "(it runs from source or a portable folder), so it can't update itself. "
                "Download the new version from the website instead.")
    if package.get("format") != kind:
        return f"The release has a {package.get('format')} installer, but this copy needs {kind}."
    if kind == "deb":
        if not shutil.which("pkexec"):
            return "pkexec is not installed, so the update can't ask for your password. Install it with: sudo apt install ./" + package["package"]
        if not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
            return "No graphical session for the password prompt. Install it from a terminal: sudo apt install ./" + package["package"]
    return None


def _child_env() -> dict:
    try:
        import installer

        return installer.child_env()
    except Exception:  # noqa: BLE001
        return dict(os.environ)


def launch(kind: str, installer_path: Path, package: dict, version: str, previous: str,
           resume_agent: bool, state: State, data_dir: Path = DATA_DIR) -> None:
    """Re-verifies the installer, records the pending update and starts the
    platform installer detached. The caller must exit the app right after."""
    if net.sha256_file(installer_path) != package["sha256"]:
        installer_path.unlink(missing_ok=True)
        raise InstallError("The downloaded installer changed after it was verified; it was deleted. Try again.")

    state.pending = {"expected": version, "previous": previous, "started_at": time.time(), "method": kind}
    state.save(data_dir)
    env = _child_env()
    log = data_dir / LOG_FILE
    try:
        if kind == "windows-setup":
            args = [str(installer_path), "--update", "--install", "--quiet"]
            if resume_agent:
                args.append("--resume-agent")
            flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP  # type: ignore[attr-defined]
            subprocess.Popen(args, env=env, close_fds=True, creationflags=flags,
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        elif kind == "deb":
            args = ["sh", "-c", LINUX_HELPER, "goproagent-update", str(installer_path), version, str(log),
                    "--autostart" if resume_agent else ""]
            subprocess.Popen(args, env=env, close_fds=True, start_new_session=True,
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        else:
            raise InstallError(f"Don't know how to install a {kind!r} package")
    except OSError as exc:
        state.pending = None
        state.save(data_dir)
        raise InstallError(f"Could not start the installer: {exc}") from None
    logger.info("Started the %s installer for %s (from %s); the app now closes", kind, version, previous)
