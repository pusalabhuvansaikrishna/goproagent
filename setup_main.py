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


if __name__ == "__main__":
    sys.exit(main())
