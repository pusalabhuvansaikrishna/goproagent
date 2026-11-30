"""Entry point of the one-file Setup program (GoProAgent-Setup-<version>).

Built by build_dist.py, which packs the finished agent app folder into it as
"payload.tar.gz". Double-click it: installs (or updates) the agent for the
current user, adds Start menu / desktop shortcuts, opens the agent window
(the user clicks Start) and shows a message. Nothing starts at login/boot.
See installer.py for what goes where.
"""

from __future__ import annotations

import contextlib
import logging
import logging.handlers
import os
import sys
from pathlib import Path

import installer
from version import __version__

APP_NAME = installer.APP_NAME
DATA_DIR = Path.home() / ".signlanguage-agent"
logger = logging.getLogger("gopro-agent.setup")
# --quiet: no dialogs (silent installs by IT, scripts). Results go to setup.log.
QUIET = "--quiet" in sys.argv[1:]


def _setup_logging() -> None:
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    if sys.stderr is not None:
        root.addHandler(logging.StreamHandler())
    with contextlib.suppress(OSError):
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        fh = logging.handlers.RotatingFileHandler(
            DATA_DIR / "setup.log", maxBytes=500_000, backupCount=1, encoding="utf-8"
        )
        fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s [%(name)s] %(message)s"))
        root.addHandler(fh)


def notify(message: str, error: bool = False) -> None:
    """A dialog when there is a desktop, otherwise the terminal."""
    if sys.stdout is not None:
        print(message)
    if QUIET or (os.name != "nt" and not installer.has_desktop()):
        return
    with contextlib.suppress(Exception):
        import tkinter as tk
        from tkinter import messagebox

        root = tk.Tk()
        root.withdraw()
        (messagebox.showerror if error else messagebox.showinfo)(f"{APP_NAME} Setup", message, parent=root)
        root.destroy()


def payload_path() -> Path | None:
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
    p = base / "payload.tar.gz"
    return p if p.is_file() else None


def main() -> int:
    args = sys.argv[1:]
    _setup_logging()
    if "--version" in args:
        print(f"{APP_NAME} Setup {__version__}")
        return 0
    if os.name != "nt":
        # Don't hand our bundled-library path to systemctl, xdg-open, the agent...
        installer.sanitize_process_env()

    if "--update" in args:
        return run_update(args)

    action = installer.decide(args)
    logger.info("%s Setup %s: %s (installed: %s)", APP_NAME, __version__, action, installer.installed_version())
    try:
        if action == "uninstall":
            notify(installer.uninstall())
            return 0
        if action == "install":
            payload = payload_path()
            if payload is None:
                notify("This Setup file is incomplete (no app inside). Rebuild it with build_dist.py.", error=True)
                return 1
            message = installer.install(payload, service="--service" in args)
        else:
            message = f"{APP_NAME} {installer.installed_version()} is already installed."
        service = os.name != "nt" and installer.linux_paths()["service"].exists()
        if installer.agent_running():
            message += "\n\nIt is already running."
        elif service or "--headless" in args:
            # Explicitly requested headless mode: start the server itself.
            installer.start_installed(["--headless"] if "--headless" in args else [])
            message += "\n\nIt is starting now (in the background, without a window)."
        elif os.name == "nt" or installer.has_desktop():
            # Open the window only; the person clicks Start when they need it.
            installer.start_installed()
            message += "\n\nThe GoPro Agent window is opening: click Start to run the agent."
        else:
            message += (f"\n\nNo desktop here, so nothing was opened. Run it from a desktop session, "
                        f"or in a terminal with: {installer.installed_exe()} --headless")
        notify(message)
        return 0
    except Exception as exc:  # noqa: BLE001
        logger.exception("Setup failed")
        notify(f"{APP_NAME} could not be installed:\n{exc}\n\nDetails: {DATA_DIR / 'setup.log'}", error=True)
        return 1


def run_update(args: list[str]) -> int:
    """Started by the running app's "Update Now" (updater/apply.py), with
    --update --install --quiet [--resume-agent]. Installs, then starts the
    new version with --after-update <version>, which checks it really is that
    version. On failure the previous version (still installed, because the
    swap is atomic) is started with --update-failed <reason>."""
    previous = installer.installed_version()
    logger.info("%s Setup %s: update from %s", APP_NAME, __version__, previous)
    if previous and installer._version_tuple(previous) >= installer._version_tuple(__version__):
        logger.warning("Installed version %s is not older than %s; nothing to do", previous, __version__)
        installer.start_installed(["--update-failed", f"version {previous} is already installed."])
        return 0
    payload = payload_path()
    try:
        if payload is None:
            raise RuntimeError("this Setup file is incomplete (no app inside)")
        logger.info("%s", installer.install(payload))
    except Exception as exc:  # noqa: BLE001
        logger.exception("Update failed")
        if installer.installed_exe().exists():
            installer.start_installed(["--update-failed", str(exc)[:300]])
        return 1
    relaunch = ["--after-update", __version__]
    if "--resume-agent" in args:
        relaunch.append("--autostart")
    installer.start_installed(relaunch)
    return 0


if __name__ == "__main__":
    sys.exit(main())
