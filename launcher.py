"""GoPro Agent launcher: a small desktop window with Start / Stop buttons
and a live log, wrapped around agent_server.py.

The agent runs inside this same process on a background thread with its
own asyncio event loop. Stop shuts it down through aiohttp's normal
cleanup path, which runs agent_server.on_cleanup -> CameraManager.
stop_discovery(): closes camera connections, mDNS, and any ffmpeg preview.
Start can be pressed again afterwards without restarting the app.

"Test camera" opens camera_test_window.py: pick a camera and see its live
preview plus battery / charging / free space (needs Pillow).

The window opens with the agent STOPPED: click Start (or pass --autostart).

Updates: the "Updates" section checks for new versions (at startup and every
few hours), shows what's new and installs them with "Update Now" (see
updater/ and docs/UPDATES.md). Internal flags: --self-test (Setup runs it on
a new version before it replaces the installed one), --after-update <version>
and --update-failed <reason> (passed by the installer when it reopens the app).

Run from source:   python launcher.py            (window)
                   python launcher.py --headless (console only; used
                   automatically when there is no display or no tkinter)
Build the .exe:    build.bat
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import logging.handlers
import os
import queue
import subprocess
import sys
import threading
import webbrowser
from pathlib import Path

# tkinter is optional: without it (or without a display) the agent runs in
# console mode instead of failing to start. See main().
try:
    import tkinter as tk
    from tkinter import messagebox, ttk
    from tkinter.scrolledtext import ScrolledText

    TK_IMPORT_ERROR: Exception | None = None
except ImportError as _exc:  # e.g. Linux without the python3-tk package
    tk = ttk = ScrolledText = messagebox = None  # type: ignore[assignment]
    TK_IMPORT_ERROR = _exc

APP_NAME = "GoPro Agent"
WM_CLASS = "goproagent"  # Tk turns this into the X class "Goproagent"
DATA_DIR = Path.home() / ".signlanguage-agent"  # same folder the agent already uses
RECORDINGS_DIR = DATA_DIR / "recordings"

logger = logging.getLogger("gopro-agent.launcher")


# ---------------------------------------------------------------- setup


def _arg_value(args: list[str], name: str) -> str | None:
    """Value after `name` in args (e.g. --after-update 2.3.0), or None."""
    if name in args:
        i = args.index(name)
        if i + 1 < len(args):
            return args[i + 1]
    return None


def _app_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent
    return Path(__file__).resolve().parent


def configure_ffmpeg() -> None:
    """camera_manager.py reads FFMPEG_PATH once, at import time. If an
    ffmpeg binary was shipped next to this app, point the agent at it so
    live preview works on machines without ffmpeg installed. Must run
    BEFORE agent_server is imported.

    Binary name differs by OS ("ffmpeg.exe" on Windows, "ffmpeg" with no
    extension on Linux/macOS), so both are checked regardless of the
    platform this happens to be running on -- harmless if one never
    matches, and it means the same build.bat/build.sh layout works either way."""
    if os.environ.get("FFMPEG_PATH"):
        return
    bases = [_app_dir(), Path(getattr(sys, "_MEIPASS", _app_dir()))]
    names = ("ffmpeg.exe", "ffmpeg")
    subdirs = ("", "ffmpeg", "ffmpeg/bin")
    for base in bases:
        for subdir in subdirs:
            for name in names:
                candidate = base / subdir / name if subdir else base / name
                if not candidate.is_file():
                    continue
                # On Linux/macOS a bundled binary needs its executable bit
                # set (a plain file copy, e.g. from a zip, often loses it).
                if os.name != "nt" and not os.access(candidate, os.X_OK):
                    with contextlib.suppress(OSError):
                        candidate.chmod(candidate.stat().st_mode | 0o111)
                os.environ["FFMPEG_PATH"] = str(candidate)
                return


def hide_child_console_windows() -> None:
    """In a windowed exe, spawning ffmpeg would flash a black console
    window. camera_manager calls asyncio.create_subprocess_exec, so wrap
    it once here to add CREATE_NO_WINDOW (and a safe stdin)."""
    if os.name != "nt":
        return
    original = asyncio.create_subprocess_exec

    async def patched(*args, **kwargs):
        kwargs.setdefault("creationflags", subprocess.CREATE_NO_WINDOW)
        kwargs.setdefault("stdin", asyncio.subprocess.DEVNULL)
        return await original(*args, **kwargs)

    asyncio.create_subprocess_exec = patched


class QueueLogHandler(logging.Handler):
    """Hands log records to the Tk thread through a queue."""

    def __init__(self, q: queue.Queue) -> None:
        super().__init__()
        self._q = q

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self._q.put(("log", record.levelno, self.format(record)))
        except Exception:  # noqa: BLE001
            self.handleError(record)


def setup_logging(ui_queue: queue.Queue) -> None:
    # Configured BEFORE agent_server is imported, so its own
    # logging.basicConfig() call becomes a no-op (root already has handlers)
    # and nothing tries to write to a missing console in the windowed exe.
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    for h in list(root.handlers):
        root.removeHandler(h)

    qh = QueueLogHandler(ui_queue)
    qh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%H:%M:%S"))
    root.addHandler(qh)

    with contextlib.suppress(OSError):
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        fh = logging.handlers.RotatingFileHandler(
            DATA_DIR / "agent.log", maxBytes=1_000_000, backupCount=3, encoding="utf-8"
        )
        fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s [%(name)s] %(message)s"))
        root.addHandler(fh)


# --------------------------------------------------------- agent runner


class AgentRunner:
    """Runs agent_server's aiohttp app on a background thread."""

    def __init__(self, ui_queue: queue.Queue) -> None:
        self._q = ui_queue
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()

    def _emit(self, state: str, detail: str = "") -> None:
        self._q.put(("state", state, detail))

    @property
    def active(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> None:
        if self.active:
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._thread_main, name="agent-server", daemon=True)
        self._thread.start()

    def request_stop(self) -> None:
        self._stop.set()

    def _thread_main(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            loop.run_until_complete(self._serve())
        except Exception:
            logger.exception("Agent crashed")
        finally:
            try:
                pending = [t for t in asyncio.all_tasks(loop) if not t.done()]
                for t in pending:
                    t.cancel()
                if pending:
                    loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
                loop.run_until_complete(loop.shutdown_asyncgens())
            except Exception:
                logger.exception("Error while closing the agent's event loop")
            finally:
                loop.close()
                self._emit("stopped")

    async def _serve(self) -> None:
        self._emit("starting")
        from aiohttp import web

        import agent_server as srv  # imported here so FFMPEG_PATH is already set

        # Fresh state on every Start, so a second run never reuses locks or
        # sessions that belonged to the previous event loop.
        srv.clients.clear()
        srv.manager = srv.CameraManager(on_event=srv.broadcast)

        app = srv.build_app()
        app.on_startup.append(srv.on_startup)
        app.on_cleanup.append(srv.on_cleanup)
        # shutdown_timeout: don't wait a full minute for open connections
        # (e.g. a live-preview stream) when Stop is pressed.
        runner = web.AppRunner(app, handle_signals=False, access_log=None, shutdown_timeout=3.0)

        try:
            await runner.setup()
            await web.TCPSite(runner, srv.HOST, srv.PORT).start()
        except OSError as exc:
            logger.error(
                "Could not listen on %s:%s (%s). Is another copy of the agent "
                "(for example one running from PyCharm) still open?",
                srv.HOST, srv.PORT, exc,
            )
            await self._safe_cleanup(runner)
            return
        except Exception:
            logger.exception("Agent failed to start")
            await self._safe_cleanup(runner)
            return

        url = f"http://{srv.HOST}:{srv.PORT}"
        logger.info("GoPro agent running on %s", url)
        self._emit("running", url)

        while not self._stop.is_set():
            await asyncio.sleep(0.2)

        logger.info("Stopping agent...")
        # Release long-lived connections first so cleanup doesn't have to wait on them.
        mgr = srv.manager
        preview = getattr(mgr, "_preview", None)
        if preview is not None:
            with contextlib.suppress(Exception):
                await mgr.stop_preview(preview.camera_id)
        if srv.clients:
            await asyncio.gather(*(ws.close(code=1001) for ws in list(srv.clients)), return_exceptions=True)
        await self._safe_cleanup(runner)  # runs agent_server.on_cleanup -> stop_discovery()
        logger.info("Agent stopped")

    @staticmethod
    async def _safe_cleanup(runner) -> None:
        try:
            await runner.cleanup()
        except Exception:
            logger.exception("Error during agent shutdown")


# ------------------------------------------------------------------- UI

STATES = {
    "stopped": ("Stopped", "#8a8a8a"),
    "starting": ("Starting...", "#e5a50a"),
    "running": ("Running", "#2e9e4f"),
    "stopping": ("Stopping...", "#e5a50a"),
}
MAX_LOG_LINES = 3000


class App(tk.Tk if tk is not None else object):  # type: ignore[misc]
    def __init__(self) -> None:
        # X class "Goproagent" = StartupWMClass in goproagent.desktop, so GNOME
        # shows the window under the app's own dock icon instead of a generic one.
        super().__init__(className=WM_CLASS)
        self.title(APP_NAME)
        self._set_window_icon()
        self.geometry("860x540")
        self.minsize(640, 360)

        self.q: queue.Queue = queue.Queue()
        setup_logging(self.q)
        configure_ffmpeg()
        hide_child_console_windows()

        self.runner = AgentRunner(self.q)
        from updater.controller import UpdateController

        self.updater = UpdateController(notify=lambda event, payload: self.q.put(("update", event, payload)))
        self._install_after_stop: bool | None = None  # set while stopping the agent for an update
        self._mandatory_warned = False
        self.agent_state = "stopped"
        self.agent_url = ""  # e.g. http://127.0.0.1:8787, set once the agent is running
        self._test_window = None  # the "Test camera" window, if open
        self._closing = False
        self._dead = False

        self._build_ui()
        self._set_state("stopped")
        self._show_previous_update(sys.argv[1:])
        self.updater.start_periodic()
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.after(100, self._pump)
        self.after(1000, self._refresh_info)
        # The window opens with the agent STOPPED; the user clicks Start.
        # (--autostart starts it right away, for anyone who wants that.)
        if "--autostart" in sys.argv[1:]:
            self.after(200, self._on_start)
        else:
            logger.info("Agent is stopped. Click Start to run it.")
        if "--minimized" in sys.argv[1:]:
            self.after(0, self.iconify)

    def _set_window_icon(self) -> None:
        """Title bar / taskbar / Alt+Tab icon instead of Tk's default feather.
        Looks in the bundle (built app) and in packaging/ (from source)."""
        bases = [Path(getattr(sys, "_MEIPASS", _app_dir())), _app_dir(), _app_dir() / "packaging",
                 _app_dir() / "packaging" / "windows"]
        name = "goproagent.ico" if os.name == "nt" else "goproagent.png"
        for base in bases:
            icon = base / name
            if icon.is_file():
                with contextlib.suppress(Exception):
                    if os.name == "nt":
                        self.iconbitmap(default=str(icon))  # also used by the Test camera window
                    else:
                        self._icon_img = tk.PhotoImage(file=str(icon))  # keep a reference
                        self.iconphoto(True, self._icon_img)
                return

    # ---- layout
    def _build_ui(self) -> None:
        top = ttk.Frame(self, padding=(12, 10, 12, 4))
        top.pack(fill="x")

        self.dot = tk.Canvas(top, width=16, height=16, highlightthickness=0)
        self.dot_id = self.dot.create_oval(2, 2, 14, 14, fill="#8a8a8a", outline="#8a8a8a")
        self.dot.pack(side="left", padx=(0, 6))
        self.status_var = tk.StringVar()
        ttk.Label(top, textvariable=self.status_var, font=("Segoe UI", 11, "bold")).pack(side="left")
        self.info_var = tk.StringVar()
        ttk.Label(top, textvariable=self.info_var).pack(side="right")

        bar = ttk.Frame(self, padding=(12, 4, 12, 8))
        bar.pack(fill="x")
        self.start_btn = ttk.Button(bar, text="Start", width=10, command=self._on_start)
        self.start_btn.pack(side="left")
        self.stop_btn = ttk.Button(bar, text="Stop", width=10, command=self._on_stop)
        self.stop_btn.pack(side="left", padx=(8, 0))
        self.test_btn = ttk.Button(bar, text="Test camera", width=14, command=self._on_test_camera)
        self.test_btn.pack(side="left", padx=(8, 0))
        ttk.Button(bar, text="Open recordings folder", command=self._open_recordings).pack(side="right")
        ttk.Button(bar, text="Clear log", command=self._clear_log).pack(side="right", padx=(0, 8))
        import autostart

        if autostart.supported():
            self.login_var = tk.BooleanVar(value=autostart.is_enabled())
            ttk.Checkbutton(bar, text="Start when I log in", variable=self.login_var,
                            command=self._on_toggle_login).pack(side="right", padx=(0, 12))

        self._build_updates_panel()

        self.log = ScrolledText(
            self, wrap="word", state="disabled", font=("Consolas", 9),
            bg="#1e1e1e", fg="#d4d4d4", insertbackground="#d4d4d4", borderwidth=0,
        )
        self.log.pack(fill="both", expand=True, padx=12, pady=(0, 12))
        self.log.tag_configure("warning", foreground="#e5a50a")
        self.log.tag_configure("error", foreground="#f14c4c")

    # ---- state
    def _set_state(self, state: str, detail: str = "") -> None:
        self.agent_state = state
        label, color = STATES[state]
        self.status_var.set(f"{label}  -  {detail}" if detail else label)
        self.dot.itemconfigure(self.dot_id, fill=color, outline=color)
        self.start_btn.state(["!disabled"] if state == "stopped" else ["disabled"])
        self.stop_btn.state(["!disabled"] if state == "running" else ["disabled"])
        self.test_btn.state(["!disabled"] if state == "running" else ["disabled"])
        if state != "running":
            self.info_var.set("")
            self._close_test_window()  # its camera feed goes away with the agent

    def _on_state_msg(self, state: str, detail: str) -> None:
        if self.agent_state == "stopping" and state in ("starting", "running"):
            return  # a stop was already requested; ignore late "up" messages
        if state == "running" and detail:
            # 127.0.0.1 rather than "localhost": skips a possible IPv6 lookup detour.
            self.agent_url = detail.replace("localhost", "127.0.0.1")
        self._set_state(state, detail)
        if state == "stopped" and self._install_after_stop is not None:
            resume, self._install_after_stop = self._install_after_stop, None
            self._install_update(resume)
            return
        if state == "stopped" and self._closing:
            self._destroy()

    # ---- buttons
    def _on_start(self) -> None:
        r = self.updater.result
        if r is not None and r.update_available and r.mandatory:
            answer = messagebox.askyesno(
                APP_NAME,
                f"This version ({self.updater.installed}) is no longer supported; version {r.latest} is "
                "required.\n\nUpdate now? (Choose No to start this version anyway.)",
                icon="warning", parent=self)
            if answer:
                self._on_update_now()
                return
            logger.warning("Starting unsupported version %s (update to %s required)", self.updater.installed, r.latest)
        self._set_state("starting")
        self.runner.start()

    def _on_stop(self) -> None:
        self._set_state("stopping")
        self.runner.request_stop()

    def _on_toggle_login(self) -> None:
        import autostart

        want = self.login_var.get()
        try:
            autostart.set_enabled(want)
            logger.info("Start when I log in: %s", "on" if want else "off")
        except Exception:
            logger.exception("Could not change the start-at-login setting")
            self.login_var.set(autostart.is_enabled())

    def _on_test_camera(self) -> None:
        if self.agent_state != "running" or not self.agent_url:
            return
        try:
            # Imported lazily so a missing Pillow can't stop the agent itself from starting.
            from camera_test_window import open_camera_test

            self._test_window = open_camera_test(self, self.agent_url)
        except ImportError as exc:
            logger.error(
                "Could not load the Test camera window: %s. Make sure camera_test_window.py "
                "is next to launcher.py and Pillow is installed (pip install pillow).", exc
            )
        except Exception:
            logger.exception("Could not open the Test camera window")

    def _close_test_window(self) -> None:
        win, self._test_window = self._test_window, None
        if win is not None:
            with contextlib.suppress(Exception):
                win.close()

    def _on_close(self) -> None:
        self._close_test_window()
        if self.agent_state == "stopped":
            self._destroy()
            return
        # Shut the agent down cleanly first (cameras, mDNS, ffmpeg), then exit.
        self._closing = True
        self._set_state("stopping")
        self.runner.request_stop()
        self.after(20000, self._destroy)  # failsafe if shutdown hangs

    def _destroy(self) -> None:
        if not self._dead:
            self._dead = True
            self.updater.stop()
            self.destroy()

    def _open_recordings(self) -> None:
        RECORDINGS_DIR.mkdir(parents=True, exist_ok=True)
        if hasattr(os, "startfile"):  # Windows
            os.startfile(RECORDINGS_DIR)  # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            with contextlib.suppress(Exception):
                subprocess.Popen(["open", str(RECORDINGS_DIR)])
        else:  # Linux
            try:
                subprocess.Popen(["xdg-open", str(RECORDINGS_DIR)])
            except FileNotFoundError:
                webbrowser.open(RECORDINGS_DIR.as_uri())

    def _clear_log(self) -> None:
        self.log.configure(state="normal")
        self.log.delete("1.0", "end")
        self.log.configure(state="disabled")

    # ---- log + polling
    def _append_log(self, levelno: int, text: str) -> None:
        tag = "error" if levelno >= logging.ERROR else "warning" if levelno >= logging.WARNING else ""
        at_bottom = self.log.yview()[1] >= 0.999
        self.log.configure(state="normal")
        self.log.insert("end", text + "\n", tag)
        if int(self.log.index("end-1c").split(".")[0]) > MAX_LOG_LINES:
            self.log.delete("1.0", "501.0")
        self.log.configure(state="disabled")
        if at_bottom:
            self.log.see("end")

    def _pump(self) -> None:
        try:
            for _ in range(300):
                item = self.q.get_nowait()
                if item[0] == "log":
                    self._append_log(item[1], item[2])
                elif item[0] == "state":
                    self._on_state_msg(item[1], item[2])
                elif item[0] == "update":
                    self._on_update_event(item[1], item[2])
        except queue.Empty:
            pass
        if not self._dead:
            self.after(100, self._pump)

    # ---- updates
    def _build_updates_panel(self) -> None:
        box = ttk.LabelFrame(self, text="Updates", padding=(10, 4, 10, 6))
        box.pack(fill="x", padx=12, pady=(0, 8))
        row = ttk.Frame(box)
        row.pack(fill="x")
        ttk.Label(row, text=f"Installed version: {self.updater.installed}").pack(side="left")
        self.upd_status_var = tk.StringVar(value="Not checked yet")
        self.upd_status = ttk.Label(row, textvariable=self.upd_status_var)
        self.upd_status.pack(side="left", padx=(16, 0))
        self.upd_checked_var = tk.StringVar(value=self._checked_text())
        ttk.Label(row, textvariable=self.upd_checked_var, foreground="#8a8a8a").pack(side="right")

        row2 = ttk.Frame(box)
        row2.pack(fill="x", pady=(6, 0))
        self.check_btn = ttk.Button(row2, text="Check now", command=self._on_check_updates)
        self.check_btn.pack(side="left")
        self.update_btn = ttk.Button(row2, text="Update Now", command=self._on_update_now)
        self.update_btn.pack(side="left", padx=(8, 0))
        self.notes_btn = ttk.Button(row2, text="What's new", command=self._show_release_notes)
        self.notes_btn.pack(side="left", padx=(8, 0))
        self.beta_var = tk.BooleanVar(value=self.updater.settings.channel == "beta")
        ttk.Checkbutton(row2, text="Include beta versions", variable=self.beta_var,
                        command=lambda: self.updater.set_channel("beta" if self.beta_var.get() else "stable")
                        ).pack(side="right")
        self.upd_progress = ttk.Progressbar(box, mode="determinate", maximum=100)
        self.update_btn.state(["disabled"])
        self.notes_btn.state(["disabled"])

    def _checked_text(self) -> str:
        from updater.controller import describe_check_time

        return f"Last checked: {describe_check_time(self.updater.state.last_check)}"

    def _set_update_status(self, text: str, color: str = "") -> None:
        self.upd_status_var.set(text)
        self.upd_status.configure(foreground=color)

    def _show_previous_update(self, args: list[str]) -> None:
        outcome = self.updater.resolve_previous_update(_arg_value(args, "--after-update"),
                                                       _arg_value(args, "--update-failed"))
        if outcome is None:
            return
        self._set_update_status(outcome["message"], "#2e9e4f" if outcome["ok"] else "#c4453a")
        if not outcome["ok"]:
            self.after(400, lambda: messagebox.showerror(APP_NAME, outcome["message"], parent=self))

    def _on_check_updates(self) -> None:
        if not self.updater.check_now():
            logger.info("An update check or download is already running")

    def _on_update_event(self, event: str, payload) -> None:
        from updater import checker

        if event == "checking":
            self.check_btn.state(["disabled"])
            self._set_update_status("Checking for updates...")
        elif event == "checked":
            r = payload
            self.check_btn.state(["!disabled"])
            self.upd_checked_var.set(self._checked_text())
            self.notes_btn.state(["!disabled"] if r.release_notes else ["disabled"])
            self.update_btn.state(["!disabled"] if r.update_available else ["disabled"])
            if r.status == checker.AVAILABLE and r.mandatory:
                self._set_update_status(f"Update required: version {r.latest} (this version is no longer supported)",
                                        "#c4453a")
                if not self._mandatory_warned:
                    self._mandatory_warned = True
                    messagebox.showwarning(APP_NAME, f"Version {r.latest} of {APP_NAME} is required. "
                                           "Click Update Now in the Updates section.", parent=self)
            elif r.status == checker.AVAILABLE:
                self._set_update_status(f"An update is available: version {r.latest}", "#0f7c74")
            elif r.status == checker.UP_TO_DATE:
                self._set_update_status("Up to date", "#2e9e4f")
            elif r.status == checker.NO_RELEASE:
                self._set_update_status("No releases have been published yet")
            elif r.status == checker.NO_PACKAGE:
                self._set_update_status(r.error or "No update for this computer", "#e5a50a")
            else:
                self._set_update_status("Could not check for updates (offline?). The agent works as usual.",
                                        "#e5a50a")
        elif event == "progress":
            done, total = payload
            if not self.upd_progress.winfo_ismapped():
                self.upd_progress.pack(fill="x", pady=(6, 0))
            self.upd_progress.configure(value=(100 * done / total) if total else 0)
            self._set_update_status(f"Downloading... {done / 2**20:.0f} of {total / 2**20:.0f} MB")
        elif event == "downloaded":
            self.upd_progress.configure(value=100)
            self._set_update_status("Downloaded and verified. Installing...")
            self._continue_update()
        elif event == "error":
            self.upd_progress.pack_forget()
            self._update_buttons_idle()
            self._set_update_status(str(payload), "#c4453a")

    def _update_buttons_idle(self) -> None:
        r = self.updater.result
        self.check_btn.state(["!disabled"])
        self.update_btn.state(["!disabled"] if r is not None and r.update_available else ["disabled"])

    def _blocker(self) -> str | None:
        """Why the agent can't be closed for an update right now (recording,
        clips still copying), or None."""
        if self.agent_state != "running":
            return None
        srv = sys.modules.get("agent_server")
        try:
            return srv.manager.update_blocker()
        except Exception:  # noqa: BLE001
            return None

    def _on_update_now(self) -> None:
        r = self.updater.result
        if r is None or not r.update_available:
            return
        reason = self.updater.why_not()
        if reason:
            if messagebox.askyesno(APP_NAME, f"{reason}\n\nOpen the download page?", parent=self):
                import agent_info

                webbrowser.open(f"https://github.com/{agent_info.GITHUB_REPOSITORY}/releases/latest")
            return
        blocker = self._blocker()
        if blocker:
            messagebox.showwarning(APP_NAME, f"Can't update right now. {blocker}", parent=self)
            return
        running = self.agent_state == "running"
        notes = (r.release_notes or "").strip()
        if len(notes) > 700:
            notes = notes[:700].rstrip() + " ..."
        question = (f"Update {APP_NAME} from {self.updater.installed} to {r.latest}?\n\n"
                    f"{APP_NAME} will close{', stopping the agent,' if running else ''} install the update "
                    f"and open again{' with the agent started' if running else ''}. "
                    "Your recordings and settings are kept."
                    + (" Ubuntu will ask for your password." if self.updater.kind == "deb" else "")
                    + (f"\n\nWhat's new:\n{notes}" if notes else ""))
        if not messagebox.askyesno(APP_NAME, question, parent=self):
            return
        self.check_btn.state(["disabled"])
        self.update_btn.state(["disabled"])
        if not self.updater.download():
            self._update_buttons_idle()
            self._set_update_status("Another update task is running; try again in a moment.", "#e5a50a")

    def _continue_update(self) -> None:
        """The installer is downloaded and verified: stop the agent if
        needed, then hand over to the installer."""
        blocker = self._blocker()  # a recording may have started during the download
        if blocker:
            self.upd_progress.pack_forget()
            self._update_buttons_idle()
            self._set_update_status(f"Update downloaded. {blocker} Then click Update Now again.", "#e5a50a")
            return
        if self.agent_state in ("running", "starting"):
            self._install_after_stop = True
            self._on_stop()
        else:
            self._install_update(resume=False)

    def _install_update(self, resume: bool) -> None:
        from updater.apply import InstallError

        try:
            self.updater.install(resume_agent=resume)
        except InstallError as exc:
            logger.error("Update could not be installed: %s", exc)
            self.upd_progress.pack_forget()
            self._update_buttons_idle()
            self._set_update_status(str(exc), "#c4453a")
            if resume:
                self._set_state("starting")
                self.runner.start()  # put the agent back the way it was
            return
        self._set_update_status("Installing the update; GoPro Agent will open again in a moment...")
        self.after(300, self._destroy)

    def _show_release_notes(self) -> None:
        r = self.updater.result
        if r is None or not r.release_notes:
            return
        win = tk.Toplevel(self)
        win.title(f"What's new in {APP_NAME} {r.latest}")
        win.geometry("560x360")
        text = ScrolledText(win, wrap="word", font=("Segoe UI", 10), borderwidth=0)
        text.pack(fill="both", expand=True, padx=10, pady=10)
        when = f"Released {r.released_at[:10]}\n\n" if r.released_at else "\n"
        text.insert("1.0", f"Version {r.latest}\n{when}{r.release_notes}")
        text.configure(state="disabled")
        ttk.Button(win, text="Close", command=win.destroy).pack(pady=(0, 10))

    def _refresh_info(self) -> None:
        if self.agent_state == "running":
            srv = sys.modules.get("agent_server")
            with contextlib.suppress(Exception):
                text = f"Cameras: {len(srv.manager.cameras)}    Recording: {srv.manager.state}"
                # Recomputed every 5 s (it's a single statvfs call) so the
                # window always shows current free space.
                self._disk_tick = (getattr(self, "_disk_tick", 0) + 1) % 5
                if self._disk_tick == 1 or not hasattr(self, "_disk_text"):
                    import retention

                    st = retention.disk_status(RECORDINGS_DIR, srv.manager.settings)
                    flag = {"ok": "", "warning": "  (LOW)", "critical": "  (FULL - recording blocked)"}[st["level"]]
                    self._disk_text = f"    Disk free: {st['freeGB']} GB{flag}"
                self.info_var.set(text + self._disk_text)
        if not self._dead:
            self.after(1000, self._refresh_info)


def _no_gui_reason() -> str | None:
    """Why the window can't be shown here, or None if it can."""
    if TK_IMPORT_ERROR is not None:
        return f"window support (tkinter/Tk) is not available on this system ({TK_IMPORT_ERROR})"
    if sys.platform.startswith("linux") and not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        return "no graphical display (DISPLAY/WAYLAND_DISPLAY not set)"
    return None


def self_test() -> int:
    """`GoProAgent --self-test`: imports everything the app needs, without
    opening a window or starting the server. Setup runs it on a new version
    BEFORE it replaces the installed one (installer.self_test)."""
    try:
        configure_ffmpeg()
        import agent_server  # noqa: F401
        import autostart  # noqa: F401
        import camera_manager  # noqa: F401
        import installer  # noqa: F401
        import retention  # noqa: F401
        from updater import apply, checker, controller  # noqa: F401
        from updater.trusted_keys import TRUSTED_KEYS

        if not TRUSTED_KEYS:
            raise RuntimeError("no trusted update signing keys")
        return 0
    except Exception:  # noqa: BLE001
        import traceback

        detail = traceback.format_exc()
        with contextlib.suppress(OSError):
            DATA_DIR.mkdir(parents=True, exist_ok=True)
            (DATA_DIR / "self-test.log").write_text(detail, encoding="utf-8")
        if sys.stdout is not None:
            print(detail)
        return 1


def _start_headless_updates(args: list[str]) -> None:
    """Headless mode has no Update Now button: check periodically and log
    what to do when an update exists."""
    from updater import checker
    from updater.controller import UpdateController

    def on_event(event: str, payload) -> None:
        if event == "checked" and payload.status == checker.AVAILABLE:
            import agent_info

            logger.warning("%s %s is available%s (installed: %s). Open the GoPro Agent window and click "
                           "Update Now, or download it from https://github.com/%s/releases/latest",
                           APP_NAME, payload.latest, " and REQUIRED" if payload.mandatory else "",
                           payload.installed, agent_info.GITHUB_REPOSITORY)

    try:
        ctl = UpdateController(notify=on_event)
        ctl.resolve_previous_update(_arg_value(args, "--after-update"), _arg_value(args, "--update-failed"))
        ctl.start_periodic()
    except Exception:  # noqa: BLE001 - updates must never stop the agent from running
        logger.exception("Update checks are unavailable")


def run_headless(reason: str = "") -> None:
    """Runs the agent without a window: logs to the console and agent.log;
    stop it with Ctrl+C."""
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    for h in list(root.handlers):
        root.removeHandler(h)
    if sys.stderr is not None:  # None in a windowed exe
        ch = logging.StreamHandler()
        ch.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%H:%M:%S"))
        root.addHandler(ch)
    with contextlib.suppress(OSError):
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        fh = logging.handlers.RotatingFileHandler(
            DATA_DIR / "agent.log", maxBytes=1_000_000, backupCount=3, encoding="utf-8"
        )
        fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s [%(name)s] %(message)s"))
        root.addHandler(fh)
    if reason:
        logger.info("Running without a window: %s. Press Ctrl+C to stop.", reason)
    configure_ffmpeg()
    _start_headless_updates(sys.argv[1:])
    import agent_server  # after configure_ffmpeg(), which sets FFMPEG_PATH

    agent_server.main()


def _file_logging_only() -> None:
    """Logging for the short-lived install/uninstall step: agent.log + console."""
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    with contextlib.suppress(OSError):
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        fh = logging.handlers.RotatingFileHandler(
            DATA_DIR / "agent.log", maxBytes=1_000_000, backupCount=3, encoding="utf-8"
        )
        fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s [%(name)s] %(message)s"))
        root.addHandler(fh)
    if sys.stderr is not None:
        root.addHandler(logging.StreamHandler())


def notify(message: str, error: bool = False) -> None:
    """Tells the person who double-clicked the file what happened: a dialog
    if a window is possible, otherwise the terminal."""
    if sys.stdout is not None:
        print(message)
    if "--quiet" not in sys.argv[1:] and _no_gui_reason() is None:
        with contextlib.suppress(Exception):
            from tkinter import messagebox

            root = tk.Tk()
            root.withdraw()
            (messagebox.showerror if error else messagebox.showinfo)(APP_NAME, message, parent=root)
            root.destroy()


def handle_uninstall(args: list[str]) -> bool:
    """`GoProAgent --uninstall` (also what Windows "Apps & features" runs).
    Installing is done by the Setup program (setup_main.py)."""
    if "--uninstall" not in args:
        return False
    import installer

    _file_logging_only()
    try:
        notify(installer.uninstall())
    except Exception as exc:  # noqa: BLE001
        logger.exception("Uninstall failed")
        notify(f"Uninstall failed: {exc}", error=True)
    return True


def main() -> None:
    args = sys.argv[1:]
    if "--self-test" in args:
        sys.exit(self_test())
    if "--version" in args:
        from version import __version__

        print(f"{APP_NAME} {__version__}")
        return
    if getattr(sys, "frozen", False) and os.name != "nt":
        # Programs we start (ffmpeg, systemctl, xdg-open) must not inherit the
        # bundled-library path. This process already loaded its libraries.
        import installer

        installer.sanitize_process_env()
    import autostart

    if autostart.handle_cli(args):
        return
    if handle_uninstall(args):
        return
    if "--headless" in args:
        run_headless("--headless was given")
        return
    reason = _no_gui_reason()
    if reason is None:
        if os.name == "nt":
            with contextlib.suppress(Exception):
                import ctypes

                ctypes.windll.shcore.SetProcessDpiAwareness(1)  # crisp text on high-DPI screens
        try:
            app = App()
        except tk.TclError as exc:  # display set but unusable (e.g. stale SSH forwarding)
            reason = f"could not open a window ({exc})"
        else:
            app.mainloop()
            return
    if not _has_terminal():
        # Opened from a menu/desktop icon but no window is possible: don't run
        # an invisible server nobody can stop. Say why and exit.
        _file_logging_only()
        logger.error("GoPro Agent could not open its window: %s. Not starting. "
                     "To run without a window, use a terminal: GoProAgent --headless", reason)
        return
    run_headless(reason)


def _has_terminal() -> bool:
    with contextlib.suppress(Exception):
        return bool(sys.stdin and sys.stdin.isatty())
    return False


if __name__ == "__main__":
    main()