"""Optional "start GoPro Agent when I log in" -- OFF unless the user turns it on.

Per user, no admin rights needed:
  Linux    ~/.config/autostart/goproagent.desktop  (also shown, and switchable,
           in Ubuntu's "Startup Applications" app)
  Windows  HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\Run, value "GoProAgent"
           (also shown, and switchable, in Task Manager > Startup apps)

Turn it on/off:  the "Start when I log in" checkbox in the agent window, or
                 GoProAgent --enable-autostart / --disable-autostart
When it runs at login it opens the window minimized and starts the agent
(--autostart --minimized).

Entries written by versions <= 2.1.0 (which always started at login) have no
--autostart flag: is_legacy_entry() lets the installers remove only those, so
an opt-in made by the user survives updates.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

APP_NAME = "GoPro Agent"
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_VALUE = "GoProAgent"
APPROVED_KEY = r"Software\Microsoft\Windows\CurrentVersion\Explorer\StartupApproved\Run"
LOGIN_ARGS = ["--autostart", "--minimized"]


def supported() -> bool:
    return os.name == "nt" or sys.platform.startswith("linux")


def _command() -> list[str]:
    if getattr(sys, "frozen", False):
        return [sys.executable, *LOGIN_ARGS]
    return [sys.executable, str(Path(__file__).resolve().parent / "launcher.py"), *LOGIN_ARGS]


def linux_entry_path() -> Path:
    config = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return config / "autostart" / "goproagent.desktop"


def is_legacy_entry(text: str) -> bool:
    """True for a login entry made by an old version (always-on autostart)."""
    return "--autostart" not in text


def linux_entry(cmd: list[str]) -> str:
    exec_line = " ".join(f'"{c}"' if " " in c or c == cmd[0] else c for c in cmd)
    return "\n".join([
        "[Desktop Entry]",
        "Type=Application",
        f"Name={APP_NAME}",
        "Comment=Starts GoPro Agent when you log in",
        f"Exec={exec_line}",
        "Icon=goproagent",
        "Terminal=false",
        "X-GNOME-Autostart-enabled=true",
        "",
    ])


def _windows_disabled_in_task_manager() -> bool:
    """Task Manager > Startup apps can switch an entry off without removing it:
    it writes a value here whose first byte is odd (0x03) when disabled."""
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, APPROVED_KEY) as k:
            data = winreg.QueryValueEx(k, RUN_VALUE)[0]
        return bool(data) and data[0] % 2 == 1
    except OSError:
        return False


def _windows_clear_task_manager_state() -> None:
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, APPROVED_KEY, 0, winreg.KEY_SET_VALUE) as k:
            winreg.DeleteValue(k, RUN_VALUE)
    except OSError:
        pass


def is_enabled() -> bool:
    if os.name == "nt":
        import winreg

        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
                on = "--autostart" in winreg.QueryValueEx(k, RUN_VALUE)[0]
        except OSError:
            return False
        return on and not _windows_disabled_in_task_manager()
    try:
        text = linux_entry_path().read_text(encoding="utf-8")
    except OSError:
        return False
    # "Startup Applications" switches an entry off with this line.
    return "X-GNOME-Autostart-enabled=false" not in text and "Hidden=true" not in text


def set_enabled(enabled: bool) -> None:
    cmd = _command()
    if os.name == "nt":
        import subprocess
        import winreg

        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
            if enabled:
                winreg.SetValueEx(k, RUN_VALUE, 0, winreg.REG_SZ, subprocess.list2cmdline(cmd))
            else:
                try:
                    winreg.DeleteValue(k, RUN_VALUE)
                except OSError:
                    pass
        # Ticking the box must win over an earlier "Disable" in Task Manager.
        _windows_clear_task_manager_state()
        return
    path = linux_entry_path()
    if enabled:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(linux_entry(cmd), encoding="utf-8")
    else:
        path.unlink(missing_ok=True)


def handle_cli(args: list[str]) -> bool:
    """--enable-autostart / --disable-autostart. Returns True if handled."""
    for flag, value in (("--enable-autostart", True), ("--disable-autostart", False)):
        if flag in args:
            set_enabled(value)
            print(f"{APP_NAME} will {'now' if value else 'no longer'} start when you log in.")
            return True
    return False
