"""Protocol detection and low-level camera control for GoPro's wired USB API.

GoPro's wired USB HTTP API comes in two incompatible flavors:

  * "Open GoPro" (HERO9 Black and later) -- a modern REST-ish API under
    `/gopro/...`, driven with plain HTTP -- the same requests the official
    `open_gopro` library sends, without its Bluetooth/protobuf dependencies
    (which pinned Python to 3.11-3.13 and broke installs on other systems).

  * "Legacy gpControl" (HERO3 through HERO8, still present alongside Open
    GoPro on some later cameras) -- an older API under `/gp/gpControl/...`,
    driven here with plain HTTP GET requests.
    Reference: https://github.com/KonradIT/goprowifihack

Both flavors require the same first step over USB: enabling wired control via
`GET /gopro/camera/control/wired_usb?p=1`. This module does that itself, with
its own retries and logging, then probes `/gopro/camera/info` to decide which
driver to hand back.

CHANGELOG (earlier revisions)
  * detect_and_connect() always probes /gopro/camera/info; the probe is retried.
  * Legacy photo capture waits for photo mode + idle, suspends the live
    preview around the shutter, logs raw status ids, detects photo mode via
    id 96 (HERO10), and falls back to scraping /videos/DCIM/.

CHANGELOG (this revision -- stability fixes)
  * _list_media() no longer returns an empty set when the camera can't be
    read. A read failure raises MediaListUnavailable; only a VALID response
    with no files means "empty card". Files are tracked with creation times.
  * Media polling is time-based (60s video / 30s photo) with backoff, waits
    for the camera to finish encoding first, and falls back to
    /gopro/media/last_captured when the list endpoints are unavailable.
  * If the pre-take snapshot failed, the newest file on the card is used
    (with a warning) rather than diffing against a bogus empty set.
  * OpenGoProCameraDriver now retries after stopping a video (it had no retry)
    and ignores the clip that was already last-captured before the take.
  * Liveness checks treat ANY HTTP answer (even 503 "busy") as alive, and use
    plain HTTP with a 3s timeout instead of cancelling library calls.
  * New keep_alive() and try_recover() hooks used by CameraManager.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
from abc import ABC, abstractmethod
from dataclasses import asdict, dataclass
from pathlib import Path

import aiohttp

logger = logging.getLogger("gopro-agent.drivers")

HTTP_PORT = 8080
WIRED_USB_PATH = "/gopro/camera/control/wired_usb?p=1"
ENABLE_WIRED_RETRIES = 5
ENABLE_WIRED_RETRY_DELAY_S = 1.0
PROBE_TIMEOUT_S = 3.0

# Only a definite 404 on /gopro/camera/info means "not an Open GoPro camera";
# timeouts, connection errors and 5xx are retried.
PROBE_INFO_ATTEMPTS = 4
PROBE_INFO_RETRY_DELAY_S = 1.5

# ---- Media polling (time based) ----
# Right after the shutter stops the camera is finalizing the file and its
# HTTP server returns 503 / 404 / drops connections for a while -- longer for
# long or high-bitrate clips. Poll with backoff until the deadline.
MEDIA_POLL_TIMEOUT_S = 60.0
PHOTO_POLL_TIMEOUT_S = 30.0
MEDIA_POLL_INITIAL_DELAY_S = 1.0
MEDIA_POLL_MAX_DELAY_S = 4.0

# Legacy state polling around the shutter.
LEGACY_STATE_POLL_INTERVAL_S = 0.5
LEGACY_MODE_SWITCH_TIMEOUT_S = 5.0
LEGACY_POST_SHUTTER_IDLE_TIMEOUT_S = 8.0   # after a photo
LEGACY_VIDEO_FINALIZE_TIMEOUT_S = 20.0     # after stopping a video

PREVIEW_STOP_SETTLE_S = 1.5
PREVIEW_RESTART_DELAY_S = 1.0

# Legacy gpControl status ids (UNVERIFIED on every firmware; tolerated absent).
STATUS_ID_BUSY = "8"
STATUS_ID_ENCODING = "10"
STATUS_ID_MAIN_MODE = "43"  # 0 video, 1 photo, 2 multishot (NOT reported by HERO10)
STATUS_ID_PRESET_GROUP = "96"  # 1000 video, 1001 photo, 1002 timelapse (HERO9+)
PRESET_GROUP_PHOTO = 1001
STATUS_IDS_MEDIA_COUNT = ("36", "37", "38", "39")

DCIM_ROOT = "/videos/DCIM/"
DCIM_FOLDER_RE = re.compile(r"^\d{3}[A-Z0-9]{5}$", re.IGNORECASE)  # e.g. 100GOPRO
DCIM_FILE_RE = re.compile(r".+\.(JPG|MP4|GPR)$", re.IGNORECASE)
_HREF_RE = re.compile(r"""href\s*=\s*["']([^"']+)["']""", re.IGNORECASE)

POST_SHUTTER_SETTLE_S = 1.0

# Liveness check timeout. Generous on purpose: a camera that is merely busy
# (encoding, serving a clip) can take a couple of seconds to answer. A single
# slow answer must never be mistaken for a disconnect.
HEALTH_CHECK_TIMEOUT_S = 3.0
STATUS_TIMEOUT_S = 2.0

# ---- Clip download tuning (camera HTTP server is flaky on large transfers) ----
DOWNLOAD_TOTAL_TIMEOUT_S = 600.0
DOWNLOAD_SOCK_READ_TIMEOUT_S = 30.0
DOWNLOAD_RETRIES = 3
DOWNLOAD_RETRY_DELAY_S = 2.0

# Tried in order: Open GoPro path (HERO9+), then legacy path.
# Both return {"media": [{"d": folder, "fs": [{"n": file, "cre": ts}]}]}
MEDIA_LIST_PATHS = ("/gopro/media/list", "/gp/gpMediaList")
LAST_CAPTURED_PATH = "/gopro/media/last_captured"

# ---- Open GoPro HTTP API (HERO9+), see OpenGoProCameraDriver ----
OGP_COMMAND_TIMEOUT_S = 5.0
OGP_READY_TIMEOUT_S = 15.0           # wait for busy/encoding to clear before a command
OGP_ENCODING_START_TIMEOUT_S = 5.0   # wait for recording to actually start
OGP_STATE_POLL_S = 0.5
OGP_STATUS_BUSY = "8"
OGP_STATUS_ENCODING = "10"
OGP_PRESET_GROUP_VIDEO = 1000
OGP_PRESET_GROUP_PHOTO = 1001
PREVIEW_UDP_PORT = 8554              # must match camera_manager.PREVIEW_UDP_PORT


@dataclass
class CameraMetadata:
    """Hardware identity of one physical camera."""

    make: str = "GoPro"
    model: str | None = None
    serial_number: str | None = None
    firmware_version: str | None = None
    # "open_gopro" (HERO9+ on current firmware) or "legacy" (gpControl: HERO8,
    # and HERO9/10 on older firmware). Shown to the web app.
    protocol: str | None = None

    def to_dict(self) -> dict:
        return asdict(self)


class CameraUnreachable(RuntimeError):
    """A camera can't be brought under wired HTTP control at all."""


class MediaListUnavailable(RuntimeError):
    """The camera's media listing could not be read (busy / 404 / 503 / dropped
    connection). NOT the same as an empty card -- callers should retry."""


# ---------------------------------------------------------------------
# Status parsing (battery / charging / storage)
# ---------------------------------------------------------------------
def _parse_status(raw: dict) -> dict:
    status = raw.get("status", {}) if isinstance(raw, dict) else {}
    remaining_kb = status.get("54")
    bars = status.get("2")
    return {
        "batteryPercent": status.get("70"),
        "batteryBars": bars,
        "isCharging": (bars == 4) if bars is not None else None,
        "storageRemainingMB": round(remaining_kb / 1024, 1) if remaining_kb is not None else None,
    }


async def _fetch_status(session: aiohttp.ClientSession, url: str) -> dict:
    async with session.get(url, timeout=aiohttp.ClientTimeout(total=STATUS_TIMEOUT_S)) as resp:
        resp.raise_for_status()
        text = await resp.text()
        return _parse_status(json.loads(text) if text else {})


def _dcim_names(html: str) -> list[str]:
    names = []
    for href in _HREF_RE.findall(html):
        name = href.split("?")[0].rstrip("/").rsplit("/", 1)[-1]
        if name and name not in (".", ".."):
            names.append(name)
    return names


class BaseCameraDriver(ABC):
    """Common interface CameraManager talks to, independent of protocol."""

    serial: str
    ip: str
    name: str
    metadata: CameraMetadata
    _session: aiohttp.ClientSession

    _preview_active: bool = False

    @abstractmethod
    async def close(self) -> None: ...

    async def prepare_for_take(self) -> None:
        """Hook called right before the shutter is enabled for a new take."""
        return None

    @abstractmethod
    async def set_shutter(self, enabled: bool) -> None: ...

    @abstractmethod
    async def get_last_captured_media(self) -> tuple[str, str]:
        """Returns (camera_path, filename) for the clip just recorded."""

    @abstractmethod
    async def capture_photo(self) -> tuple[str, str]:
        """Takes one still photo; returns (camera_path, filename). Suspends the
        live preview first and restores preview + video mode afterwards."""

    @abstractmethod
    async def download_file(self, camera_path: str, local_file: Path) -> None: ...

    @abstractmethod
    async def get_status(self) -> dict: ...

    async def start_preview(self) -> None:
        raise NotImplementedError(f"{type(self).__name__} does not support live preview")

    async def stop_preview(self) -> None:
        return None

    async def _suspend_preview(self) -> bool:
        if not self._preview_active:
            return False
        logger.info("Suspending live preview on %s for photo capture", self.name)
        await self.stop_preview()
        await asyncio.sleep(PREVIEW_STOP_SETTLE_S)
        return True

    async def _resume_preview(self, was_active: bool) -> None:
        if not was_active:
            return
        await asyncio.sleep(PREVIEW_RESTART_DELAY_S)
        try:
            await self.start_preview()
            logger.info("Live preview restored on %s after photo capture", self.name)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Could not restore live preview on %s: %s", self.name, exc)

    @abstractmethod
    async def is_reachable(self) -> bool:
        """Cheap liveness check. Must NOT raise. Any HTTP answer -- even a 503
        'busy' -- means the camera is alive."""

    async def _ping(self, path: str, timeout: float = HEALTH_CHECK_TIMEOUT_S) -> bool:
        """True if the camera answered ANY HTTP response for `path`."""
        try:
            async with self._session.get(
                f"http://{self.ip}:{HTTP_PORT}{path}", timeout=aiohttp.ClientTimeout(total=timeout)
            ) as resp:
                await resp.read()
                return True
        except Exception:  # noqa: BLE001
            return False

    async def _download(self, url: str, camera_path: str, local_file: Path) -> None:
        """Streams a file off the camera's web server into local_file, with
        retries. Each attempt starts the file over from scratch."""
        timeout = aiohttp.ClientTimeout(total=DOWNLOAD_TOTAL_TIMEOUT_S, sock_read=DOWNLOAD_SOCK_READ_TIMEOUT_S)
        last_error: Exception | None = None
        for attempt in range(1, DOWNLOAD_RETRIES + 1):
            try:
                async with self._session.get(url, timeout=timeout) as resp:
                    resp.raise_for_status()
                    with open(local_file, "wb") as f:
                        async for chunk in resp.content.iter_chunked(1 << 16):
                            f.write(chunk)
                return
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                last_error = exc
                logger.warning(
                    "Download of %s from %s failed (attempt %d/%d): %s%s",
                    camera_path, self.name, attempt, DOWNLOAD_RETRIES, exc,
                    " -- retrying" if attempt < DOWNLOAD_RETRIES else "",
                )
                if attempt < DOWNLOAD_RETRIES:
                    await asyncio.sleep(DOWNLOAD_RETRY_DELAY_S)
        raise RuntimeError(
            f"Failed to download {camera_path} from {self.name} after "
            f"{DOWNLOAD_RETRIES} attempts (last error: {last_error})"
        )

    async def keep_alive(self) -> None:
        """Best-effort 'stay awake' ping. Cameras without the endpoint 404,
        which is harmless."""
        await self._ping("/gopro/camera/keep_alive")

    async def try_recover(self) -> bool:
        """Called after a missed health check. Re-asserts wired USB control
        (the camera can drop it), then re-checks liveness."""
        await self._ping(WIRED_USB_PATH, PROBE_TIMEOUT_S)
        await asyncio.sleep(1.0)
        return await self.is_reachable()


class OpenGoProCameraDriver(BaseCameraDriver):
    """HERO9 Black and later, via the Open GoPro HTTP API (v2) over USB.

    Talks to the camera directly with aiohttp -- the same requests the
    official `open_gopro` library sends (endpoints checked against
    open_gopro 0.22 api/http_commands.py) -- but:
      * uses the IP the agent actually discovered, instead of recomputing it
        from the serial number;
      * never hangs: "wait until the camera is ready" has a timeout;
      * does not reject cameras reporting an Open GoPro API version other
        than "2.0" (it is logged instead);
      * needs no Bluetooth stack, protobuf, pydantic, etc., so the agent
        installs on any Python 3.10+ on Windows, Linux and macOS.
    """

    def __init__(
        self,
        serial: str,
        ip: str,
        name: str,
        metadata: CameraMetadata,
        session: aiohttp.ClientSession,
    ) -> None:
        self.serial = serial
        self.ip = ip
        self.name = name
        self.metadata = metadata
        self._session = session
        self._base = f"http://{ip}:{HTTP_PORT}"
        self._preview_active = False
        # Last-captured clip BEFORE the current take, so a stale answer from
        # the camera isn't mistaken for the new clip.
        self._pre_take_last: tuple[str, str] | None = None

    # ---- low-level HTTP

    async def _get(self, path: str, timeout: float = OGP_COMMAND_TIMEOUT_S) -> dict:
        async with self._session.get(
            f"{self._base}{path}", timeout=aiohttp.ClientTimeout(total=timeout)
        ) as resp:
            text = await resp.text()
            if resp.status >= 400:
                raise RuntimeError(f"{self.name}: GET {path} -> HTTP {resp.status} {text[:200]!r}")
            try:
                return json.loads(text) if text.strip() else {}
            except ValueError:
                return {}

    async def _state_flags(self) -> tuple[bool, bool]:
        """(busy, encoding) from /gopro/camera/state (status ids 8 and 10)."""
        status = (await self._get("/gopro/camera/state", STATUS_TIMEOUT_S)).get("status", {})
        return bool(status.get(OGP_STATUS_BUSY)), bool(status.get(OGP_STATUS_ENCODING))

    async def _wait_for(
        self, want_busy: bool | None, want_encoding: bool | None, timeout_s: float, what: str
    ) -> bool:
        """Polls camera state until it matches. Returns False on timeout
        (logged) -- callers carry on; the camera answers with an error if it
        really can't take the command."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_s
        while True:
            try:
                busy, encoding = await self._state_flags()
                if (want_busy is None or busy == want_busy) and (
                    want_encoding is None or encoding == want_encoding
                ):
                    return True
            except Exception:  # noqa: BLE001
                pass
            if loop.time() >= deadline:
                logger.warning("%s: timed out after %.0fs waiting for %s", self.name, timeout_s, what)
                return False
            await asyncio.sleep(OGP_STATE_POLL_S)

    async def _wait_ready(self, timeout_s: float | None = None) -> bool:
        return await self._wait_for(
            False, False, OGP_READY_TIMEOUT_S if timeout_s is None else timeout_s,
            "the camera to be ready (not busy/encoding)",
        )

    async def _load_preset_group(self, group_id: int) -> None:
        await self._wait_ready()
        await self._get(f"/gopro/camera/presets/set_group?id={group_id}")

    # ---- driver interface

    @classmethod
    async def connect(
        cls, serial: str, ip: str, session: aiohttp.ClientSession
    ) -> "OpenGoProCameraDriver":
        driver = cls(serial, ip, f"GoPro ({serial[-4:]})", CameraMetadata(serial_number=serial), session)
        # wired_usb control was already enabled by detect_and_connect().
        with contextlib.suppress(Exception):
            await driver._get("/gopro/camera/analytics/set_client_info")
        with contextlib.suppress(Exception):
            version = (await driver._get("/gopro/version")).get("version")
            logger.info("%s reports Open GoPro API version %s", driver.name, version)
        await driver._wait_ready()
        info = await driver._get("/gopro/camera/info")
        model = info.get("model_name")
        driver.metadata = CameraMetadata(
            model=model,
            serial_number=info.get("serial_number") or serial,
            firmware_version=info.get("firmware_version"),
        )
        if model:
            driver.name = f"{model} ({serial[-4:]})"
        with contextlib.suppress(Exception):
            await driver._load_preset_group(OGP_PRESET_GROUP_VIDEO)
        return driver

    async def close(self) -> None:
        return None

    async def set_shutter(self, enabled: bool) -> None:
        if enabled:
            await self._wait_ready()
            await self._get("/gopro/camera/shutter/start")
            await self._wait_for(None, True, OGP_ENCODING_START_TIMEOUT_S, "recording to start")
        else:
            # Stop is sent immediately, even while the camera reports busy.
            await self._get("/gopro/camera/shutter/stop")

    async def _read_last_captured(self) -> tuple[str, str]:
        data = await self._get(LAST_CAPTURED_PATH)
        folder, file = data.get("folder"), data.get("file")
        if not folder or not file:
            raise RuntimeError(f"{self.name}: unexpected last_captured answer {data!r}")
        return f"{folder}/{file}", file

    async def _poll_last_captured(
        self, timeout_s: float, ignore: tuple[str, str] | None
    ) -> tuple[str, str]:
        """Retries last_captured until it returns something other than
        `ignore` (the pre-take clip), tolerating 503/404/dropped connections
        while the camera finalizes the file."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_s
        delay = MEDIA_POLL_INITIAL_DELAY_S
        attempt = 0
        last_error: Exception | None = None
        while True:
            attempt += 1
            try:
                got = await self._read_last_captured()
                if got != ignore:
                    return got
                logger.info("%s still reports the previous clip (attempt %d)", self.name, attempt)
            except Exception as exc:  # noqa: BLE001
                last_error = exc
                logger.warning(
                    "Last captured media not ready on %s (attempt %d, %.0fs left): %s",
                    self.name, attempt, max(0.0, deadline - loop.time()), exc,
                )
            if loop.time() >= deadline:
                break
            await asyncio.sleep(delay)
            delay = min(delay * 1.5, MEDIA_POLL_MAX_DELAY_S)
        raise RuntimeError(
            f"No new media file appeared on {self.name} within {timeout_s:.0f}s after capture"
            + (f" (last error: {last_error})" if last_error else "")
        )

    async def prepare_for_take(self) -> None:
        try:
            self._pre_take_last = await self._read_last_captured()
        except Exception:  # noqa: BLE001
            self._pre_take_last = None  # no media yet, or camera busy

    async def get_last_captured_media(self) -> tuple[str, str]:
        return await self._poll_last_captured(MEDIA_POLL_TIMEOUT_S, ignore=self._pre_take_last)

    async def get_status(self) -> dict:
        return await _fetch_status(self._session, f"{self._base}/gopro/camera/state")

    async def capture_photo(self) -> tuple[str, str]:
        preview_was_active = await self._suspend_preview()
        try:
            await self._load_preset_group(OGP_PRESET_GROUP_PHOTO)
            try:
                try:
                    before = await self._read_last_captured()
                except Exception:  # noqa: BLE001
                    before = None
                await self._wait_ready()
                await self._get("/gopro/camera/shutter/start")
                return await self._poll_last_captured(PHOTO_POLL_TIMEOUT_S, ignore=before)
            finally:
                with contextlib.suppress(Exception):
                    await self._load_preset_group(OGP_PRESET_GROUP_VIDEO)
        finally:
            await self._resume_preview(preview_was_active)

    async def download_file(self, camera_path: str, local_file: Path) -> None:
        await self._download(f"{self._base}{DCIM_ROOT.rstrip('/')}/{camera_path}", camera_path, local_file)

    async def start_preview(self) -> None:
        await self._wait_ready()
        await self._get(f"/gopro/camera/stream/start?port={PREVIEW_UDP_PORT}")
        self._preview_active = True

    async def stop_preview(self) -> None:
        self._preview_active = False
        with contextlib.suppress(Exception):
            await self._get("/gopro/camera/stream/stop")

    async def is_reachable(self) -> bool:
        return await self._ping("/gopro/camera/info")


class LegacyCameraDriver(BaseCameraDriver):
    """HERO3 through HERO8 (and the legacy gpControl API still present on some
    later cameras), driven with plain HTTP requests.

    There's no single "get last captured media" call in the legacy API, so we
    snapshot the media list before a take (`prepare_for_take`) and diff it
    against the list afterwards. capture_photo() reuses the same approach.
    """

    def __init__(self, serial: str, ip: str, session: aiohttp.ClientSession) -> None:
        self.serial = serial
        self.ip = ip
        self.name = f"GoPro ({serial[-4:]})"
        self.metadata = CameraMetadata(serial_number=serial)
        self._session = session
        self._base = f"http://{ip}:{HTTP_PORT}"
        # (folder, filename) -> creation time (0 if unknown).
        # None means "snapshot failed / unknown", NOT "empty card".
        self._pre_take_media: dict[tuple[str, str], int] | None = None
        self._preview_active = False
        self._media_list_diag_logged = False

    @classmethod
    async def connect(cls, serial: str, ip: str, session: aiohttp.ClientSession) -> "LegacyCameraDriver":
        driver = cls(serial, ip, session)
        with contextlib.suppress(Exception):
            await driver._get(f"{driver._base}/gp/gpControl/command/mode?p=0")

        with contextlib.suppress(Exception):
            data = await driver._get(f"{driver._base}/gp/gpControl/info")
            info = data.get("info", {}) if isinstance(data, dict) else {}
            model = info.get("model_name")
            driver.metadata = CameraMetadata(
                model=model,
                serial_number=info.get("serial_number") or serial,
                firmware_version=info.get("firmware_version"),
            )
            if model:
                driver.name = f"{model} ({serial[-4:]})"
        return driver

    async def close(self) -> None:
        return None

    async def set_shutter(self, enabled: bool) -> None:
        p = 1 if enabled else 0
        await self._get(f"{self._base}/gp/gpControl/command/shutter?p={p}")

    async def _snapshot_media(self) -> dict[tuple[str, str], int] | None:
        try:
            return await self._list_media()
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "Could not snapshot media list for %s before capture (%s). Will fall back "
                "to 'newest file on the card' afterwards.", self.name, exc,
            )
            return None

    async def prepare_for_take(self) -> None:
        self._pre_take_media = await self._snapshot_media()

    async def get_last_captured_media(self) -> tuple[str, str]:
        # The camera 503s / 404s while it finalizes the file. Wait for the
        # encoding/busy flags to clear before we start hammering the media list.
        await self._wait_until_not_encoding(LEGACY_VIDEO_FINALIZE_TIMEOUT_S)
        return await self._poll_for_new_media(MEDIA_POLL_TIMEOUT_S)

    async def get_status(self) -> dict:
        return await _fetch_status(self._session, f"{self._base}/gp/gpControl/status")

    async def _read_raw_status(self) -> dict:
        try:
            data = await self._get(f"{self._base}/gp/gpControl/status")
        except Exception as exc:  # noqa: BLE001
            logger.debug("Raw status read failed on %s: %s", self.name, exc)
            return {}
        status = data.get("status", {}) if isinstance(data, dict) else {}
        return status if isinstance(status, dict) else {}

    @staticmethod
    def _is_photo_mode(status: dict) -> bool | None:
        mode = status.get(STATUS_ID_MAIN_MODE)
        if mode is not None:
            return mode == 1
        group = status.get(STATUS_ID_PRESET_GROUP)
        if group is not None:
            return group == PRESET_GROUP_PHOTO
        return None

    @staticmethod
    def _media_count(status: dict) -> int | None:
        counts = [status[k] for k in STATUS_IDS_MEDIA_COUNT if isinstance(status.get(k), int)]
        return sum(counts) if counts else None

    async def _wait_for_photo_mode_and_idle(self) -> None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + LEGACY_MODE_SWITCH_TIMEOUT_S
        status: dict = {}
        is_photo: bool | None = None
        while True:
            status = await self._read_raw_status()
            is_photo = self._is_photo_mode(status)
            busy = status.get(STATUS_ID_BUSY)
            if is_photo is None:
                logger.warning(
                    "%s reports neither main-mode (id %s) nor preset group (id %s); "
                    "cannot verify photo mode, proceeding anyway",
                    self.name, STATUS_ID_MAIN_MODE, STATUS_ID_PRESET_GROUP,
                )
                logger.info("RAW STATUS %s: %s", self.name, json.dumps(status, sort_keys=True))
                return
            if is_photo and not busy:
                return
            if loop.time() >= deadline:
                break
            await asyncio.sleep(LEGACY_STATE_POLL_INTERVAL_S)

        busy = status.get(STATUS_ID_BUSY)
        if not is_photo:
            raise RuntimeError(
                f"{self.name} did not switch to photo mode within "
                f"{LEGACY_MODE_SWITCH_TIMEOUT_S:.0f}s (mode={status.get(STATUS_ID_MAIN_MODE)}, "
                f"preset_group={status.get(STATUS_ID_PRESET_GROUP)}, busy={busy})"
            )
        logger.warning("%s still reports busy=%s after mode switch; shooting anyway", self.name, busy)

    async def _wait_until_not_encoding(self, timeout_s: float = LEGACY_POST_SHUTTER_IDLE_TIMEOUT_S) -> None:
        """Waits for the camera's busy/encoding flags to clear (best-effort;
        returns after timeout_s regardless)."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_s
        while loop.time() < deadline:
            status = await self._read_raw_status()
            if not status:
                await asyncio.sleep(LEGACY_STATE_POLL_INTERVAL_S)
                continue
            if not status.get(STATUS_ID_ENCODING) and not status.get(STATUS_ID_BUSY):
                return
            await asyncio.sleep(LEGACY_STATE_POLL_INTERVAL_S)
        logger.info("%s still busy/encoding after %.0fs; polling media list anyway", self.name, timeout_s)

    async def capture_photo(self) -> tuple[str, str]:
        preview_was_active = await self._suspend_preview()
        try:
            await self._get(f"{self._base}/gp/gpControl/command/mode?p=1")
            with contextlib.suppress(Exception):
                await self._get(f"{self._base}/gopro/camera/presets/load_group?id=1001")
            try:
                await self._wait_for_photo_mode_and_idle()
                self._pre_take_media = await self._snapshot_media()
                before = await self._read_raw_status()
                count_before = self._media_count(before)
                logger.info(
                    "PHOTO DIAG %s before shutter: files_listed=%s card_count=%s "
                    "preset_group=%s busy=%s encoding=%s",
                    self.name,
                    len(self._pre_take_media) if self._pre_take_media is not None else "unknown",
                    count_before, before.get(STATUS_ID_PRESET_GROUP),
                    before.get(STATUS_ID_BUSY), before.get(STATUS_ID_ENCODING),
                )
                await self._get(f"{self._base}/gp/gpControl/command/shutter?p=1")
                await asyncio.sleep(POST_SHUTTER_SETTLE_S)
                await self._wait_until_not_encoding()
                after = await self._read_raw_status()
                count_after = self._media_count(after)
                changed = {
                    k: (before.get(k), after.get(k))
                    for k in sorted(set(before) | set(after))
                    if before.get(k) != after.get(k)
                }
                logger.info(
                    "PHOTO DIAG %s after shutter: card_count %s -> %s preset_group=%s "
                    "busy=%s encoding=%s; changed status ids (before, after): %s",
                    self.name, count_before, count_after, after.get(STATUS_ID_PRESET_GROUP),
                    after.get(STATUS_ID_BUSY), after.get(STATUS_ID_ENCODING), changed,
                )
                if count_before is not None and count_after is not None and count_after <= count_before:
                    logger.warning(
                        "%s file counter has not increased yet (%s -> %s): the shutter may have "
                        "been ignored, or the photo is still being written",
                        self.name, count_before, count_after,
                    )
                return await self._poll_for_new_media(PHOTO_POLL_TIMEOUT_S)
            finally:
                with contextlib.suppress(Exception):
                    await self._get(f"{self._base}/gp/gpControl/command/mode?p=0")
                with contextlib.suppress(Exception):
                    await self._get(f"{self._base}/gopro/camera/presets/load_group?id=1000")
        finally:
            await self._resume_preview(preview_was_active)

    async def _try_last_captured(self) -> tuple[str, str] | None:
        """Fallback when the media list can't be read: Open GoPro's
        /gopro/media/last_captured. Ignored if the file was already on the
        card before the take."""
        try:
            data = await self._get(f"{self._base}{LAST_CAPTURED_PATH}")
        except Exception:  # noqa: BLE001
            return None
        folder, filename = data.get("folder"), data.get("file")
        if not folder or not filename:
            return None
        if self._pre_take_media is not None and (folder, filename) in self._pre_take_media:
            return None
        return f"{folder}/{filename}", filename

    async def _poll_for_new_media(self, timeout_s: float) -> tuple[str, str]:
        """Polls (with backoff, until a deadline) for the file created by the
        capture that just happened. A failed listing is a retry, never
        'empty'."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_s
        delay = MEDIA_POLL_INITIAL_DELAY_S
        baseline = self._pre_take_media
        attempt = 0
        last_error: Exception | None = None
        if baseline is None:
            logger.warning(
                "%s: no pre-capture snapshot -- will use the newest file on the card", self.name
            )

        while True:
            attempt += 1
            try:
                current = await self._list_media()
            except Exception as exc:  # noqa: BLE001
                last_error = exc
                logger.warning(
                    "media list unavailable on %s (attempt %d, %.0fs left): %s",
                    self.name, attempt, max(0.0, deadline - loop.time()), exc,
                )
                found = await self._try_last_captured()
                if found is not None:
                    logger.info("%s: found new media via %s: %s", self.name, LAST_CAPTURED_PATH, found[0])
                    return found
            else:
                if baseline is None:
                    candidates = list(current)
                else:
                    candidates = [k for k in current if k not in baseline]
                if candidates:
                    # Newest by creation time; filenames break ties (they are chronological).
                    folder, filename = max(candidates, key=lambda k: (current[k], k[0], k[1]))
                    return f"{folder}/{filename}", filename
                logger.info(
                    "media poll %s (attempt %d): %d files on camera, %d before capture, no new file yet",
                    self.name, attempt, len(current), len(baseline) if baseline is not None else -1,
                )

            if loop.time() >= deadline:
                break
            await asyncio.sleep(delay)
            delay = min(delay * 1.5, MEDIA_POLL_MAX_DELAY_S)

        raise RuntimeError(
            f"No new media file appeared on {self.name} within {timeout_s:.0f}s after capture"
            + (f" (camera kept returning errors, e.g.: {last_error})" if last_error else "")
        )

    async def download_file(self, camera_path: str, local_file: Path) -> None:
        await self._download(f"{self._base}/videos/DCIM/{camera_path}", camera_path, local_file)

    async def start_preview(self) -> None:
        # `a1=proto_v2` is deliberately omitted: it returns HTTP 500 on some firmware.
        await self._get(f"{self._base}/gp/gpControl/execute?p1=gpStream&c1=restart")
        self._preview_active = True

    async def stop_preview(self) -> None:
        self._preview_active = False
        with contextlib.suppress(Exception):
            await self._get(f"{self._base}/gp/gpControl/execute?p1=gpStream&c1=stop")

    async def is_reachable(self) -> bool:
        return await self._ping("/gp/gpControl/status")

    # ---------------- media listing ----------------

    @staticmethod
    def _parse_media_list(data: dict) -> dict[tuple[str, str], int]:
        result: dict[tuple[str, str], int] = {}
        for folder_entry in data.get("media", []) if isinstance(data, dict) else []:
            folder = folder_entry.get("d", "")
            for file_entry in folder_entry.get("fs", []):
                filename = file_entry.get("n")
                if not filename:
                    continue
                try:
                    created = int(file_entry.get("cre") or file_entry.get("mod") or 0)
                except (TypeError, ValueError):
                    created = 0
                result[(folder, filename)] = created
        return result

    async def _list_media(self) -> dict[tuple[str, str], int]:
        """Every (folder, filename) on the card, mapped to its creation time.

        Order: /gopro/media/list, /gp/gpMediaList (JSON), then the DCIM
        directory index. ANY failure on one source moves to the next. If every
        source fails, raises MediaListUnavailable -- it never returns an empty
        dict unless the camera actually answered with an empty list."""
        errors: list[str] = []
        for path in MEDIA_LIST_PATHS:
            try:
                data = await self._get(f"{self._base}{path}")
            except aiohttp.ClientResponseError as exc:
                errors.append(f"{path}: HTTP {exc.status}")
                continue
            except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
                errors.append(f"{path}: {exc!r}")
                continue
            return self._parse_media_list(data)

        via_dcim = await self._list_media_via_dcim()
        if via_dcim is not None:
            if not self._media_list_diag_logged:
                self._media_list_diag_logged = True
                logger.info(
                    "%s: media-list JSON endpoints unavailable (%s); using DCIM directory index (%d files)",
                    self.name, "; ".join(errors), len(via_dcim),
                )
            return {key: 0 for key in via_dcim}

        raise MediaListUnavailable(f"{'; '.join(errors)}; {DCIM_ROOT}: not available")

    async def _list_media_via_dcim(self) -> set[tuple[str, str]] | None:
        try:
            root_html = await self._get_text(f"{self._base}{DCIM_ROOT}")
        except Exception as exc:  # noqa: BLE001
            logger.debug("DCIM index unavailable on %s: %s", self.name, exc)
            return None
        result: set[tuple[str, str]] = set()
        found_folder = False
        for folder in dict.fromkeys(_dcim_names(root_html)):
            if not DCIM_FOLDER_RE.match(folder):
                continue
            found_folder = True
            try:
                listing = await self._get_text(f"{self._base}{DCIM_ROOT}{folder}/")
            except Exception as exc:  # noqa: BLE001
                logger.debug("DCIM folder %s unavailable on %s: %s", folder, self.name, exc)
                continue
            for name in _dcim_names(listing):
                if DCIM_FILE_RE.match(name):
                    result.add((folder, name))
        return result if found_folder else None

    async def _get_text(self, url: str, timeout: float = PROBE_TIMEOUT_S) -> str:
        async with self._session.get(url, timeout=aiohttp.ClientTimeout(total=timeout)) as resp:
            resp.raise_for_status()
            return await resp.text()

    async def _get(self, url: str, timeout: float = PROBE_TIMEOUT_S) -> dict:
        async with self._session.get(url, timeout=aiohttp.ClientTimeout(total=timeout)) as resp:
            resp.raise_for_status()
            text = await resp.text()
            return json.loads(text) if text else {}


async def _enable_wired_control(session: aiohttp.ClientSession, ip: str) -> bool:
    """Attempts the Open GoPro wired-control bridge endpoint.

    True if enabled; False on a clean 404 (older firmware -- not a failure).
    Raises CameraUnreachable only for genuine connectivity problems, after
    retries (the first request after the RNDIS adapter comes up can be dropped)."""
    url = f"http://{ip}:{HTTP_PORT}{WIRED_USB_PATH}"
    last_error: str = "unknown error"
    for attempt in range(1, ENABLE_WIRED_RETRIES + 1):
        try:
            async with session.get(url, timeout=aiohttp.ClientTimeout(total=PROBE_TIMEOUT_S)) as resp:
                body = await resp.text()
                if resp.status == 200:
                    return True
                if resp.status == 404:
                    logger.info(
                        "No Open GoPro wired-control endpoint at %s (404) -- "
                        "will still probe /gopro/camera/info before falling back to legacy",
                        ip,
                    )
                    return False
                last_error = f"HTTP {resp.status}: {body[:200]!r}"
        except Exception as exc:  # noqa: BLE001
            last_error = repr(exc)
        logger.warning(
            "Enabling wired control failed (attempt %d/%d) for %s: %s",
            attempt, ENABLE_WIRED_RETRIES, ip, last_error,
        )
        if attempt < ENABLE_WIRED_RETRIES:
            await asyncio.sleep(ENABLE_WIRED_RETRY_DELAY_S)
    raise CameraUnreachable(
        f"Could not reach {ip} at all after {ENABLE_WIRED_RETRIES} attempts "
        f"(last error: {last_error}). Check the camera's Preferences > Connections > "
        f"USB Connection is set to 'GoPro Connect', then reconnect the cable."
    )


async def probe_serial(session: aiohttp.ClientSession, ip: str) -> str | None:
    """Serial number of the Open GoPro camera at `ip`, or None if it doesn't
    answer. Used for discovery without mDNS (see camera_manager)."""
    with contextlib.suppress(Exception):
        async with session.get(
            f"http://{ip}:{HTTP_PORT}{WIRED_USB_PATH}", timeout=aiohttp.ClientTimeout(total=PROBE_TIMEOUT_S)
        ) as resp:
            await resp.read()
    # Open GoPro (HERO9+ on current firmware) first, then the legacy API that
    # HERO8 -- and HERO9/10 on older firmware -- serve over USB.
    for path, unwrap in (("/gopro/camera/info", lambda d: d), ("/gp/gpControl/info", lambda d: d.get("info", {}))):
        try:
            async with session.get(
                f"http://{ip}:{HTTP_PORT}{path}", timeout=aiohttp.ClientTimeout(total=PROBE_TIMEOUT_S)
            ) as resp:
                if resp.status != 200:
                    continue
                data = json.loads(await resp.text() or "{}")
            info = unwrap(data) if isinstance(data, dict) else {}
            serial = info.get("serial_number") if isinstance(info, dict) else None
            if serial:
                return str(serial)
        except Exception:  # noqa: BLE001
            continue
    return None


async def _legacy_api_responds(session: aiohttp.ClientSession, ip: str) -> bool:
    try:
        async with session.get(
            f"http://{ip}:{HTTP_PORT}/gp/gpControl/status",
            timeout=aiohttp.ClientTimeout(total=PROBE_TIMEOUT_S),
        ) as resp:
            return resp.status == 200
    except Exception:  # noqa: BLE001
        return False


async def _probe_open_gopro(session: aiohttp.ClientSession, ip: str) -> bool:
    """True if the camera serves the modern /gopro/camera/info. Retries on
    everything except a definite 404. Every attempt is logged."""
    url = f"http://{ip}:{HTTP_PORT}/gopro/camera/info"
    for attempt in range(1, PROBE_INFO_ATTEMPTS + 1):
        try:
            async with session.get(url, timeout=aiohttp.ClientTimeout(total=PROBE_TIMEOUT_S)) as resp:
                logger.info(
                    "Probe /gopro/camera/info on %s -> HTTP %s (attempt %d/%d)",
                    ip, resp.status, attempt, PROBE_INFO_ATTEMPTS,
                )
                if resp.status == 200:
                    return True
                if resp.status == 404:
                    return False
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "Probe /gopro/camera/info on %s failed (attempt %d/%d): %r",
                ip, attempt, PROBE_INFO_ATTEMPTS, exc,
            )
        if attempt < PROBE_INFO_ATTEMPTS:
            await asyncio.sleep(PROBE_INFO_RETRY_DELAY_S)
    return False


async def detect_and_connect(serial: str, ip: str, session: aiohttp.ClientSession) -> BaseCameraDriver:
    """Figures out whether this camera speaks the modern Open GoPro API or only
    the legacy gpControl API, and returns the right driver for it. Raises
    CameraUnreachable if neither API responds at all."""
    bridge_enabled = await _enable_wired_control(session, ip)
    is_open_gopro = await _probe_open_gopro(session, ip)

    if is_open_gopro:
        logger.info(
            "Camera %s (...%s) speaks the Open GoPro API (HERO9+) [wired_usb bridge: %s]",
            ip, serial[-4:], "enabled" if bridge_enabled else "not present",
        )
        driver = await OpenGoProCameraDriver.connect(serial, ip, session)
        driver.metadata.protocol = "open_gopro"
        return driver

    logger.info(
        "Camera %s (...%s) doesn't expose the modern Open GoPro API -- "
        "trying the legacy gpControl API instead",
        ip, serial[-4:],
    )
    if not await _legacy_api_responds(session, ip):
        raise CameraUnreachable(
            f"Camera {ip} doesn't respond to either the Open GoPro API or the "
            f"legacy gpControl API. Check the camera's Preferences > Connections > "
            f"USB Connection is set to 'GoPro Connect', then reconnect the cable."
        )
    driver = await LegacyCameraDriver.connect(serial, ip, session)
    driver.metadata.protocol = "legacy"
    model = driver.metadata.model or ""
    if any(f"HERO{n}" in model.replace(" ", "").upper() for n in range(9, 14)):
        # Works, but with the slower media-list based clip lookup and no
        # Open GoPro features. GoPro added Open GoPro to these by update.
        logger.warning(
            "%s (firmware %s) is using the older gpControl protocol. Updating the camera "
            "firmware (GoPro Quik app or gopro.com/update) enables the newer Open GoPro API.",
            driver.name, driver.metadata.firmware_version or "unknown",
        )
    return driver