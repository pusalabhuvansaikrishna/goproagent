"""Owns everything GoPro-related: discovering cameras over USB, keeping
per-camera connections open, and running the start/stop recording state
machine across all of them at once.

Supports both GoPro protocol generations transparently (Open GoPro for HERO9+,
legacy gpControl for older cameras) by delegating to a `BaseCameraDriver` from
`gopro_drivers.py`, chosen per-camera at connect time.

Camera add/remove detection
  mDNS reports a camera appearing, and disappearing only on a clean goodbye.
  `_poll_camera_health` actively pings every connected camera on a timer.

CHANGELOG (this revision -- web proxies)
  * After each clip is archived, a 1080p H.264 copy "<name>_web.mp4" is
    created next to it in the background (make_web_proxy). GoPro originals
    are HEVC 4K, which browsers usually show as a black screen.

CHANGELOG (previous revision -- connection stability)
  * A camera is only treated as disconnected after
    HEALTH_FAILURES_BEFORE_DISCONNECT consecutive missed health checks, with a
    recovery attempt (re-enabling wired control) on the way. Before, ONE slow
    answer tore the connection down and forced a reconnect.
  * Cameras with work in flight (archive download, photo capture, clip being
    streamed to the browser) are skipped by the health check -- `busy` counter.
    Downloads run after the state returns to "idle", so pings used to compete
    with them and could kill a healthy camera mid-transfer.
  * An mDNS "Removed" event is no longer trusted blindly: the camera is
    disconnected only if it also fails a reachability check.
  * Keep-alive ping every KEEP_ALIVE_INTERVAL_S while idle.
  * stop_recording uses the "finalizing" state and ALWAYS returns to "idle",
    even if finalizing fails.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import shutil
import sys
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Awaitable, Callable
from urllib.parse import quote

import aiohttp
import ifaddr
from zeroconf import ServiceStateChange
from zeroconf.asyncio import AsyncServiceBrowser, AsyncServiceInfo, AsyncZeroconf

import retention
from agent_settings import StorageSettings, load_settings
from gopro_drivers import BaseCameraDriver, CameraUnreachable, detect_and_connect, probe_serial
from media_validation import check_mp4_structure, find_ffprobe, validate_clip

logger = logging.getLogger("gopro-agent.camera_manager")

MDNS_SERVICE_TYPE = "_gopro-web._tcp.local."
MDNS_RESOLVE_TIMEOUT_MS = 3000

RECORDINGS_DIR = retention.RECORDINGS_DIR  # ~/.signlanguage-agent/recordings
PHOTOS_STAGING_DIR = Path.home() / ".signlanguage-agent" / "photos"

RecordingState = str  # "idle" | "recording" | "finalizing"

# ---- Live preview settings ----
PREVIEW_UDP_PORT = 8554

# ---- Health monitoring ----
CAMERA_HEALTH_POLL_INTERVAL_S = 4.0
# Consecutive missed checks before a camera is declared gone (~12-20s). A
# busy camera can easily miss one or two.
HEALTH_FAILURES_BEFORE_DISCONNECT = 3
# The recovery attempt (re-enable wired control) runs on this failure count.
HEALTH_RECOVER_AT_FAILURE = 2
KEEP_ALIVE_INTERVAL_S = 20.0
# On an mDNS "Removed" event, how long to wait/retry before believing it.
MDNS_REMOVED_CONFIRM_TRIES = 3
MDNS_REMOVED_CONFIRM_DELAY_S = 1.5

# ---- Camera *connect* retry settings ----
CAMERA_CONNECT_MAX_IMMEDIATE_ATTEMPTS = 3
CAMERA_CONNECT_RETRY_BACKOFF_S = 1.5
# Background reconnects for a camera that won't accept wired control back
# off from every health poll (~4s) up to this, instead of hammering it.
CAMERA_RECONNECT_MAX_BACKOFF_S = 60.0
# The "check USB Connection = GoPro Connect" message is re-sent to the UI at
# most this often per camera while the problem persists.
CAMERA_ISSUE_RENOTIFY_S = 600.0

# ---- Camera status (battery / storage / charging) ----
STATUS_CACHE_TTL_S = 5.0

# ---- Web proxy (browser-playable copy of each recorded clip) ----
# Set to "veryfast" if conversion is too slow on the server.
WEB_PROXY_PRESET = "fast"
WEB_PROXY_CRF = "23"
# Skip proxy creation entirely by setting the environment variable
# GOPRO_AGENT_NO_PROXY=1.
WEB_PROXY_ENABLED = os.environ.get("GOPRO_AGENT_NO_PROXY") != "1"

FFMPEG_PATH = os.environ.get("FFMPEG_PATH") or shutil.which("ffmpeg")
if FFMPEG_PATH is None:
    logger.warning(
        "ffmpeg was not found on PATH -- live preview will fail until it's "
        "installed and on PATH, or the FFMPEG_PATH environment variable is "
        "set to its full path. Recording/download features are unaffected."
    )
else:
    logger.info("Using ffmpeg at: %s", FFMPEG_PATH)

# ---- Quick-look copy (what the review screen shows first) ----
# The review screen used to wait for the whole 4K clip to be copied AND
# converted before showing anything. GoPros already record a small H.264
# "LRV" file next to every clip; fetching that takes a moment and needs no
# conversion. Cameras/settings without one get a fast, low-quality conversion
# instead. Either way it is only for looking at the take: it is never uploaded.
QUICK_PREVIEW_SUFFIX = retention.LRV_SUFFIX
LRV_DOWNLOAD_TIMEOUT_S = 45.0
QUICK_PREVIEW_HEIGHT = "540"
# Decoding the 4K original is what makes the quick preview slow, so it is
# tried on the graphics chip first. ffmpeg's "-hwaccel auto" often ends up
# decoding in software, so the platform's decoder is named; software decoding
# is the fallback (a missing/unsupported GPU makes the first attempt fail
# within a second).
QUICK_PREVIEW_HWACCELS = {"win32": ["d3d11va"], "linux": ["vaapi"], "darwin": ["videotoolbox"]}.get(sys.platform, [])
_GOPRO_CLIP_RE = re.compile(r"^(?P<dir>.*/)?G[XH](?P<num>\d{6})\.MP4$", re.IGNORECASE)

MJPEG_BOUNDARY = "frame"
PREVIEW_SUBSCRIBER_QUEUE_SIZE = 1

# ---- Discovery without mDNS ----
# Over USB, an Open GoPro camera is 172.2X.1YZ.51 and the computer gets an
# address in the same /24 (XYZ = last 3 digits of the camera serial).
GOPRO_USB_ADDR_RE = re.compile(r"^172\.2\d\.1\d\d\.\d{1,3}$")
DIRECT_SCAN_INTERVAL_S = 8.0
DIRECT_PREFIX = "direct:"  # pseudo mDNS name for cameras found by the scan


def gopro_usb_camera_ips() -> list[str]:
    """Camera address (.51) for every local interface on a GoPro USB subnet."""
    ips = set()
    for adapter in ifaddr.get_adapters():
        for addr in adapter.ips:
            ip = addr.ip
            if isinstance(ip, str) and GOPRO_USB_ADDR_RE.match(ip) and not ip.endswith(".51"):
                ips.add(ip.rsplit(".", 1)[0] + ".51")
    return sorted(ips)


def usb_ip_for_serial(serial: str) -> str | None:
    digits = serial[-3:]
    return f"172.2{digits[0]}.1{digits[1]}{digits[2]}.51" if len(digits) == 3 and digits.isdigit() else None


def lrv_camera_path(camera_path: str) -> str | None:
    """"100GOPRO/GX010001.MP4" -> "100GOPRO/GL010001.LRV": the low-resolution
    H.264 file a GoPro records next to each clip. None for other names."""
    m = _GOPRO_CLIP_RE.match(camera_path or "")
    return f"{m.group('dir') or ''}GL{m.group('num')}.LRV" if m else None


async def make_web_proxy(src: Path) -> Path | None:
    """Creates <name>_web.mp4 (1080p H.264 + AAC) next to a downloaded clip so
    browsers can play it. Converts into a temp file first and renames it on
    success, so an interrupted conversion never leaves a broken stub that
    later runs would mistake for a finished proxy. Returns the proxy path, or
    None if nothing was created."""
    return await _convert(
        src, "_web", "web proxy",
        ["-map", "0:v:0", "-map", "0:a:0?",
         "-vf", "scale=1920:1080",
         "-c:v", "libx264", "-preset", WEB_PROXY_PRESET, "-crf", WEB_PROXY_CRF,
         "-pix_fmt", "yuv420p",
         "-c:a", "aac"],
    )


async def make_quick_preview(src: Path) -> Path | None:
    """Creates <name>_lrv.mp4: a small, fast, low-quality copy for the review
    screen, for clips whose camera had no LRV file to fetch. Tuned for speed
    only (hardware decoding when available, 540p, no audio, fastest preset):
    it finishes well before the web proxy."""
    return await _convert(
        src, "_lrv", "quick preview",
        ["-map", "0:v:0", "-an",
         "-vf", f"scale=-2:{QUICK_PREVIEW_HEIGHT}:flags=fast_bilinear",
         "-c:v", "libx264", "-preset", "ultrafast", "-crf", "30",
         "-pix_fmt", "yuv420p"],
        input_attempts=[["-hwaccel", name] for name in QUICK_PREVIEW_HWACCELS] + [[]],
    )


async def _convert(src: Path, tag: str, what: str, output_args: list[str],
                   input_attempts: list[list[str]] | None = None) -> Path | None:
    """`input_attempts`: ffmpeg options placed before the input, tried in
    order until one conversion succeeds (default: one attempt, no options)."""
    if not WEB_PROXY_ENABLED:
        return None
    if FFMPEG_PATH is None:
        logger.warning("Cannot create %s for %s: ffmpeg not found", what, src)
        return None
    if src.suffix.lower() != ".mp4" or src.stem.endswith(("_web", "_lrv")):
        return None

    dest = src.with_name(f"{src.stem}{tag}.mp4")
    if dest.exists() and dest.stat().st_size > 1024:
        return dest

    tmp = src.with_name(f"{src.stem}{tag}.tmp.mp4")
    proc: asyncio.subprocess.Process | None = None
    try:
        logger.info("Creating %s for %s ...", what, src.name)
        started = time.monotonic()
        attempts = input_attempts or [[]]
        for number, input_args in enumerate(attempts, start=1):
            proc = await asyncio.create_subprocess_exec(
                FFMPEG_PATH,
                "-nostdin", "-y", "-loglevel", "error",
                *input_args,
                "-i", str(src),
                *output_args,
                "-movflags", "+faststart",
                "-f", "mp4",
                str(tmp),
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
            )
            _, err = await proc.communicate()
            if proc.returncode == 0 and tmp.exists() and tmp.stat().st_size > 1024:
                tmp.replace(dest)
                logger.info("Created %s %s in %.1fs", what, dest, time.monotonic() - started)
                return dest
            if number < len(attempts):
                logger.info("%s for %s: '%s' did not work on this computer, trying without it",
                            what.capitalize(), src.name, " ".join(input_args))
                continue
            logger.error(
                "%s for %s failed (exit %s): %s",
                what.capitalize(), src, proc.returncode, err.decode(errors="replace")[-500:],
            )
        return None
    except asyncio.CancelledError:
        # Agent is stopping: don't leave ffmpeg running in the background.
        if proc is not None and proc.returncode is None:
            with contextlib.suppress(Exception):
                proc.kill()
        raise
    except Exception:  # noqa: BLE001
        logger.exception("%s for %s failed", what.capitalize(), src)
        return None
    finally:
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)


@dataclass
class Segment:
    """One finalized clip from one camera, from one recording attempt.
    `index` is the attempt index, shared across every camera in that attempt."""

    index: int
    camera_id: str
    camera_path: str  # e.g. "100GOPRO/GX010001.MP4"
    filename: str
    local_path: Path | None = None
    downloaded: bool = False
    error: str | None = None


@dataclass
class ManagedCamera:
    serial: str
    driver: BaseCameraDriver
    name: str
    ip: str
    mdns_name: str
    # Number of operations currently using the camera (download, photo,
    # clip streaming). The health check leaves a busy camera alone.
    busy: int = 0
    health_failures: int = 0
    last_keep_alive: float = 0.0


@dataclass
class TakeSession:
    take_id: str
    segments: dict[str, list[Segment]] = field(default_factory=dict)
    next_attempt_index: int = 0


@dataclass
class PreviewSession:
    camera_id: str
    process: asyncio.subprocess.Process
    reader_task: asyncio.Task | None = None
    subscribers: set[asyncio.Queue] = field(default_factory=set)


class CameraManager:
    """Callers provide `on_event` to receive state changes/camera list
    updates/completion events without this class knowing anything about
    WebSockets or HTTP -- that's `agent_server.py`'s job."""

    def __init__(self, on_event: Callable[[dict], Awaitable[None]]) -> None:
        self._on_event = on_event
        self.cameras: dict[str, ManagedCamera] = {}
        self._connecting: set[str] = set()
        self._known_but_unconnected: dict[str, str] = {}
        self._lock = asyncio.Lock()

        self.state: RecordingState = "idle"
        self._take: TakeSession | None = None
        self._current_attempt_index: int = -1
        self._current_attempt_camera_ids: set[str] = set()

        self.last_recording_complete_event: dict | None = None

        self._azc: AsyncZeroconf | None = None
        self._browser: AsyncServiceBrowser | None = None
        self._session: aiohttp.ClientSession | None = None

        self._health_poll_task: asyncio.Task | None = None
        self._status_cache: dict[str, tuple[float, dict]] = {}

        self._preview_transition_lock = asyncio.Lock()
        self._preview: PreviewSession | None = None

        # Background web-proxy conversions (kept so tasks aren't garbage
        # collected mid-run and can be cancelled on shutdown).
        self._proxy_tasks: set[asyncio.Task] = set()
        # (camera_id, clip filename) for clips whose download/proxy is still
        # in progress, so the stream route can wait for them instead of
        # hitting the camera (which is busy being downloaded from).
        self._pending_proxy: set[tuple[str, str]] = set()
        # (take_id, camera_id, clip stem) currently being copied off a camera.
        self._downloading: set[tuple[str, str, str]] = set()

        # Storage: retention cleanup + free-space checks (see retention.py).
        self.settings: StorageSettings = load_settings()
        self.ffprobe_path = find_ffprobe(FFMPEG_PATH)
        self.last_disk_status: dict | None = None
        self._housekeeping_task: asyncio.Task | None = None
        self._cleanup_lock = asyncio.Lock()

        # Cameras that keep refusing wired control: failure count, when to
        # retry next, and when the UI was last told.
        self._connect_failures: dict[str, int] = {}
        self._next_connect_at: dict[str, float] = {}
        self._issue_notified_at: dict[str, float] = {}

        # Discovery without mDNS (see _scan_direct).
        self._last_direct_scan = 0.0
        self._direct_scanning = False
        self._direct_ips_seen: set[str] = set()
        self._direct_unanswered: set[str] = set()

        RECORDINGS_DIR.mkdir(parents=True, exist_ok=True)
        PHOTOS_STAGING_DIR.mkdir(parents=True, exist_ok=True)

    # ---------------- helpers ----------------

    @staticmethod
    @contextlib.contextmanager
    def _activity(cam: ManagedCamera):
        """Marks a camera as busy so the health check leaves it alone."""
        cam.busy += 1
        try:
            yield
        finally:
            cam.busy = max(0, cam.busy - 1)

    async def _confirm_reachable(self, cam: ManagedCamera, tries: int = 2, delay_s: float = 1.0) -> bool:
        """True if the camera answers (a few tries). A busy camera counts as alive."""
        for i in range(tries):
            if cam.busy:
                return True
            try:
                if await cam.driver.is_reachable():
                    return True
            except Exception:  # noqa: BLE001
                pass
            if i < tries - 1:
                await asyncio.sleep(delay_s)
        return False

    # ---------------- storage: disk checks, retention, failures ----------------

    async def check_disk(self, context: str) -> dict:
        """Reads free space on the recordings volume, logs it, and tells the UI
        ("storageStatus" event, plus a "warning" event when low)."""
        status = await asyncio.to_thread(retention.disk_status, RECORDINGS_DIR, self.settings)
        previous = (self.last_disk_status or {}).get("level")
        self.last_disk_status = status
        log = logger.info if status["level"] == "ok" else logger.warning
        log("Disk check (%s): %s GB free on the recordings volume [%s; refuse below %g GB, warn below %g GB]",
            context, status["freeGB"], status["level"], self.settings.min_free_gb, self.settings.warn_free_gb)
        await self._on_event({"type": "storageStatus", **status})
        if status["level"] != "ok" and (status["level"] != previous or context == "start recording"):
            await self._on_event({"type": "warning", "message": retention.disk_message(status)})
        return status

    def _busy_snapshot(self) -> retention.IsBusy:
        """Freezes what is in flight right now, so cleanup (running on a worker
        thread) never touches a clip that is recording, downloading or converting."""
        active_take = self._take.take_id if (self._take and self.state != "idle") else None
        downloading = set(self._downloading)
        pending = {(cid, retention.clip_stem(name)) for cid, name in self._pending_proxy}

        def is_busy(take_id: str, camera_id: str, stem: str) -> bool:
            return (
                take_id == active_take
                or (take_id, camera_id, stem) in downloading
                or (camera_id, stem) in pending
            )

        return is_busy

    async def run_cleanup(self, only_takes: set[str] | None = None) -> retention.CleanupReport:
        async with self._cleanup_lock:
            return await asyncio.to_thread(
                retention.run_cleanup, RECORDINGS_DIR, self.settings,
                is_busy=self._busy_snapshot(), only_takes=only_takes,
            )

    async def _housekeeping_loop(self) -> None:
        """Cleanup + disk check once at startup, then every cleanup_interval_min."""
        logger.info(
            "Retention: keep_originals_days=%g, keep_failed_days=%g, cleanup every %g min%s",
            self.settings.keep_originals_days, self.settings.keep_failed_days,
            self.settings.cleanup_interval_min, " (DRY RUN -- nothing is deleted)" if self.settings.cleanup_dry_run else "",
        )
        logger.info("Clip validation: %s", f"ffprobe at {self.ffprobe_path}" if self.ffprobe_path
                    else "ffprobe not found -- MP4 structure check only")
        context = "startup"
        while True:
            try:
                await self.run_cleanup()
                await self.check_disk(context)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                logger.exception("Storage housekeeping failed (will retry next interval)")
            context = "periodic"
            await asyncio.sleep(max(60.0, self.settings.cleanup_interval_min * 60))

    async def mark_uploaded(self, take_id: str, clips: list[tuple[str, str]]) -> dict:
        """Called when the web app reports the backend accepted these clips.
        Writes the markers, then cleans that take right away."""
        result = await asyncio.to_thread(retention.mark_uploaded, RECORDINGS_DIR, take_id, clips)
        if result["marked"]:
            report = await self.run_cleanup(only_takes={take_id})
            result["freedBytes"] = report.bytes_freed
            result["dryRun"] = report.dry_run
        return result

    async def storage_info(self) -> dict:
        status = await self.check_disk("status request")
        size = await asyncio.to_thread(retention.folder_size, RECORDINGS_DIR)
        return {
            "recordingsDir": str(RECORDINGS_DIR),
            "recordingsBytes": size,
            "recordingsGB": round(size / 1024 ** 3, 1),
            "disk": status,
            "settings": {
                "keepOriginalsDays": self.settings.keep_originals_days,
                "keepFailedDays": self.settings.keep_failed_days,
                "minFreeGB": self.settings.min_free_gb,
                "warnFreeGB": self.settings.warn_free_gb,
                "downloadMinFreeGB": self.settings.download_min_free_gb,
                "cleanupIntervalMin": self.settings.cleanup_interval_min,
                "cleanupDryRun": self.settings.cleanup_dry_run,
            },
        }

    async def _report_clip_failure(self, take_id: str, seg: Segment) -> None:
        """Flags a failed clip in the UI: updates the stored recordingComplete
        event (resent to browsers that reconnect) and sends "clipFailed" plus a
        plain "error" message."""
        ev = self.last_recording_complete_event
        if ev is not None and ev.get("takeId") == take_id:
            for entry in ev["previews"].get(seg.camera_id, []):
                if entry["index"] == seg.index and entry["filename"] == seg.filename:
                    entry["error"] = seg.error
        cam = self.cameras.get(seg.camera_id)
        cam_name = cam.name if cam else f"GoPro (...{seg.camera_id[-4:]})"
        await self._on_event({
            "type": "clipFailed", "takeId": take_id, "attemptIndex": seg.index,
            "cameraId": seg.camera_id, "filename": seg.filename, "error": seg.error,
        })
        await self._on_event({
            "type": "error",
            "message": f"Recording {seg.filename or '(unknown clip)'} from {cam_name} failed: {seg.error}",
        })

    # ---------------- discovery ----------------

    async def _log_ffmpeg_stderr(self, session: PreviewSession) -> None:
        assert session.process.stderr is not None
        async for line in session.process.stderr:
            logger.info("[ffmpeg %s] %s", session.camera_id, line.decode(errors="replace").rstrip())

    def _on_service_state_change(self, zeroconf, service_type, name, state_change) -> None:
        serial = name.split(".")[0]
        if state_change is ServiceStateChange.Added:
            asyncio.create_task(self._connect_camera(serial, name))
        elif state_change is ServiceStateChange.Removed:
            asyncio.create_task(self._handle_mdns_removed(serial))

    async def _handle_mdns_removed(self, serial: str) -> None:
        """mDNS 'Removed' can fire spuriously (expired records, network
        hiccup). Only disconnect if the camera really stopped answering."""
        async with self._lock:
            cam = self.cameras.get(serial)
        if cam is None:
            await self._disconnect_camera(serial)  # just cleans up retry bookkeeping
            return
        if cam.busy:
            logger.info("mDNS removed %s while busy -- ignoring (health check will decide)", cam.name)
            return
        if await self._confirm_reachable(cam, MDNS_REMOVED_CONFIRM_TRIES, MDNS_REMOVED_CONFIRM_DELAY_S):
            logger.info("mDNS reported %s removed but it still responds -- keeping connection", cam.name)
            return
        async with self._lock:
            still_current = self.cameras.get(serial) is cam
        if still_current:
            await self._disconnect_camera(serial)

    async def start_discovery(self) -> None:
        self._session = aiohttp.ClientSession()
        try:
            self._azc = AsyncZeroconf()
            self._browser = AsyncServiceBrowser(
                self._azc.zeroconf, MDNS_SERVICE_TYPE, handlers=[self._on_service_state_change]
            )
            logger.info("Watching for GoPros via mDNS and USB network scan...")
        except Exception as exc:  # noqa: BLE001
            # e.g. no multicast-capable interface, or port 5353 unusable.
            logger.warning("mDNS unavailable (%s) -- finding cameras by USB network scan only", exc)
            self._azc = None
            self._browser = None
        self._health_poll_task = asyncio.create_task(self._poll_camera_health())
        self._housekeeping_task = asyncio.create_task(self._housekeeping_loop())
        asyncio.create_task(self._scan_direct())

    async def stop_discovery(self) -> None:
        for attr in ("_health_poll_task", "_housekeeping_task"):
            task = getattr(self, attr)
            if task is not None:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
                setattr(self, attr, None)

        # Stop any web-proxy conversions still running (temp files are cleaned up).
        proxy_tasks = list(self._proxy_tasks)
        for t in proxy_tasks:
            t.cancel()
        if proxy_tasks:
            await asyncio.gather(*proxy_tasks, return_exceptions=True)
        self._proxy_tasks.clear()

        if self._browser:
            await self._browser.async_cancel()
        if self._azc:
            await self._azc.async_close()
        async with self._lock:
            cams = list(self.cameras.values())
            self.cameras.clear()
            self._known_but_unconnected.clear()
            self._status_cache.clear()
        for cam in cams:
            with contextlib.suppress(Exception):
                await cam.driver.close()
        if self._preview is not None:
            with contextlib.suppress(Exception):
                await self.stop_preview(self._preview.camera_id)
        if self._session:
            await self._session.close()
            self._session = None

    async def _check_camera(self, cam: ManagedCamera) -> None:
        """One health check for one camera, with failure tolerance."""
        try:
            ok = await cam.driver.is_reachable()
        except Exception:  # noqa: BLE001
            logger.exception("is_reachable() raised for %s -- treating as a miss", cam.name)
            ok = False

        if ok:
            if cam.health_failures:
                logger.info("Camera %s is responding again", cam.name)
            cam.health_failures = 0
            now = time.monotonic()
            if now - cam.last_keep_alive >= KEEP_ALIVE_INTERVAL_S:
                cam.last_keep_alive = now
                with contextlib.suppress(Exception):
                    await cam.driver.keep_alive()
            return

        # The camera may have become busy (or a take may have started) while we pinged.
        if cam.busy or self.state != "idle":
            return

        cam.health_failures += 1
        logger.warning(
            "Camera %s missed health check %d/%d",
            cam.name, cam.health_failures, HEALTH_FAILURES_BEFORE_DISCONNECT,
        )

        if cam.health_failures == HEALTH_RECOVER_AT_FAILURE:
            try:
                recovered = await cam.driver.try_recover()
            except Exception:  # noqa: BLE001
                recovered = False
            if recovered:
                logger.info("Camera %s recovered after re-enabling wired control", cam.name)
                cam.health_failures = 0
                return

        if cam.health_failures >= HEALTH_FAILURES_BEFORE_DISCONNECT:
            async with self._lock:
                still_current = self.cameras.get(cam.serial) is cam
            if still_current:
                logger.warning(
                    "Camera %s stopped responding for %d consecutive checks -- "
                    "treating as disconnected (likely unplugged)",
                    cam.name, cam.health_failures,
                )
                await self._disconnect_camera(cam.serial)

    async def _poll_camera_health(self) -> None:
        """Runs for the lifetime of the agent. Every
        CAMERA_HEALTH_POLL_INTERVAL_S: checks every idle (non-busy) camera, and
        re-attempts connection for any camera in `_known_but_unconnected`.
        Skipped entirely while a take is in progress."""
        try:
            while True:
                await asyncio.sleep(CAMERA_HEALTH_POLL_INTERVAL_S)

                if self.state != "idle":
                    continue

                async with self._lock:
                    cams = [c for c in self.cameras.values() if c.busy == 0]

                if cams:
                    results = await asyncio.gather(
                        *(self._check_camera(c) for c in cams), return_exceptions=True
                    )
                    for cam, result in zip(cams, results):
                        if isinstance(result, Exception):
                            logger.error("Health check crashed for %s: %r", cam.name, result)

                async with self._lock:
                    pending = dict(self._known_but_unconnected)
                now = time.monotonic()
                for serial, mdns_name in pending.items():
                    async with self._lock:
                        already_handled = serial in self.cameras or serial in self._connecting
                    if now < self._next_connect_at.get(serial, 0.0):
                        continue  # backing off a camera that keeps refusing wired control
                    if not already_handled:
                        asyncio.create_task(self._connect_camera(serial, mdns_name))

                if not self._direct_scanning and time.monotonic() - self._last_direct_scan >= DIRECT_SCAN_INTERVAL_S:
                    asyncio.create_task(self._scan_direct())
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Camera health poll loop crashed -- live disconnect detection is now off")

    async def _scan_direct(self) -> None:
        """Discovery WITHOUT mDNS: finds GoPro USB networks on this computer's
        own interfaces and asks the camera at .51 for its serial. Catches
        cameras whose mDNS announcements are blocked (Windows treats the new
        USB network as "Public" and its firewall drops mDNS; some Linux
        firewalls do the same)."""
        if self._direct_scanning:
            return
        self._direct_scanning = True
        try:
            await self._scan_direct_once()
        finally:
            self._direct_scanning = False
            self._last_direct_scan = time.monotonic()

    async def _scan_direct_once(self) -> None:
        try:
            ips = await asyncio.to_thread(gopro_usb_camera_ips)
        except Exception:  # noqa: BLE001
            logger.exception("Could not list network interfaces for USB camera discovery")
            return
        found = set(ips)
        for ip in sorted(found - self._direct_ips_seen):
            logger.info("GoPro USB network found: camera expected at %s", ip)
        for ip in sorted(self._direct_ips_seen - found):
            logger.info("GoPro USB network for %s is gone (camera unplugged or switched off)", ip)
            self._direct_unanswered.discard(ip)
        self._direct_ips_seen = found

        async with self._lock:
            connected_ips = {c.ip for c in self.cameras.values()}
        assert self._session is not None
        now = time.monotonic()
        for ip in ips:
            if ip in connected_ips:
                continue
            serial = await probe_serial(self._session, ip)
            if serial is None:
                if ip not in self._direct_unanswered:
                    self._direct_unanswered.add(ip)
                    logger.warning(
                        "A GoPro USB network is up but the camera at %s doesn't answer. Check the camera's "
                        "Preferences > Connections > USB Connection is set to 'GoPro Connect', then "
                        "reconnect the cable.", ip,
                    )
                continue
            self._direct_unanswered.discard(ip)
            async with self._lock:
                skip = serial in self.cameras or serial in self._connecting
            if skip or now < self._next_connect_at.get(serial, 0.0):
                continue
            logger.info("Found GoPro (...%s) at %s without mDNS -- connecting directly", serial[-4:], ip)
            asyncio.create_task(self._connect_camera(serial, DIRECT_PREFIX + ip))

    async def _resolve_ip(self, mdns_name: str) -> str | None:
        if mdns_name.startswith(DIRECT_PREFIX):
            return mdns_name[len(DIRECT_PREFIX):]
        if self._azc is None:
            return None
        info = AsyncServiceInfo(MDNS_SERVICE_TYPE, mdns_name)
        addresses: list[str] = []
        with contextlib.suppress(Exception):
            if await info.async_request(self._azc.zeroconf, MDNS_RESOLVE_TIMEOUT_MS):
                addresses = info.parsed_addresses()
        if addresses:
            return addresses[0]
        # Over USB an Open GoPro camera always sits at 172.2X.1YZ.51, XYZ being
        # the last 3 digits of its serial -- use that if it's on a local network.
        fallback = usb_ip_for_serial(mdns_name.split(".")[0])
        if fallback and fallback in await asyncio.to_thread(gopro_usb_camera_ips):
            logger.info("mDNS could not resolve %s -- using its USB address %s", mdns_name, fallback)
            return fallback
        return None

    async def _connect_camera(self, serial: str, mdns_name: str) -> None:
        async with self._lock:
            if serial in self._connecting:
                return
            existing = self.cameras.get(serial)
            self._connecting.add(serial)

        try:
            if existing is not None:
                # Another mDNS Added for a serial we think is connected --
                # possibly a fast unplug/replug. Verify before no-op'ing.
                if await self._confirm_reachable(existing):
                    return
                logger.info(
                    "GoPro (...%s) has a stale connection entry (unreachable) -- "
                    "tearing it down and reconnecting fresh",
                    serial[-4:],
                )
                async with self._lock:
                    self.cameras.pop(serial, None)
                    self._status_cache.pop(serial, None)
                if self._preview is not None and self._preview.camera_id == serial:
                    with contextlib.suppress(Exception):
                        await self.stop_preview(serial)
                with contextlib.suppress(Exception):
                    await existing.driver.close()
                await self._emit_camera_list()

            logger.info("Discovered GoPro (...%s), connecting...", serial[-4:])

            driver: BaseCameraDriver | None = None
            ip: str | None = None
            last_error: str = "unknown error"

            for attempt in range(1, CAMERA_CONNECT_MAX_IMMEDIATE_ATTEMPTS + 1):
                is_last_attempt = attempt == CAMERA_CONNECT_MAX_IMMEDIATE_ATTEMPTS

                ip = await self._resolve_ip(mdns_name)
                if ip is None:
                    last_error = "mDNS address resolution failed"
                    logger.warning(
                        "Could not resolve an IP for GoPro (...%s) on attempt %d/%d -- %s",
                        serial[-4:], attempt, CAMERA_CONNECT_MAX_IMMEDIATE_ATTEMPTS,
                        "giving up for now, will retry in the background"
                        if is_last_attempt else "retrying shortly",
                    )
                    if not is_last_attempt:
                        await asyncio.sleep(CAMERA_CONNECT_RETRY_BACKOFF_S)
                    continue

                assert self._session is not None
                try:
                    driver = await detect_and_connect(serial, ip, self._session)
                    break
                except CameraUnreachable as exc:
                    last_error = str(exc)
                    logger.warning(
                        "GoPro (...%s) not yet accepting wired control on attempt %d/%d: %s -- %s",
                        serial[-4:], attempt, CAMERA_CONNECT_MAX_IMMEDIATE_ATTEMPTS, exc,
                        "giving up for now, will retry in the background"
                        if is_last_attempt else "retrying shortly",
                    )
                    if not is_last_attempt:
                        await asyncio.sleep(CAMERA_CONNECT_RETRY_BACKOFF_S)
                except Exception:
                    logger.exception("Failed to connect to GoPro %s", serial)
                    return

            if driver is None:
                failures = self._connect_failures.get(serial, 0) + 1
                self._connect_failures[serial] = failures
                backoff = min(CAMERA_HEALTH_POLL_INTERVAL_S * 2 ** (failures - 1), CAMERA_RECONNECT_MAX_BACKOFF_S)
                self._next_connect_at[serial] = time.monotonic() + backoff
                logger.error(
                    "Failed to bring GoPro (...%s) under wired control after %d attempt(s): %s. "
                    "Connection round %d failed; next background retry in %.0fs.",
                    serial[-4:], CAMERA_CONNECT_MAX_IMMEDIATE_ATTEMPTS, last_error, failures, backoff,
                )
                async with self._lock:
                    self._known_but_unconnected[serial] = mdns_name
                await self._notify_camera_issue(serial, last_error)
                return

            if ip is None:
                logger.error(
                    "Internal inconsistency connecting GoPro (...%s): got a driver but no IP",
                    serial[-4:],
                )
                return

            async with self._lock:
                self.cameras[serial] = ManagedCamera(
                    serial=serial, driver=driver, name=driver.name, ip=ip, mdns_name=mdns_name
                )
                self._known_but_unconnected.pop(serial, None)
            logger.info("Connected: %s (%s)", driver.name, ip)
            self._connect_failures.pop(serial, None)
            self._next_connect_at.pop(serial, None)
            if self._issue_notified_at.pop(serial, None) is not None:
                logger.info("GoPro (...%s) problem resolved -- camera accepted wired control", serial[-4:])
                await self._on_event({"type": "cameraError", "cameraId": serial, "message": None})
            await self._emit_camera_list()
        finally:
            async with self._lock:
                self._connecting.discard(serial)

    async def _notify_camera_issue(self, serial: str, last_error: str) -> None:
        """Tells the UI (once, then at most every CAMERA_ISSUE_RENOTIFY_S) that a
        plugged-in camera refuses wired control, and how to fix it."""
        now = time.monotonic()
        last = self._issue_notified_at.get(serial)
        if last is not None and now - last < CAMERA_ISSUE_RENOTIFY_S:
            return
        self._issue_notified_at[serial] = now
        detail = "the camera answered HTTP 500" if "HTTP 500" in last_error else "the camera did not respond"
        message = (
            f"GoPro (...{serial[-4:]}) is plugged in but won't accept USB control ({detail}). "
            f"On the camera, set Preferences > Connections > USB Connection to 'GoPro Connect', "
            f"then unplug and reconnect the USB cable. The agent keeps retrying in the background."
        )
        logger.error("Shown in UI: %s", message)
        await self._on_event({"type": "cameraError", "cameraId": serial, "message": message})
        await self._on_event({"type": "error", "message": message})

    async def _disconnect_camera(self, serial: str) -> None:
        async with self._lock:
            cam = self.cameras.pop(serial, None)
            self._status_cache.pop(serial, None)
            if cam is not None:
                self._known_but_unconnected[serial] = cam.mdns_name
            else:
                self._known_but_unconnected.pop(serial, None)
        if cam:
            logger.info("Disconnected: %s", cam.name)
            if self._preview is not None and self._preview.camera_id == serial:
                with contextlib.suppress(Exception):
                    await self.stop_preview(serial)
            with contextlib.suppress(Exception):
                await cam.driver.close()
            await self._emit_camera_list()

    def camera_list_event(self) -> dict:
        return {
            "type": "cameras",
            "cameras": [
                {"id": s, "name": c.name, "metadata": c.driver.metadata.to_dict()}
                for s, c in self.cameras.items()
            ],
        }

    async def _emit_camera_list(self) -> None:
        await self._on_event(self.camera_list_event())

    # ---------------- camera status ----------------

    async def get_camera_status(self, camera_id: str) -> dict:
        """Battery %, charging state and remaining SD space (MB) for one camera.
        Cached for STATUS_CACHE_TTL_S; while a take is in progress the last
        cached value is served regardless of age."""
        async with self._lock:
            cam = self.cameras.get(camera_id)
        if cam is None:
            raise RuntimeError("Unknown or disconnected camera")

        cached = self._status_cache.get(camera_id)
        now = time.monotonic()
        if cached and (now - cached[0] < STATUS_CACHE_TTL_S or self.state != "idle"):
            return {**cached[1], "cached": True}

        if self.state != "idle":
            raise RuntimeError("Status unavailable while a take is in progress")

        status = await cam.driver.get_status()
        self._status_cache[camera_id] = (now, status)
        return {**status, "cached": False}

    # ---------------- recording state machine ----------------

    async def start_recording(self, take_id: str | None = None, camera_ids: list[str] | None = None) -> None:
        """Starts one *recording attempt* within a take. `camera_ids`, if
        given, is the subset of connected cameras armed for THIS attempt."""
        if self.state != "idle":
            raise RuntimeError(f"Cannot start recording from state '{self.state}'")
        async with self._lock:
            all_cams = list(self.cameras.values())

        if camera_ids is not None:
            wanted = set(camera_ids)
            cams = [c for c in all_cams if c.serial in wanted]
            missing = wanted - {c.serial for c in cams}
            if missing:
                logger.warning(
                    "start_recording: requested camera id(s) not currently connected, "
                    "skipping: %s", sorted(missing),
                )
        else:
            cams = all_cams

        if not cams:
            raise RuntimeError("No (matching) cameras connected")

        # Disk-space guard: every clip is copied to this computer after the
        # take, so refuse to record when the recordings volume is nearly full.
        disk = await self.check_disk("start recording")
        if disk["level"] == "critical":
            raise RuntimeError(retention.disk_message(disk))

        if self._preview is not None:
            with contextlib.suppress(Exception):
                await self.stop_preview(self._preview.camera_id)

        resolved_take_id = take_id or uuid.uuid4().hex
        if self._take is None or self._take.take_id != resolved_take_id:
            self._take = TakeSession(take_id=resolved_take_id, segments={})

        attempt_index = self._take.next_attempt_index
        self._take.next_attempt_index += 1
        self._current_attempt_index = attempt_index
        self._current_attempt_camera_ids = {c.serial for c in cams}
        for c in cams:
            self._take.segments.setdefault(c.serial, [])
            c.health_failures = 0

        await asyncio.gather(*(c.driver.prepare_for_take() for c in cams), return_exceptions=True)
        await self._set_shutter_all(cams, enabled=True)
        self.state = "recording"
        await self._emit_state()

    def _stream_url(self, camera_id: str, seg: Segment) -> str:
        return f"/media/stream/{camera_id}?path={quote(seg.camera_path, safe='')}"

    async def stop_recording(self) -> None:
        if self.state != "recording":
            raise RuntimeError(f"Cannot stop from state '{self.state}'")

        # "finalizing" blocks a second stop/start and keeps the health check
        # away while we wait for the camera to write the file.
        self.state = "finalizing"
        await self._emit_state()
        try:
            await self._finalize_current_clip()
        except Exception as exc:  # noqa: BLE001
            logger.exception("Finalizing the clip failed")
            self.state = "idle"
            await self._emit_state()
            await self._on_event({"type": "error", "message": f"Could not finalize recording: {exc}"})
            return

        take = self._take
        assert take is not None
        attempt_index = self._current_attempt_index

        # Mark this attempt's clips as pending BEFORE telling the UI about
        # them, so an immediate stream request waits for the local proxy
        # instead of hitting the camera.
        for cid, segs in take.segments.items():
            for seg in segs:
                if seg.index == attempt_index and not seg.error and seg.camera_path:
                    self._pending_proxy.add((cid, Path(seg.camera_path).name))

        event = {
            "type": "recordingComplete",
            "takeId": take.take_id,
            "attemptIndex": attempt_index,
            "previews": {
                camera_id: [
                    {
                        "index": seg.index,
                        "filename": seg.filename,
                        "url": self._stream_url(camera_id, seg) if not seg.error else None,
                        "error": seg.error,
                    }
                    for seg in segs
                ]
                for camera_id, segs in take.segments.items()
            },
        }
        self.last_recording_complete_event = event
        await self._on_event(event)

        self.state = "idle"
        await self._emit_state()

        this_attempt_segments = {
            camera_id: [seg for seg in segs if seg.index == attempt_index]
            for camera_id, segs in take.segments.items()
        }
        this_attempt_segments = {cid: segs for cid, segs in this_attempt_segments.items() if segs}
        asyncio.create_task(self._download_all_segments(take.take_id, this_attempt_segments))

    async def _finalize_current_clip(self) -> None:
        """Stop the shutter and record which file this attempt's clip became
        for every camera in it, WITHOUT downloading yet."""
        assert self._take is not None
        async with self._lock:
            cams = [c for c in self.cameras.values() if c.serial in self._current_attempt_camera_ids]
        # A camera that dropped off mid-recording would otherwise just vanish
        # from the results: record a failed clip for it so the UI shows it.
        for serial in sorted(self._current_attempt_camera_ids - {c.serial for c in cams}):
            logger.error("Camera (...%s) disconnected during recording -- marking its clip as failed", serial[-4:])
            self._take.segments.setdefault(serial, []).append(
                Segment(
                    index=self._current_attempt_index,
                    camera_id=serial,
                    camera_path="",
                    filename="",
                    error=(
                        "Camera disconnected during recording. Nothing was copied to this computer; "
                        "whatever the camera saved is still on its SD card."
                    ),
                )
            )
        await self._set_shutter_all(cams, enabled=False)

        results = await asyncio.gather(
            *(cam.driver.get_last_captured_media() for cam in cams),
            return_exceptions=True,
        )
        for cam, result in zip(cams, results):
            segs = self._take.segments.setdefault(cam.serial, [])
            if isinstance(result, Exception):
                logger.error("Could not read last clip for %s: %s", cam.name, result)
                segs.append(
                    Segment(
                        index=self._current_attempt_index,
                        camera_id=cam.serial,
                        camera_path="",
                        filename="",
                        error=str(result),
                    )
                )
                continue
            camera_path, filename = result
            segs.append(
                Segment(
                    index=self._current_attempt_index,
                    camera_id=cam.serial,
                    camera_path=camera_path,
                    filename=filename,
                )
            )

    async def _set_shutter_all(self, cams: list[ManagedCamera], enabled: bool) -> None:
        results = await asyncio.gather(
            *(cam.driver.set_shutter(enabled) for cam in cams),
            return_exceptions=True,
        )
        for cam, result in zip(cams, results):
            if isinstance(result, Exception):
                logger.error("Shutter command failed for %s: %s", cam.name, result)

    def find_web_proxy(self, camera_id: str, camera_path: str) -> Path | None:
        """Newest finished "<clip>_web.mp4" saved for this camera and camera
        path (e.g. "100GOPRO/GX011284.MP4"), or None."""
        return self._find_copy(camera_id, camera_path, "_web.mp4")

    def find_quick_preview(self, camera_id: str, camera_path: str) -> Path | None:
        """Newest quick-look copy ("<clip>_lrv.mp4") for this clip, or None.
        It exists long before the web proxy does."""
        return self._find_copy(camera_id, camera_path, QUICK_PREVIEW_SUFFIX)

    @staticmethod
    def _find_copy(camera_id: str, camera_path: str, suffix: str) -> Path | None:
        name = Path(camera_path).stem + suffix
        best: Path | None = None
        for p in RECORDINGS_DIR.glob(f"*/{camera_id}/{name}"):
            try:
                if p.stat().st_size <= 1024:
                    continue
                if best is None or p.stat().st_mtime > best.stat().st_mtime:
                    best = p
            except OSError:
                continue
        return best

    def update_blocker(self) -> str | None:
        """Why the agent must not be closed for an update right now, or None."""
        if self.state == "recording":
            return "A recording is in progress. Stop it first."
        if self.state == "finalizing":
            return "The last recording is still being saved. Wait until it finishes."
        if self._pending_proxy:
            return (f"{len(self._pending_proxy)} clip(s) are still being copied from the cameras. "
                    "Wait until they finish.")
        return None

    def proxy_pending(self, camera_id: str, camera_path: str) -> bool:
        """True while this clip is still being downloaded or converted."""
        return (camera_id, Path(camera_path).name) in self._pending_proxy

    def is_downloading(self, take_id: str, camera_id: str, filename: str) -> bool:
        """True while this clip is still being copied off its camera."""
        return (take_id, camera_id, retention.clip_stem(filename)) in self._downloading

    async def _fetch_camera_preview(self, cam: ManagedCamera, seg: Segment, dest: Path) -> bool:
        """Copies the camera's own low-resolution file for this clip to
        `dest`. Small, so it takes a moment. False if the camera has none (or
        it could not be read) -- never an error: the clip itself is unaffected."""
        if dest.exists() and dest.stat().st_size > 1024:
            return True
        lrv_path = lrv_camera_path(seg.camera_path)
        if lrv_path is None:
            return False
        part = dest.with_name(dest.name + ".part")
        try:
            with self._activity(cam):
                await asyncio.wait_for(cam.driver.download_file(lrv_path, part), LRV_DOWNLOAD_TIMEOUT_S)
            ok = part.stat().st_size > 1024 and (await asyncio.to_thread(check_mp4_structure, part)).ok
            if ok:
                part.replace(dest)
                logger.info("Quick preview ready: %s (camera's low-res file %s)", dest.name, lrv_path)
                return True
            logger.info("Camera %s has no usable low-res file for %s", cam.name, seg.camera_path)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.info("No low-res file for %s on %s (%s) -- will convert a quick preview instead",
                        seg.camera_path, cam.name, exc)
        with contextlib.suppress(OSError):
            part.unlink(missing_ok=True)
        return False

    @staticmethod
    async def _make_copies(path: Path, need_quick_preview: bool) -> Path | None:
        if need_quick_preview:
            await make_quick_preview(path)
        return await make_web_proxy(path)

    def _schedule_web_proxy(self, path: Path, key: tuple[str, str] | None = None,
                            need_quick_preview: bool = False) -> None:
        """Runs the conversions in the background so they never delay the next
        recording or the next download: first the quick preview (only when the
        camera had no low-res file), then the browser-playable web proxy."""
        task = asyncio.create_task(self._make_copies(path, need_quick_preview))
        self._proxy_tasks.add(task)
        task.add_done_callback(self._proxy_tasks.discard)
        if key is not None:
            task.add_done_callback(lambda _t, k=key: self._pending_proxy.discard(k))

    async def _download_all_segments(
        self, take_id: str, segments_by_camera: dict[str, list[Segment]]
    ) -> None:
        """Archives the given segments. Each download marks its camera busy so
        the health check doesn't compete with the transfer."""
        async with self._lock:
            cams_by_serial = {c.serial: c for c in self.cameras.values()}

        async def fail(seg: Segment, key: tuple[str, str], error: str) -> None:
            seg.error = error
            self._pending_proxy.discard(key)
            await self._report_clip_failure(take_id, seg)

        async def download_one(camera_id: str, seg: Segment) -> None:
            if seg.error or not seg.camera_path:
                if seg.error:
                    await self._report_clip_failure(take_id, seg)
                return
            key = (camera_id, Path(seg.camera_path).name)
            cam = cams_by_serial.get(camera_id)
            if not cam:
                await fail(seg, key, "Camera disconnected before the clip could be copied; it is still on the SD card")
                return

            disk = await asyncio.to_thread(retention.disk_status, RECORDINGS_DIR, self.settings)
            if disk["freeBytes"] < self.settings.download_min_free_bytes:
                logger.error("Disk check (download): only %s GB free -- not copying %s off %s",
                             disk["freeGB"], seg.camera_path, cam.name)
                await fail(seg, key, f"Not copied: only {disk['freeGB']} GB free on this computer. "
                                     f"The clip is still on the camera's SD card.")
                return

            dest_dir = RECORDINGS_DIR / take_id / camera_id
            dest_dir.mkdir(parents=True, exist_ok=True)
            dest_path = dest_dir / seg.filename
            # Download into "<name>.part" and only rename after it validates,
            # so an interrupted transfer never looks like a finished clip.
            part_path = dest_dir / (seg.filename + ".part")
            busy_key = (take_id, camera_id, retention.clip_stem(seg.filename))
            self._downloading.add(busy_key)
            quick_path = dest_dir / (Path(seg.filename).stem + QUICK_PREVIEW_SUFFIX)
            have_quick_preview = False
            try:
                # First the camera's small low-res file, so the review screen
                # has something to show while the big original is still copying.
                have_quick_preview = await self._fetch_camera_preview(cam, seg, quick_path)
                try:
                    with self._activity(cam):
                        await cam.driver.download_file(seg.camera_path, part_path)
                except Exception as exc:  # noqa: BLE001
                    logger.exception("Failed to archive %s from %s", seg.camera_path, camera_id)
                    with contextlib.suppress(OSError):
                        part_path.unlink(missing_ok=True)
                        quick_path.unlink(missing_ok=True)
                    await fail(seg, key, f"Copy from camera failed ({exc}). The clip is still on the SD card.")
                    return

                check = await validate_clip(part_path, self.ffprobe_path)
                if not check.ok:
                    if check.empty:
                        logger.error("Downloaded %s from %s is EMPTY (0 bytes) -- deleting it",
                                     seg.camera_path, cam.name)
                        with contextlib.suppress(OSError):
                            part_path.unlink(missing_ok=True)
                    else:
                        failed_dest = RECORDINGS_DIR / retention.FAILED_DIRNAME / take_id / camera_id / seg.filename
                        try:
                            moved = await asyncio.to_thread(retention.quarantine_file, part_path, failed_dest)
                            logger.error("Downloaded %s from %s is broken (%s) -- moved to %s",
                                         seg.camera_path, cam.name, check.reason, moved)
                        except OSError:
                            logger.exception("Could not move broken clip %s -- deleting it", part_path)
                            with contextlib.suppress(OSError):
                                part_path.unlink(missing_ok=True)
                    with contextlib.suppress(OSError):
                        quick_path.unlink(missing_ok=True)
                    await fail(seg, key, f"Clip is unplayable ({check.reason}). "
                                         f"Check the camera's SD card for the original.")
                    return

                part_path.replace(dest_path)
                seg.local_path = dest_path
                seg.downloaded = True
                logger.info("Archived %s -> %s (validated)", seg.camera_path, dest_path)
            finally:
                self._downloading.discard(busy_key)

            # Outside the busy block: converting only reads the local file,
            # so the camera is free for health checks and the next take.
            # The pending key is cleared when the conversion finishes.
            self._schedule_web_proxy(dest_path, key, need_quick_preview=not have_quick_preview)

        jobs = [
            download_one(camera_id, seg)
            for camera_id, segs in segments_by_camera.items()
            for seg in segs
        ]
        await asyncio.gather(*jobs)

    async def _emit_state(self) -> None:
        await self._on_event({"type": "recordingState", "state": self.state})

    # ---------------- photo capture ----------------

    async def capture_photo(self, camera_id: str, dest_dir: Path | None = None) -> Path:
        """Takes one still photo and downloads it into dest_dir (default
        PHOTOS_STAGING_DIR). Refused unless self.state == "idle"."""
        if dest_dir is None:
            dest_dir = PHOTOS_STAGING_DIR

        if self.state != "idle":
            raise RuntimeError(f"Cannot capture a photo while state is '{self.state}'")

        async with self._lock:
            cam = self.cameras.get(camera_id)
        if cam is None:
            raise RuntimeError("Unknown or disconnected camera")

        if self._preview is not None and self._preview.camera_id == camera_id:
            with contextlib.suppress(Exception):
                await self.stop_preview(camera_id)

        with self._activity(cam):
            camera_path, filename = await cam.driver.capture_photo()

            dest_dir.mkdir(parents=True, exist_ok=True)
            dest_path = dest_dir / self._unique_photo_filename(camera_id, filename)
            await cam.driver.download_file(camera_path, dest_path)
        self._status_cache.pop(camera_id, None)
        return dest_path

    @staticmethod
    def _unique_photo_filename(camera_id: str, filename: str) -> str:
        stem, ext = Path(filename).stem, Path(filename).suffix
        ts = datetime.now().strftime("%Y%m%dT%H%M%S")
        return f"{stem}_{camera_id[-4:]}_{ts}{ext}"

    # ---------------- live preview ----------------

    async def start_preview(self, camera_id: str) -> None:
        async with self._preview_transition_lock:
            async with self._lock:
                cam = self.cameras.get(camera_id)
            if not cam:
                raise RuntimeError("Unknown or disconnected camera")

            if FFMPEG_PATH is None:
                raise RuntimeError(
                    "ffmpeg is not installed or not on PATH -- live preview requires it. "
                    "Install ffmpeg and restart the agent, or set the FFMPEG_PATH "
                    "environment variable to its full path."
                )

            if self._preview is not None:
                if self._preview.camera_id == camera_id:
                    return
                raise RuntimeError(
                    f"A preview is already running for another camera ({self._preview.camera_id}). "
                    "Stop it before starting a new one -- only one live preview is supported "
                    "at a time right now."
                )

            logger.info("Sending start-preview command to camera %s", camera_id)
            await cam.driver.start_preview()
            logger.info("Camera %s acknowledged start-preview; spawning ffmpeg", camera_id)

            process = await asyncio.create_subprocess_exec(
                FFMPEG_PATH,
                "-nostats",
                "-fflags", "nobuffer+igndts",
                "-flags", "low_delay",
                "-probesize", "2000000",
                "-analyzeduration", "2000000",
                "-f", "mpegts",
                "-i", (
                    f"udp://0.0.0.0:{PREVIEW_UDP_PORT}"
                    "?timeout=5000000&fifo_size=65536&overrun_nonfatal=1&buffer_size=65536"
                ),
                "-map", "0:v:0",
                "-an",
                "-threads", "0",
                "-max_delay", "0",
                "-flush_packets", "1",
                "-f", "mpjpeg",
                "-boundary_tag", MJPEG_BOUNDARY,
                "-q:v", "8",
                "-r", "8",
                "pipe:1",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            logger.info("ffmpeg started for camera %s (pid=%s)", camera_id, process.pid)

            session = PreviewSession(camera_id=camera_id, process=process)
            session.reader_task = asyncio.create_task(self._pump_preview(session))
            asyncio.create_task(self._log_ffmpeg_stderr(session))
            self._preview = session
            await self._on_event({"type": "previewState", "cameraId": camera_id, "state": "starting"})

    async def stop_preview(self, camera_id: str) -> None:
        async with self._preview_transition_lock:
            if self._preview is None or self._preview.camera_id != camera_id:
                return

            session = self._preview
            self._preview = None

            if session.reader_task is not None:
                session.reader_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await session.reader_task

            if session.process.returncode is None:
                session.process.kill()
                with contextlib.suppress(Exception):
                    await session.process.wait()

            for q in list(session.subscribers):
                with contextlib.suppress(Exception):
                    q.put_nowait(b"")

            async with self._lock:
                cam = self.cameras.get(camera_id)
            if cam:
                try:
                    await cam.driver.stop_preview()
                except Exception:
                    logger.exception(
                        "Camera %s did not acknowledge stop-preview -- it may "
                        "still be transmitting; a subsequent start may see "
                        "stale/buffered state as a result",
                        camera_id,
                    )

            await self._on_event({"type": "previewState", "cameraId": camera_id, "state": "stopped"})

    def subscribe_preview(self, camera_id: str) -> asyncio.Queue | None:
        if self._preview is None or self._preview.camera_id != camera_id:
            return None
        q: asyncio.Queue = asyncio.Queue(maxsize=PREVIEW_SUBSCRIBER_QUEUE_SIZE)
        self._preview.subscribers.add(q)
        return q

    def unsubscribe_preview(self, camera_id: str, queue: asyncio.Queue) -> None:
        if self._preview is not None and self._preview.camera_id == camera_id:
            self._preview.subscribers.discard(queue)

    async def _pump_preview(self, session: PreviewSession) -> None:
        """Reads ffmpeg's MJPEG stdout and fans each chunk out to every
        subscriber, dropping the OLDEST queued chunk when a queue is full."""
        assert session.process.stdout is not None
        first_chunk = True
        try:
            while True:
                chunk = await session.process.stdout.read(65536)
                if not chunk:
                    break
                if first_chunk:
                    first_chunk = False
                    await self._on_event(
                        {"type": "previewState", "cameraId": session.camera_id, "state": "ready"}
                    )
                for q in list(session.subscribers):
                    if q.full():
                        with contextlib.suppress(asyncio.QueueEmpty):
                            q.get_nowait()
                    with contextlib.suppress(asyncio.QueueFull):
                        q.put_nowait(chunk)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Preview pump crashed for camera %s", session.camera_id)
        finally:
            for q in list(session.subscribers):
                with contextlib.suppress(Exception):
                    q.put_nowait(b"")