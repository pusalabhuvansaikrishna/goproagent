"""'Test camera' window for the GoPro agent's desktop launcher.

Pick a connected camera, press "Start preview" and see its live feed, plus
its battery / charging / free-space status. Handy for checking a camera and
cable are working without opening the web app.

It talks to the running agent over plain HTTP only (nothing here touches
the agent's internals), using:
    GET  /cameras                          camera list
    GET  /cameras/<id>/status              battery / charging / storage (MB)
    POST /cameras/<id>/preview/start|stop  start / stop the preview
    GET  /stream/<id>                      MJPEG feed, decoded here with Pillow

Requires Pillow (pip install pillow). The preview itself also needs ffmpeg,
which the launcher already points the agent at.

Use from launcher.py:
    from camera_test_window import open_camera_test
    open_camera_test(root, "http://127.0.0.1:8787")

Or run on its own while the agent is running:  python camera_test_window.py
"""

from __future__ import annotations

import io
import json
import queue
import threading
import time
import tkinter as tk
import urllib.error
import urllib.request
from tkinter import ttk
from urllib.parse import quote

from PIL import Image, ImageOps, ImageTk

DEFAULT_BASE_URL = "http://127.0.0.1:8787"
VIEW_SIZE = (640, 360)
FIRST_FRAME_TIMEOUT_S = 20.0   # warn if no picture after this long
STREAM_READ_TIMEOUT_S = 30.0   # socket timeout while reading the feed
STATUS_REFRESH_S = 15.0        # battery/storage refresh while previewing


class AgentError(Exception):
    """A problem talking to the agent (message is safe to show the user)."""


def _http_error_message(exc: urllib.error.HTTPError) -> str:
    try:
        msg = json.loads(exc.read()).get("error")
    except Exception:  # noqa: BLE001
        msg = None
    return msg or f"Agent returned HTTP {exc.code}"


def _call(method: str, url: str, timeout: float = 20.0) -> dict | list:
    req = urllib.request.Request(
        url,
        method=method,
        data=b"{}" if method == "POST" else None,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read()
    except urllib.error.HTTPError as exc:
        raise AgentError(_http_error_message(exc)) from None
    except (urllib.error.URLError, OSError) as exc:
        raise AgentError(f"Can't reach the agent ({exc}). Is it running?") from None
    return json.loads(body) if body else {}


def iter_jpeg_frames(stream, chunk_size: int = 65536, max_buffer: int = 8 * 1024 * 1024):
    """Yields each complete JPEG (bytes) found in an MJPEG byte stream.
    Splits on the JPEG start/end markers rather than parsing multipart
    boundaries, which is simpler and tolerant of boundary quirks."""
    read = getattr(stream, "read1", None) or stream.read
    buf = bytearray()
    while True:
        data = read(chunk_size)
        if not data:
            return
        buf += data
        while True:
            start = buf.find(b"\xff\xd8")
            if start < 0:
                del buf[:-1]  # keep 1 byte in case a marker straddles two chunks
                break
            end = buf.find(b"\xff\xd9", start + 2)
            if end < 0:
                if start > 0:
                    del buf[:start]
                break
            yield bytes(buf[start:end + 2])
            del buf[:end + 2]
        if len(buf) > max_buffer:
            buf.clear()


def _format_status(s: dict) -> str:
    parts = []
    if s.get("batteryPercent") is not None:
        text = f"Battery {s['batteryPercent']}%"
        if s.get("isCharging"):
            text += " (charging)"
        parts.append(text)
    if s.get("storageRemainingMB") is not None:
        parts.append(f"{s['storageRemainingMB']:,.0f} MB free")
    return "   |   ".join(parts)


class _Session:
    """One preview run. Each Start creates a new one, so a slow thread from
    an earlier run can never touch the current one."""

    def __init__(self, camera_id: str) -> None:
        self.camera_id = camera_id
        self.stop_event = threading.Event()
        self.started = time.monotonic()
        self.got_frame = False
        self.warned = False


class CameraTestWindow:
    def __init__(self, parent: tk.Misc, base_url: str = DEFAULT_BASE_URL) -> None:
        self.base = base_url.rstrip("/")
        self._closed = False
        self._session: _Session | None = None
        self._stopping = False
        self._cameras: dict[str, str] = {}  # combobox label -> camera id
        self._photo: ImageTk.PhotoImage | None = None
        self._latest: Image.Image | None = None
        self._latest_lock = threading.Lock()
        self._ui: queue.Queue = queue.Queue()  # callbacks from worker threads

        self.top = tk.Toplevel(parent)
        self.top.title("Test camera")
        self.top.geometry("680x580")
        self.top.minsize(560, 480)
        self.top.protocol("WM_DELETE_WINDOW", self.close)
        self._build()
        self.refresh_cameras()
        self.top.after(40, self._pump)

    # ---- layout
    def _build(self) -> None:
        pad = {"padx": 12}

        row = ttk.Frame(self.top)
        row.pack(fill="x", pady=(12, 6), **pad)
        ttk.Label(row, text="Camera:").pack(side="left")
        self.combo = ttk.Combobox(row, state="readonly", width=42)
        self.combo.pack(side="left", padx=8, fill="x", expand=True)
        self.combo.bind("<<ComboboxSelected>>", lambda _e: self._fetch_status_once())
        self.refresh_btn = ttk.Button(row, text="Refresh", command=self.refresh_cameras)
        self.refresh_btn.pack(side="left")

        row2 = ttk.Frame(self.top)
        row2.pack(fill="x", pady=(0, 6), **pad)
        self.start_btn = ttk.Button(row2, text="Start preview", command=self.start)
        self.start_btn.pack(side="left")
        self.stop_btn = ttk.Button(row2, text="Stop preview", command=self.stop, state="disabled")
        self.stop_btn.pack(side="left", padx=(8, 0))

        self.info_var = tk.StringVar()
        ttk.Label(self.top, textvariable=self.info_var, font=("Segoe UI", 10, "bold")).pack(
            anchor="w", **pad
        )

        frame = tk.Frame(self.top, width=VIEW_SIZE[0], height=VIEW_SIZE[1], bg="black")
        frame.pack(pady=8)
        frame.pack_propagate(False)
        self.view = tk.Label(frame, text="No preview", bg="black", fg="#9a9a9a")
        self.view.pack(fill="both", expand=True)

        self.msg_var = tk.StringVar()
        ttk.Label(self.top, textvariable=self.msg_var, wraplength=640, justify="left").pack(
            anchor="w", **pad
        )

    # ---- helpers
    def _post(self, fn, *args) -> None:
        """Run fn(*args) on the Tk thread (safe to call from any thread)."""
        self._ui.put((fn, args))

    def _set_msg(self, text: str) -> None:
        self.msg_var.set(text)

    def _show_placeholder(self) -> None:
        self._photo = None
        with self._latest_lock:
            self._latest = None
        self.view.configure(image="", text="No preview")

    def _set_idle_buttons(self) -> None:
        self.start_btn.state(["!disabled"])
        self.stop_btn.state(["disabled"])
        self.combo.state(["!disabled", "readonly"])
        self.refresh_btn.state(["!disabled"])

    def _set_running_buttons(self) -> None:
        self.start_btn.state(["disabled"])
        self.stop_btn.state(["!disabled"])
        self.combo.state(["disabled"])
        self.refresh_btn.state(["disabled"])

    def _pump(self) -> None:
        while True:
            try:
                fn, args = self._ui.get_nowait()
            except queue.Empty:
                break
            try:
                fn(*args)
            except Exception:  # noqa: BLE001 - never let one callback kill the loop
                pass

        with self._latest_lock:
            img, self._latest = self._latest, None
        s = self._session
        if img is not None and s is not None and not self._closed:
            self._photo = ImageTk.PhotoImage(img)
            self.view.configure(image=self._photo, text="")
            if not s.got_frame:
                s.got_frame = True
                self._set_msg("Live preview. Press Stop preview when you're done.")

        if s is not None and not s.got_frame and not s.warned and not self._stopping:
            if time.monotonic() - s.started > FIRST_FRAME_TIMEOUT_S:
                s.warned = True
                self._set_msg(
                    "No picture yet. Check the camera is awake and connected by USB, and see "
                    "the agent log for ffmpeg errors."
                )
        if not self._closed:
            self.top.after(40, self._pump)

    # ---- camera list / status
    def refresh_cameras(self) -> None:
        self._set_msg("Looking for cameras...")

        def work() -> None:
            try:
                cams = _call("GET", f"{self.base}/cameras", timeout=8)
                self._post(self._populate, cams, None)
            except AgentError as exc:
                self._post(self._populate, [], str(exc))

        threading.Thread(target=work, daemon=True).start()

    def _populate(self, cams: list, err: str | None) -> None:
        previous = self.combo.get()
        self._cameras = {}
        for cam in cams:
            label = f"{cam.get('name', 'GoPro')}  [{str(cam.get('id', ''))[-4:]}]"
            self._cameras[label] = cam["id"]
        labels = list(self._cameras)
        self.combo["values"] = labels
        if previous in self._cameras:
            self.combo.set(previous)
        elif labels:
            self.combo.current(0)
        else:
            self.combo.set("")

        if err:
            self._set_msg(err)
        elif not labels:
            self._set_msg(
                "No cameras found. Connect a GoPro by USB, set its USB Connection to "
                "'GoPro Connect', then press Refresh."
            )
        else:
            self._set_msg("Select a camera and press Start preview.")
            self._fetch_status_once()

    def _selected_id(self) -> str | None:
        return self._cameras.get(self.combo.get())

    def _fetch_status_once(self) -> None:
        cam_id = self._selected_id()
        if not cam_id or self._session is not None:
            return

        def work() -> None:
            try:
                text = _format_status(_call("GET", f"{self.base}/cameras/{quote(cam_id)}/status", timeout=6))
            except AgentError:
                text = ""
            self._post(self._set_info_if_idle, text)

        threading.Thread(target=work, daemon=True).start()

    def _set_info_if_idle(self, text: str) -> None:
        if self._session is None:
            self.info_var.set(text)

    # ---- preview control
    def start(self) -> None:
        cam_id = self._selected_id()
        if not cam_id:
            self._set_msg("Select a camera first (press Refresh if the list is empty).")
            return
        if self._session is not None or self._stopping:
            return
        s = _Session(cam_id)
        self._session = s
        self._set_running_buttons()
        self._show_placeholder()
        self.view.configure(text="Starting preview...")
        self._set_msg("Starting the camera's preview. This can take a few seconds.")
        threading.Thread(target=self._preview_worker, args=(s,), daemon=True).start()

    def _preview_worker(self, s: _Session) -> None:
        err: str | None = None
        cam = quote(s.camera_id)
        try:
            _call("POST", f"{self.base}/cameras/{cam}/preview/start", timeout=40)
            if s.stop_event.is_set():
                return
            threading.Thread(target=self._status_worker, args=(s,), daemon=True).start()

            try:
                resp = urllib.request.urlopen(f"{self.base}/stream/{cam}", timeout=STREAM_READ_TIMEOUT_S)
            except urllib.error.HTTPError as exc:
                raise AgentError(_http_error_message(exc)) from None
            with resp:
                for jpg in iter_jpeg_frames(resp):
                    if s.stop_event.is_set():
                        return
                    try:
                        img = Image.open(io.BytesIO(jpg))
                        img.load()
                        img = ImageOps.contain(img.convert("RGB"), VIEW_SIZE)
                    except Exception:  # noqa: BLE001 - skip one corrupt frame
                        continue
                    with self._latest_lock:
                        self._latest = img
            if not s.stop_event.is_set():
                err = "The preview stream ended."
        except AgentError as exc:
            err = str(exc)
        except (urllib.error.URLError, OSError) as exc:
            if not s.stop_event.is_set():
                err = f"Lost the preview stream ({exc})."
        finally:
            self._post(self._on_ended, s, err)

    def _status_worker(self, s: _Session) -> None:
        while not s.stop_event.is_set():
            try:
                text = _format_status(
                    _call("GET", f"{self.base}/cameras/{quote(s.camera_id)}/status", timeout=6)
                )
            except AgentError:
                text = ""
            self._post(self._set_info_for, s, text)
            s.stop_event.wait(STATUS_REFRESH_S)

    def _set_info_for(self, s: _Session, text: str) -> None:
        if s is self._session and text:
            self.info_var.set(text)

    def _on_ended(self, s: _Session, err: str | None) -> None:
        # Ended by itself (error, camera unplugged, agent stopped) -- not via Stop.
        if s is not self._session or self._stopping:
            return
        s.stop_event.set()
        self._session = None
        self._show_placeholder()
        self._set_idle_buttons()
        self._set_msg(err or "Preview stopped.")

    def stop(self) -> None:
        s = self._session
        if s is None or self._stopping:
            return
        self._stopping = True
        s.stop_event.set()
        self.start_btn.state(["disabled"])
        self.stop_btn.state(["disabled"])
        self._set_msg("Stopping preview...")

        def work() -> None:
            # Start stays disabled until this finishes, so a quick Stop -> Start
            # can never let a late "stop" cancel the new preview.
            try:
                _call("POST", f"{self.base}/cameras/{quote(s.camera_id)}/preview/stop", timeout=20)
            except AgentError:
                pass
            self._post(self._after_stop, s)

        threading.Thread(target=work, daemon=True).start()

    def _after_stop(self, s: _Session) -> None:
        if self._session is s:
            self._session = None
        self._stopping = False
        if self._closed:
            return
        self._show_placeholder()
        self._set_idle_buttons()
        self._set_msg("Preview stopped.")
        self._fetch_status_once()

    def close(self) -> None:
        global _instance
        if self._closed:
            return
        self._closed = True
        s = self._session
        if s is not None:
            s.stop_event.set()
            cam = quote(s.camera_id)
            base = self.base

            def stop_preview() -> None:
                try:
                    _call("POST", f"{base}/cameras/{cam}/preview/stop", timeout=10)
                except AgentError:
                    pass

            threading.Thread(target=stop_preview, daemon=True).start()
        if _instance is self:
            _instance = None
        try:
            self.top.destroy()
        except tk.TclError:
            pass


_instance: CameraTestWindow | None = None


def open_camera_test(parent: tk.Misc, base_url: str = DEFAULT_BASE_URL) -> CameraTestWindow:
    """Opens the window, or brings the existing one to the front."""
    global _instance
    if _instance is not None and not _instance._closed:
        _instance.top.deiconify()
        _instance.top.lift()
        _instance.top.focus_force()
        return _instance
    _instance = CameraTestWindow(parent, base_url)
    return _instance


if __name__ == "__main__":
    root = tk.Tk()
    root.withdraw()
    win = open_camera_test(root)
    win.top.protocol("WM_DELETE_WINDOW", lambda: (win.close(), root.destroy()))
    root.mainloop()