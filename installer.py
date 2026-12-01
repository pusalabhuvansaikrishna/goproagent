"""Installer for the GoPro Agent, used by the one-file Setup program
(setup_main.py -> GoProAgent-Setup-<version>.exe / ...-linux-x86_64).

Send someone the ONE Setup file. When they run it:
  * not installed yet, or the Setup is a NEWER version -> it unpacks the agent
    into a per-user folder (no admin rights), adds Start menu / desktop
    shortcuts, opens the agent window and says so;
  * same (or older) version already installed -> it just opens the window.
The agent does NOT start by itself at login/boot, and the window does NOT
start the server by itself: the user opens "GoPro Agent" and clicks Start.
Installing/updating also removes the login autostart and the systemd
service that older versions (<= 2.0.0) registered.

  Windows  %LOCALAPPDATA%\\Programs\\GoProAgent\\GoProAgent.exe
           Start menu + desktop shortcut, entry in Settings > Apps (uninstall there)
  Linux    ~/.local/share/goproagent/GoProAgent  (+ ~/.local/bin/goproagent)
           application menu entry + desktop icon (if the Desktop folder exists)
           --service (opt-in only): headless systemd user service that runs at boot

Setup flags:   --install   reinstall even if the same version is installed
               --service   (Linux, opt-in) headless background service, starts at boot
               --uninstall remove it again
               --quiet     no dialogs (silent install); see ~/.signlanguage-agent/setup.log
Agent flag:    GoProAgent --uninstall   (also used by Windows "Apps & features")
Recordings in ~/.signlanguage-agent are NEVER deleted by install/update/uninstall.
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import sys
import tarfile
import time
from pathlib import Path

from updater.versioning import try_parse as try_parse_version
from version import __version__

logger = logging.getLogger("gopro-agent.installer")

APP_NAME = "GoPro Agent"
IS_WINDOWS = os.name == "nt"
EXE_NAME = "GoProAgent.exe" if IS_WINDOWS else "GoProAgent"
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
UNINSTALL_KEY = r"Software\Microsoft\Windows\CurrentVersion\Uninstall\GoProAgent"
SERVICE_NAME = "goproagent.service"


# ------------------------------------------------------------- locations


def install_dir() -> Path:
    if IS_WINDOWS:
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / "Programs" / "GoProAgent"
    base = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(base) / "goproagent"


def installed_exe() -> Path:
    return install_dir() / EXE_NAME


def _config_home() -> Path:
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")


def linux_paths() -> dict[str, Path]:
    data = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")
    return {
        "autostart": _config_home() / "autostart" / "goproagent.desktop",  # legacy; removed
        "menu": data / "applications" / "goproagent.desktop",
        "desktop": linux_desktop_dir() / "goproagent.desktop",
        "service": _config_home() / "systemd" / "user" / SERVICE_NAME,
        "bin": Path.home() / ".local" / "bin" / "goproagent",
    }


def linux_desktop_dir() -> Path:
    """The user's Desktop folder (localized names come from xdg-user-dirs)."""
    try:
        for line in (_config_home() / "user-dirs.dirs").read_text(encoding="utf-8").splitlines():
            if line.startswith("XDG_DESKTOP_DIR="):
                value = line.split("=", 1)[1].strip().strip('"')
                return Path(value.replace("$HOME", str(Path.home())))
    except OSError:
        pass
    return Path.home() / "Desktop"


def windows_desktop_shortcut() -> Path:
    """The REAL Desktop folder: it is often redirected (e.g. OneDrive\\Desktop)."""
    desktop = None
    try:
        import winreg

        key = r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders"
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key) as k:
            desktop = os.path.expandvars(winreg.QueryValueEx(k, "Desktop")[0])
    except OSError:
        pass
    if not desktop:
        desktop = str(Path(os.environ.get("USERPROFILE") or Path.home()) / "Desktop")
    return Path(desktop) / f"{APP_NAME}.lnk"


def windows_start_menu_shortcut() -> Path:
    appdata = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
    return Path(appdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / f"{APP_NAME}.lnk"


def running_exe() -> Path | None:
    """The bundled executable being run, or None when running from source."""
    return Path(sys.executable).resolve() if getattr(sys, "frozen", False) else None


def installed_version() -> str | None:
    try:
        return (install_dir() / "version.txt").read_text(encoding="utf-8").strip() or None
    except OSError:
        return None


def _version_tuple(v: str | None) -> tuple:
    """Sort key for a version. Pre-releases sort before their final release
    (2.3.0-beta.1 < 2.3.0). A missing or unreadable version sorts first."""
    parsed = try_parse_version(v)
    return parsed._key() if parsed else ((), 0, ())


def decide(args: list[str]) -> str:
    """What the Setup program should do: "install" (unpack + start),
    "start-installed" (same or newer version already there), "uninstall"."""
    if "--uninstall" in args:
        return "uninstall"
    if "--install" in args or "--service" in args:
        return "install"
    if not installed_exe().exists() or _version_tuple(__version__) > _version_tuple(installed_version()):
        return "install"
    if _version_tuple(__version__) < _version_tuple(installed_version()):
        logger.info("A newer version (%s) is already installed -- starting that one", installed_version())
    return "start-installed"


def child_env() -> dict:
    """Environment for programs we start. A PyInstaller app points
    LD_LIBRARY_PATH at its bundled libraries, which breaks system tools
    (systemctl, xdg-open, a system ffmpeg); PYINSTALLER_RESET_ENVIRONMENT makes
    another copy of the app unpack itself fresh instead of reusing ours."""
    env = dict(os.environ)
    if not IS_WINDOWS:
        orig = env.pop("LD_LIBRARY_PATH_ORIG", None)
        if orig is not None:
            env["LD_LIBRARY_PATH"] = orig
        elif getattr(sys, "frozen", False):
            env.pop("LD_LIBRARY_PATH", None)
    env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    return env


def sanitize_process_env() -> None:
    """Applies child_env() to this process, so everything it starts later
    (ffmpeg, systemctl, the installed agent) gets a clean environment.
    Keeps DISPLAY, PATH, HOME etc. -- only the bundled-library path changes."""
    clean = child_env()  # must be computed BEFORE os.environ is cleared
    os.environ.clear()
    os.environ.update(clean)


def _run(cmd: list[str], check: bool = False) -> subprocess.CompletedProcess | None:
    try:
        return subprocess.run(cmd, env=child_env(), capture_output=True, text=True, timeout=30, check=check)
    except (OSError, subprocess.SubprocessError) as exc:
        logger.info("Command %s failed: %s", cmd[0], exc)
        return None


# ------------------------------------------------------- stop / start


def stop_installed() -> None:
    """Stops a running installed copy so its file can be replaced/removed.
    Matches by executable PATH and skips this process (and its one-file
    launcher parent), so it never stops the copy doing the install/uninstall."""
    target = str(installed_exe())
    me = {os.getpid(), os.getppid()}
    if IS_WINDOWS:
        ps = (
            "Get-CimInstance Win32_Process | Where-Object { $_.ExecutablePath -eq '%s' -and "
            "$_.ProcessId -ne %d -and $_.ProcessId -ne %d } | "
            "ForEach-Object { Stop-Process -Id $_.ProcessId -Force }"
            % (target.replace("'", "''"), os.getpid(), os.getppid())
        )
        _run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps])
    else:
        if linux_paths()["service"].exists():
            _run(["systemctl", "--user", "stop", SERVICE_NAME])
        for proc in Path("/proc").glob("[0-9]*"):
            try:
                if os.readlink(proc / "exe") == target and int(proc.name) not in me:
                    os.kill(int(proc.name), 15)
            except (OSError, ValueError):
                continue
    time.sleep(1.5)  # let it release the port and the file


def start_installed(extra_args: list[str] | None = None) -> None:
    exe = installed_exe()
    extra_args = list(extra_args or [])
    if not IS_WINDOWS and linux_paths()["service"].exists():
        r = _run(["systemctl", "--user", "restart", SERVICE_NAME])
        if r is not None and r.returncode == 0:
            return
        logger.info("systemd user service could not start (%s) -- starting it directly",
                    (r.stderr.strip() if r else "systemctl not found"))
        if "--headless" not in extra_args:
            extra_args.append("--headless")
    args = [str(exe), *extra_args]
    kwargs: dict = {"env": child_env(), "close_fds": True,
                    "stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
    if IS_WINDOWS:
        kwargs["creationflags"] = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True
    subprocess.Popen(args, **kwargs)


# ------------------------------------------------------------- install


def _rename_with_retry(src: Path, dst: Path) -> None:
    for attempt in range(20):  # Windows: files of a just-stopped app unlock slowly
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if attempt == 19:
                raise
            time.sleep(0.5)


def _safe_members(tar: tarfile.TarFile, dest: Path):
    root = dest.resolve()
    for m in tar.getmembers():
        target = (dest / m.name).resolve()
        if root != target and root not in target.parents:
            raise ValueError(f"Unsafe path in payload: {m.name}")
        if m.islnk() or m.isdev():
            raise ValueError(f"Unexpected hard link/device in payload: {m.name}")
        if m.issym():
            # PyInstaller's Linux builds contain library symlinks
            # (libX.so.6 -> libX.so.6.0.0); allow only ones that stay inside.
            link_target = (target.parent / m.linkname).resolve()
            if os.path.isabs(m.linkname) or (root != link_target and root not in link_target.parents):
                raise ValueError(f"Unsafe symlink in payload: {m.name} -> {m.linkname}")
        yield m


def self_test(app_dir: Path) -> None:
    """Runs `<new app> --self-test` (imports every module, no window, no
    server) BEFORE the new version replaces the installed one, so a broken
    build can't take the place of a working one."""
    exe = app_dir / EXE_NAME
    kwargs: dict = {"env": child_env(), "stdin": subprocess.DEVNULL, "stdout": subprocess.PIPE,
                    "stderr": subprocess.STDOUT, "timeout": 120}
    if IS_WINDOWS:
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    try:
        r = subprocess.run([str(exe), "--self-test"], **kwargs)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError(f"the new version could not run its self-test ({exc}); the installed version was kept") from None
    if r.returncode != 0:
        out = (r.stdout or b"").decode("utf-8", "replace").strip()[-500:]
        raise RuntimeError(f"the new version failed its self-test (exit {r.returncode}); the installed version "
                           f"was kept. {out}")


def _extract_payload(payload: Path, verify=None) -> None:
    """Unpacks the app into install_dir(): into a staging folder first, then
    swapped in, so a failed or interrupted update never leaves half an app.
    `verify(staging_dir)` (e.g. self_test) runs before the swap; if it raises,
    the installed version is left untouched."""
    target = install_dir()
    staging = target.with_name(target.name + ".new")
    old = target.with_name(target.name + ".old")
    shutil.rmtree(staging, ignore_errors=True)
    staging.mkdir(parents=True)
    with tarfile.open(payload) as tar:
        tar.extractall(staging, members=list(_safe_members(tar, staging)))
    if not IS_WINDOWS:
        for name in (EXE_NAME, "ffmpeg", "ffprobe"):
            p = staging / name
            if p.exists():
                p.chmod(0o755)
    if verify is not None:
        try:
            verify(staging)
        except Exception:
            shutil.rmtree(staging, ignore_errors=True)
            raise
    shutil.rmtree(old, ignore_errors=True)
    if target.exists():
        _rename_with_retry(target, old)
    try:
        _rename_with_retry(staging, target)
    except Exception:
        # Put the previous version back rather than leave no app at all.
        if old.exists() and not target.exists():
            _rename_with_retry(old, target)
        raise
    shutil.rmtree(old, ignore_errors=True)


def desktop_entry(exe: Path) -> str:
    """Menu / desktop launcher: opens the window; the user clicks Start."""
    return "\n".join([
        "[Desktop Entry]",
        "Type=Application",
        f"Name={APP_NAME}",
        "Comment=Controls GoPro cameras over USB for the sign-language web app",
        f"Exec=\"{exe}\"",
        "Terminal=false",
        "Categories=Video;AudioVideo;",
        "",
    ])


def systemd_unit(exe: Path) -> str:
    return "\n".join([
        "[Unit]",
        f"Description={APP_NAME} (GoPro USB control for the sign-language web app)",
        "After=network-online.target",
        "",
        "[Service]",
        f"ExecStart=\"{exe}\" --headless",
        "Restart=on-failure",
        "RestartSec=5",
        "",
        "[Install]",
        "WantedBy=default.target",
        "",
    ])


def agent_running(port: int = 8787) -> bool:
    """True if an agent already answers on localhost (any copy)."""
    import urllib.request

    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=1.5) as r:
            return r.status == 200
    except Exception:  # noqa: BLE001
        return False


def has_desktop() -> bool:
    return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


def _remove_windows_autostart() -> None:
    """Versions <= 2.1.0 always started the agent at sign-in; undo that, but
    keep an entry the user turned on themselves ("Start when I log in")."""
    import winreg

    import autostart

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0,
                            winreg.KEY_SET_VALUE | winreg.KEY_QUERY_VALUE) as k:
            if autostart.is_legacy_entry(winreg.QueryValueEx(k, "GoProAgent")[0]):
                winreg.DeleteValue(k, "GoProAgent")
    except OSError:
        pass


def _windows_shortcut(lnk: Path, exe: Path) -> None:
    lnk.parent.mkdir(parents=True, exist_ok=True)
    ps = (
        "$s = (New-Object -ComObject WScript.Shell).CreateShortcut('%s'); $s.TargetPath = '%s'; "
        "$s.WorkingDirectory = '%s'; $s.Save()"
        % (str(lnk).replace("'", "''"), str(exe).replace("'", "''"), str(exe.parent).replace("'", "''"))
    )
    _run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps])


def _register_windows(exe: Path) -> None:
    import winreg

    _remove_windows_autostart()
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, UNINSTALL_KEY) as k:
        for name, value in (
            ("DisplayName", APP_NAME), ("DisplayVersion", __version__), ("Publisher", APP_NAME),
            ("InstallLocation", str(exe.parent)), ("DisplayIcon", str(exe)),
            ("UninstallString", f'"{exe}" --uninstall'),
        ):
            winreg.SetValueEx(k, name, 0, winreg.REG_SZ, value)
        winreg.SetValueEx(k, "NoModify", 0, winreg.REG_DWORD, 1)
        winreg.SetValueEx(k, "NoRepair", 0, winreg.REG_DWORD, 1)
        winreg.SetValueEx(k, "EstimatedSize", 0, winreg.REG_DWORD, _folder_kb(exe.parent))
    _remove_stray_desktop_shortcut()
    _windows_shortcut(windows_start_menu_shortcut(), exe)
    _windows_shortcut(windows_desktop_shortcut(), exe)


def _folder_kb(folder: Path) -> int:
    """Size shown in Settings > Apps."""
    return sum(f.stat().st_size for f in folder.rglob("*") if f.is_file()) // 1024


def _remove_stray_desktop_shortcut() -> None:
    r"""The first 2.1.0 build put the desktop shortcut in %USERPROFILE%\Desktop
    even when the real Desktop is elsewhere (e.g. OneDrive\Desktop)."""
    stray = Path(os.environ.get("USERPROFILE") or Path.home()) / "Desktop" / f"{APP_NAME}.lnk"
    if stray != windows_desktop_shortcut():
        stray.unlink(missing_ok=True)
        try:
            stray.parent.rmdir()  # only if that made it empty (it was created just for this)
        except OSError:
            pass


def _register_linux(exe: Path, service: bool) -> str:
    paths = linux_paths()
    paths["bin"].parent.mkdir(parents=True, exist_ok=True)
    if paths["bin"].is_symlink() or paths["bin"].exists():
        paths["bin"].unlink()
    paths["bin"].symlink_to(exe)

    # Older versions started the agent at login (autostart entry) or at boot
    # (systemd service + linger), headless, without a window. Remove both,
    # but keep a login entry the user turned on themselves.
    import autostart

    try:
        if autostart.is_legacy_entry(paths["autostart"].read_text(encoding="utf-8")):
            paths["autostart"].unlink()
    except OSError:
        pass

    if service:  # explicit opt-in only (headless servers)
        paths["service"].parent.mkdir(parents=True, exist_ok=True)
        paths["service"].write_text(systemd_unit(exe), encoding="utf-8")
        for p in (paths["menu"], paths["desktop"]):
            p.unlink(missing_ok=True)
        _run(["systemctl", "--user", "daemon-reload"])
        r = _run(["systemctl", "--user", "enable", SERVICE_NAME])
        if r is None or r.returncode != 0:
            return ("installed, but the systemd user service could not be enabled "
                    f"({(r.stderr.strip() if r else 'systemctl not found')}). Start it with: {exe} --headless")
        # Start at boot even before anyone logs in (needs polkit permission; harmless if refused).
        linger = _run(["loginctl", "enable-linger", os.environ.get("USER", "")])
        note = "" if linger and linger.returncode == 0 else (
            " To run it at boot without logging in: sudo loginctl enable-linger $USER")
        return f"installed as a background service (systemctl --user status {SERVICE_NAME}).{note}"

    if paths["service"].exists():
        _run(["systemctl", "--user", "disable", "--now", SERVICE_NAME])
        paths["service"].unlink(missing_ok=True)
        _run(["systemctl", "--user", "daemon-reload"])
    paths["menu"].parent.mkdir(parents=True, exist_ok=True)
    paths["menu"].write_text(desktop_entry(exe), encoding="utf-8")
    where = "the applications menu"
    if paths["desktop"].parent.is_dir():
        paths["desktop"].write_text(desktop_entry(exe), encoding="utf-8")
        paths["desktop"].chmod(0o755)
        # GNOME only launches desktop icons marked trusted (harmless elsewhere).
        _run(["gio", "set", str(paths["desktop"]), "metadata::trusted", "true"])
        where += " and the desktop"
    return (f"installed. Open \"{APP_NAME}\" from {where} (or run: goproagent) "
            "and click Start. It does not start by itself at login.")


def install(payload: Path, service: bool = False) -> str:
    """Unpacks the app (a .tar.gz of the built app folder) into install_dir(),
    registers autostart and menu entries, and returns a summary for the user."""
    exe = installed_exe()
    previous = installed_version()
    if exe.exists():
        stop_installed()
    _extract_payload(payload, verify=self_test)
    (install_dir() / "version.txt").write_text(__version__, encoding="utf-8")
    if IS_WINDOWS:
        _register_windows(exe)
        how = (f"installed. Open \"{APP_NAME}\" from the Start menu or the desktop and click Start. "
               "It does not start by itself at sign-in.")
    else:
        how = _register_linux(exe, service)
    verb = f"updated {previous} -> {__version__}" if previous and previous != __version__ else f"{__version__}"
    logger.info("%s %s at %s: %s", APP_NAME, verb, exe, how)
    return f"{APP_NAME} {verb} {how}"


def _remove_windows_install_dir() -> None:
    """Deletes the app folder. Setup runs from elsewhere and deletes it right
    away (retrying while a just-stopped agent or antivirus releases files);
    the installed exe (Settings > Apps) can't delete itself while running, so
    it leaves a detached cmd to do it once this process has exited."""
    target = install_dir()
    me = Path(sys.executable).resolve()
    if target.resolve() not in me.parents:
        for _ in range(20):
            shutil.rmtree(target, ignore_errors=True)
            if not target.exists():
                return
            time.sleep(0.5)
        logger.warning("Could not remove all of %s yet -- retrying after exit", target)
    # Passed as ONE string: with a list, subprocess escapes the inner quotes as
    # \" which cmd.exe doesn't understand, so rmdir got a broken path.
    script = (f'for /l %i in (1,1,30) do @if exist "{target}" '
              f'(ping -n 2 127.0.0.1 >nul & rmdir /s /q "{target}" 2>nul)')
    subprocess.Popen(f'cmd /d /c "{script}"',
                     creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NO_WINDOW, close_fds=True)


def uninstall() -> str:
    exe = installed_exe()
    stop_installed()
    if IS_WINDOWS:
        import winreg

        import autostart

        for key, value in ((RUN_KEY, "GoProAgent"), (autostart.APPROVED_KEY, "GoProAgent"),
                           (UNINSTALL_KEY, None)):
            try:
                if value is None:
                    winreg.DeleteKey(winreg.HKEY_CURRENT_USER, key)
                else:
                    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key, 0, winreg.KEY_SET_VALUE) as k:
                        winreg.DeleteValue(k, value)
            except OSError:
                pass
        windows_start_menu_shortcut().unlink(missing_ok=True)
        windows_desktop_shortcut().unlink(missing_ok=True)
        _remove_stray_desktop_shortcut()
        _remove_windows_install_dir()
    else:
        paths = linux_paths()
        if paths["service"].exists():
            _run(["systemctl", "--user", "disable", "--now", SERVICE_NAME])
        for p in paths.values():
            if p.is_symlink() or p.exists():
                p.unlink()
        _run(["systemctl", "--user", "daemon-reload"])
        shutil.rmtree(install_dir(), ignore_errors=True)
    msg = (f"{APP_NAME} was removed from {exe.parent}. Recordings in "
           f"{Path.home() / '.signlanguage-agent'} were kept.")
    logger.info(msg)
    return msg
