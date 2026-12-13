"""Background, resumable upload of ORIGINAL clips to the web app's backend.

The web app (browser) only says WHAT to upload:

    POST /uploads   {"backendUrl", "token", "sessionId", "transcriptionId",
                     "takeId", "isValid", "clips": [{"cameraId", "filename",
                     "angle", "camera": {...}}]}

and this module does the rest by itself, independent of the browser and of
recording:

  1. waits until the clip has been copied off the camera,
  2. computes its SHA-256 (streamed, never the whole file in memory),
  3. asks the backend to start -- or continue -- the upload,
  4. sends only the chunks the backend says it is missing, a few at a time,
     retrying with exponential backoff for as long as the network is down,
  5. asks the backend to rebuild and verify the file,
  6. and only when the backend answers COMPLETED (checksum verified) reports
     the clip as uploaded, which is what allows retention to delete the local
     copy later. A local original is never deleted because of anything else.

Every job is a small JSON file in ~/.signlanguage-agent/uploads/, so uploads
continue after the agent (or the PC) restarts. Which chunks have arrived is
NOT remembered here: the backend is asked every time, so nothing that already
arrived is ever sent twice.

Nothing is compressed or converted by this module. Next to each original it
also uploads the browser-playable copy ("<clip>_web.mp4") when one exists, so
the web app can play the video on any computer; the original is what is
stored as the dataset.

Settings (agent_settings.py): upload_concurrent_videos, upload_parallel_chunks,
upload_chunk_mb, upload_chunk_timeout_s, upload_max_backoff_s.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import random
import re
import time
import uuid
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Any, Awaitable, Callable
from urllib.parse import urlsplit

import aiohttp

logger = logging.getLogger("gopro-agent.uploader")

MB = 1024 * 1024

# Job states, as reported to the web app.
QUEUED = "queued"            # waiting for its turn
WAITING = "waiting"          # the clip is still being copied off the camera
HASHING = "hashing"          # computing the SHA-256 of the local file
UPLOADING = "uploading"
RETRYING = "retrying"        # network/server problem; trying again by itself
PAUSED = "paused"            # paused by the user
VERIFYING = "verifying"      # backend is rebuilding + checking the file
COMPLETED = "completed"      # backend verified the checksum
FAILED = "failed"            # needs the user (see `error`)
CANCELLED = "cancelled"

ACTIVE = (QUEUED, WAITING, HASHING, UPLOADING, RETRYING, VERIFYING)
FINISHED = (COMPLETED, CANCELLED)

ANGLES = ("FRONT", "LEFT", "RIGHT")
PARTS = ("original", "preview")
WEB_SUFFIX = "_web.mp4"

_SAFE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.\-]{0,127}$")
_HASH_BUFFER = 4 * MB
# How long a queued clip may still be "being copied off the camera".
WAIT_FOR_FILE_S = 30 * 60
WAIT_POLL_S = 2.0
# A clip that is neither there nor being copied is given this long to appear.
MISSING_FILE_GRACE_S = 20.0
# A finished job is kept this long so the web app can still show it.
KEEP_FINISHED_S = 3 * 24 * 3600
BACKOFF_BASE_S = 2.0
PROGRESS_EVENT_INTERVAL_S = 0.5
# How often a file whose checksum did not verify is sent again from scratch.
MAX_RESTARTS = 2
# Transient successes needed before a chunk slot closed by an error reopens.
RAMP_UP_AFTER_SUCCESSES = 4
JSON_TIMEOUT_S = 60
FINALIZE_TIMEOUT_S = 30 * 60
VERIFY_POLL_S = 5.0

AUTH_EXPIRED = ("The upload authorisation is no longer valid. Open the session in the "
                "web app and click Upload again; the upload continues where it stopped.")


class UploadError(Exception):
    """The job cannot continue without the user. The message is shown as-is."""


class RestartUpload(Exception):
    """The backend no longer has (or rejected) this upload: start it again."""

    def __init__(self, message: str, rehash: bool = False) -> None:
        super().__init__(message)
        self.rehash = rehash


class _Transient(Exception):
    """Worth retrying: no connection, timeout, 5xx, 429..."""


def _safe(value: Any) -> bool:
    return isinstance(value, str) and bool(_SAFE_NAME.match(value)) and ".." not in value


def _is_uuid(value: Any) -> bool:
    try:
        uuid.UUID(str(value))
        return isinstance(value, str)
    except ValueError:
        return False


def hash_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            buf = f.read(_HASH_BUFFER)
            if not buf:
                break
            digest.update(buf)
    return digest.hexdigest()


def read_chunk(path: Path, offset: int, size: int) -> bytes:
    with open(path, "rb") as f:
        f.seek(offset)
        return f.read(size)


@dataclass
class UploadJob:
    job_id: str
    group_id: str               # the clips of one recording attempt (one take)
    backend_url: str
    token: str
    session_id: str
    transcription_id: str
    take_id: str                # the agent's recordings/<take_id>/ folder
    camera_id: str
    filename: str
    angle: str
    is_valid: bool
    camera: dict | None = None
    take_key: str | None = None
    upload_id: str | None = None
    status: str = QUEUED
    error: str | None = None
    # Cached checksums, valid while the file's size + mtime are unchanged.
    size: int = 0
    mtime_ns: int = 0
    sha256: str | None = None
    preview_size: int = 0
    preview_mtime_ns: int = 0
    preview_sha256: str | None = None
    total_bytes: int = 0
    sent_bytes: int = 0         # bytes the backend has confirmed
    retries: int = 0            # consecutive failed attempts right now
    total_retries: int = 0      # all failed attempts of this job
    restarts: int = 0
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)

    def public(self) -> dict:
        """What the web app may see (never the token)."""
        return {
            "id": self.job_id, "uploadId": self.upload_id, "sessionId": self.session_id,
            "transcriptionId": self.transcription_id, "takeId": self.take_id, "takeKey": self.take_key,
            "cameraId": self.camera_id, "filename": self.filename, "angle": self.angle,
            "isValid": self.is_valid, "status": self.status, "error": self.error,
            "totalBytes": self.total_bytes, "sentBytes": min(self.sent_bytes, self.total_bytes) if self.total_bytes else 0,
            "retries": self.retries, "totalRetries": self.total_retries,
            "createdAt": self.created_at, "updatedAt": self.updated_at,
        }


_JOB_FIELDS = {f.name for f in fields(UploadJob)}

EnsurePreview = Callable[[UploadJob, Path], Awaitable["Path | None"]]


class UploadManager:
    def __init__(
        self,
        recordings_dir: Path,
        state_dir: Path,
        settings: Any,
        on_event: Callable[[dict], Awaitable[None]],
        *,
        ensure_preview: EnsurePreview | None = None,
        on_completed: Callable[[UploadJob], Awaitable[None]] | None = None,
        origin_allowed: Callable[[str], bool] | None = None,
        is_busy: Callable[[UploadJob], bool] | None = None,
    ) -> None:
        self.recordings_dir = recordings_dir
        self.state_dir = state_dir
        self.settings = settings
        self._on_event = on_event
        self._ensure_preview = ensure_preview
        self._on_completed = on_completed
        self._origin_allowed = origin_allowed
        self._is_busy = is_busy          # "this clip is still being copied off the camera"
        self.jobs: dict[str, UploadJob] = {}
        self._tasks: dict[str, asyncio.Task] = {}
        self._wake = asyncio.Event()
        self._scheduler: asyncio.Task | None = None
        self._http: aiohttp.ClientSession | None = None
        self._last_event: dict[str, float] = {}

    # ------------------------------------------------------------ settings

    @property
    def max_videos(self) -> int:
        return max(1, int(getattr(self.settings, "upload_concurrent_videos", 1)))

    @property
    def parallel_chunks(self) -> int:
        return max(1, int(getattr(self.settings, "upload_parallel_chunks", 2)))

    @property
    def chunk_timeout_s(self) -> float:
        return max(10.0, float(getattr(self.settings, "upload_chunk_timeout_s", 900)))

    @property
    def max_backoff_s(self) -> float:
        return max(0.01, float(getattr(self.settings, "upload_max_backoff_s", 60)))

    @property
    def requested_chunk_bytes(self) -> int | None:
        mb = float(getattr(self.settings, "upload_chunk_mb", 0) or 0)
        return int(mb * MB) if mb > 0 else None

    # ------------------------------------------------------------ lifecycle

    async def start(self) -> None:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self._http = aiohttp.ClientSession()
        self._load()
        self._scheduler = asyncio.create_task(self._schedule_loop())
        resumable = [j for j in self.jobs.values() if j.status in ACTIVE]
        if resumable:
            logger.info("Resuming %d unfinished upload(s) from before the restart", len(resumable))

    async def stop(self) -> None:
        tasks = list(self._tasks.values())
        if self._scheduler is not None:
            tasks.append(self._scheduler)
        for t in tasks:
            t.cancel()
        for t in tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await t
        self._tasks.clear()
        if self._http is not None:
            await self._http.close()
            self._http = None

    def _load(self) -> None:
        now = time.time()
        for path in sorted(self.state_dir.glob("*.json")):
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
                job = UploadJob(**{k: v for k, v in raw.items() if k in _JOB_FIELDS})
            except (OSError, ValueError, TypeError) as exc:
                logger.warning("Ignoring unreadable upload job %s (%s)", path.name, exc)
                continue
            if job.status in FINISHED and now - job.updated_at > KEEP_FINISHED_S:
                with contextlib.suppress(OSError):
                    path.unlink()
                continue
            if job.status in ACTIVE:
                # Whatever it was doing when the agent stopped, it starts by
                # asking the backend what is still missing.
                job.status = QUEUED
                job.retries = 0
            self.jobs[job.job_id] = job

    def _save(self, job: UploadJob) -> None:
        job.updated_at = time.time()
        path = self.state_dir / f"{job.job_id}.json"
        tmp = path.with_suffix(".json.tmp")
        try:
            tmp.write_text(json.dumps(asdict(job)), encoding="utf-8")
            os.replace(tmp, path)
        except OSError as exc:
            logger.warning("Could not save upload job %s: %s", job.job_id, exc)

    async def _emit(self, job: UploadJob, force: bool = True) -> None:
        now = time.monotonic()
        if not force and now - self._last_event.get(job.job_id, 0.0) < PROGRESS_EVENT_INTERVAL_S:
            return
        self._last_event[job.job_id] = now
        try:
            await self._on_event({"type": "uploadProgress", "upload": job.public()})
        except Exception:  # noqa: BLE001 -- a UI hiccup must never stop an upload
            logger.debug("uploadProgress event failed", exc_info=True)

    async def _set(self, job: UploadJob, status: str, error: str | None = None) -> None:
        job.status = status
        job.error = error
        self._save(job)
        await self._emit(job)

    # ------------------------------------------------------------ public API

    def list_jobs(self, take_id: str | None = None, session_id: str | None = None) -> list[dict]:
        jobs = sorted(self.jobs.values(), key=lambda j: j.created_at)
        return [
            j.public() for j in jobs
            if (take_id is None or j.take_id == take_id) and (session_id is None or j.session_id == session_id)
        ]

    def active_count(self) -> int:
        return sum(1 for j in self.jobs.values() if j.status in ACTIVE)

    def clip_is_uploading(self, take_id: str, camera_id: str, stem: str) -> bool:
        """For retention: never clean up a clip that an upload still needs."""
        return any(
            j.take_id == take_id and j.camera_id == camera_id and Path(j.filename).stem == stem
            and j.status not in FINISHED
            for j in self.jobs.values()
        )

    async def enqueue(self, body: Any) -> list[dict]:
        """Validates a request from the web app and queues its clips. Raises
        ValueError (message safe to return) if the request is not acceptable."""
        if not isinstance(body, dict):
            raise ValueError("Body must be a JSON object")
        backend_url = str(body.get("backendUrl") or "").rstrip("/")
        parts = urlsplit(backend_url)
        if parts.scheme not in ("http", "https") or not parts.netloc:
            raise ValueError("backendUrl must be an http(s) URL")
        if self._origin_allowed is not None and not self._origin_allowed(f"{parts.scheme}://{parts.netloc}"):
            # Clips (and the token) only ever go to the web app this agent trusts.
            raise ValueError("backendUrl is not an address this agent is allowed to upload to")
        token = body.get("token")
        if not isinstance(token, str) or not token or len(token) > 4096:
            raise ValueError("token is required")
        session_id, transcription_id, take_id = body.get("sessionId"), body.get("transcriptionId"), body.get("takeId")
        if not _is_uuid(session_id) or not _is_uuid(transcription_id):
            raise ValueError("sessionId and transcriptionId must be UUIDs")
        if not _safe(take_id):
            raise ValueError("takeId is not valid")
        if not isinstance(body.get("isValid"), bool):
            raise ValueError("isValid must be true or false")
        clips = body.get("clips")
        if not isinstance(clips, list) or not clips or len(clips) > 16:
            raise ValueError('clips must be a list like [{"cameraId", "filename", "angle"}]')

        parsed = []
        for clip in clips:
            if not isinstance(clip, dict):
                raise ValueError("Each clip must be an object")
            filename = Path(str(clip.get("filename") or "").replace("\\", "/")).name
            angle = str(clip.get("angle") or "").upper()
            camera = clip.get("camera")
            if not _safe(clip.get("cameraId")) or not _safe(filename) or filename.lower().endswith(WEB_SUFFIX):
                raise ValueError("Each clip needs a valid cameraId and the original clip's filename")
            if angle not in ANGLES:
                raise ValueError(f"angle must be one of {', '.join(ANGLES)}")
            if camera is not None and not isinstance(camera, dict):
                raise ValueError("camera must be an object")
            parsed.append((clip["cameraId"], filename, angle, camera))
        if len({a for _, _, a, _ in parsed}) != len(parsed):
            raise ValueError("Two clips of one take cannot have the same angle")

        def find(camera_id: str, filename: str) -> UploadJob | None:
            for j in self.jobs.values():
                if (j.take_id, j.camera_id, j.filename, j.session_id, j.transcription_id) == (
                    take_id, camera_id, filename, session_id, transcription_id
                ) and j.status != CANCELLED:
                    return j
            return None

        existing = [find(c, f) for c, f, _, _ in parsed]
        group_id = next((j.group_id for j in existing if j is not None), uuid.uuid4().hex)
        result = []
        for (camera_id, filename, angle, camera), job in zip(parsed, existing):
            if job is None:
                job = UploadJob(
                    job_id=uuid.uuid4().hex, group_id=group_id, backend_url=backend_url, token=token,
                    session_id=session_id, transcription_id=transcription_id, take_id=take_id,
                    camera_id=camera_id, filename=filename, angle=angle, is_valid=body["isValid"], camera=camera,
                )
                self.jobs[job.job_id] = job
                logger.info("Upload queued: %s/%s/%s (%s)", take_id, camera_id, filename, angle)
            elif job.status != COMPLETED:
                # Asked again for a clip we already know: refresh the
                # authorisation and carry on where it stopped.
                job.backend_url, job.token = backend_url, token
                if job.upload_id is None:
                    job.angle, job.is_valid, job.camera = angle, body["isValid"], camera
                if job.status == FAILED:
                    job.status, job.error, job.retries, job.restarts = QUEUED, None, 0, 0
            self._save(job)
            await self._emit(job)
            result.append(job.public())
        self._wake.set()
        return result

    def _get(self, job_id: str) -> UploadJob:
        job = self.jobs.get(job_id)
        if job is None:
            raise KeyError(job_id)
        return job

    async def _halt(self, job: UploadJob) -> None:
        task = self._tasks.pop(job.job_id, None)
        if task is not None and task is not asyncio.current_task():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task

    async def pause(self, job_id: str) -> dict:
        job = self._get(job_id)
        if job.status in ACTIVE:
            job.status = PAUSED  # set first so the stopping task leaves it alone
            await self._halt(job)
            await self._set(job, PAUSED)
            self._wake.set()
        return job.public()

    async def resume(self, job_id: str) -> dict:
        """Also the "retry" of a failed upload."""
        job = self._get(job_id)
        if job.status in (PAUSED, FAILED):
            job.retries = 0
            job.restarts = 0
            await self._set(job, QUEUED)
            self._wake.set()
        return job.public()

    async def cancel(self, job_id: str) -> dict:
        job = self._get(job_id)
        if job.status in (COMPLETED, CANCELLED):
            return job.public()
        job.status = CANCELLED
        await self._halt(job)
        if job.upload_id:
            # Best effort: free the chunks on the server too. If this fails
            # the backend removes them itself once the upload has expired.
            with contextlib.suppress(Exception):
                await self._call(job, "DELETE", f"/uploads/{job.upload_id}", retry=False)
        await self._set(job, CANCELLED)
        self._wake.set()
        return job.public()

    # ------------------------------------------------------------ scheduling

    async def _schedule_loop(self) -> None:
        while True:
            self._wake.clear()
            for job_id, task in list(self._tasks.items()):
                if task.done():
                    self._tasks.pop(job_id, None)
            free = self.max_videos - len(self._tasks)
            if free > 0:
                queued = sorted(
                    (j for j in self.jobs.values() if j.status == QUEUED and j.job_id not in self._tasks),
                    key=lambda j: j.created_at,
                )
                for job in queued[:free]:
                    task = asyncio.create_task(self._run(job))
                    task.add_done_callback(lambda _t: self._wake.set())
                    self._tasks[job.job_id] = task
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._wake.wait(), timeout=30)

    async def _run(self, job: UploadJob) -> None:
        try:
            await self._upload(job)
        except asyncio.CancelledError:
            # Paused / cancelled / agent stopping. The job file already says
            # which; an interrupted one is picked up again at the next start.
            raise
        except UploadError as exc:
            logger.error("Upload %s/%s/%s failed: %s", job.take_id, job.camera_id, job.filename, exc)
            await self._set(job, FAILED, str(exc))
        except Exception as exc:  # noqa: BLE001
            logger.exception("Upload %s/%s/%s crashed", job.take_id, job.camera_id, job.filename)
            await self._set(job, FAILED, f"Unexpected error: {exc}")

    # ------------------------------------------------------------ one upload

    def _path(self, job: UploadJob) -> Path:
        return self.recordings_dir / job.take_id / job.camera_id / job.filename

    async def _wait_for_file(self, job: UploadJob, path: Path) -> None:
        """Returns once the clip is fully on this computer. A clip that is
        still being copied off the camera ("<name>.part") is waited for."""
        start = time.monotonic()
        while True:
            busy = self._is_busy is not None and self._is_busy(job)
            if path.is_file() and not busy:
                return
            copying = busy or path.with_name(path.name + ".part").exists()
            waited = time.monotonic() - start
            if waited > WAIT_FOR_FILE_S or (not copying and waited > MISSING_FILE_GRACE_S):
                raise UploadError(
                    f"{job.filename} is not on this computer. It was not copied off the camera "
                    "(check the camera's SD card), or it has already been cleaned up."
                )
            if job.status != WAITING:
                await self._set(job, WAITING)
            await asyncio.sleep(WAIT_POLL_S)

    def _assign_take_key(self, job: UploadJob) -> None:
        """One key for all clips of the recording attempt, derived from the
        files themselves so it is the same whenever it is computed."""
        if job.take_key:
            return
        group = [j for j in self.jobs.values() if j.group_id == job.group_id]
        known = next((j.take_key for j in group if j.take_key), None)
        if known is None:
            ident = []
            for j in group:
                with contextlib.suppress(OSError):
                    st = self._path(j).stat()
                    ident.append(f"{j.camera_id}/{j.filename}/{st.st_size}/{st.st_mtime_ns}")
            digest = hashlib.sha1("|".join(sorted(ident)).encode()).hexdigest()[:16]
            known = f"{job.take_id}:{digest}"
        for j in group:
            if not j.take_key:
                j.take_key = known
                self._save(j)

    async def _checksum(self, job: UploadJob, path: Path, preview: bool) -> tuple[int, str]:
        st = path.stat()
        size_attr, mtime_attr, sha_attr = (
            ("preview_size", "preview_mtime_ns", "preview_sha256") if preview else ("size", "mtime_ns", "sha256")
        )
        if getattr(job, sha_attr) and getattr(job, size_attr) == st.st_size and getattr(job, mtime_attr) == st.st_mtime_ns:
            return st.st_size, getattr(job, sha_attr)
        digest = await asyncio.to_thread(hash_file, path)
        after = path.stat()
        if (after.st_size, after.st_mtime_ns) != (st.st_size, st.st_mtime_ns):
            raise _Transient("file changed while it was being read")
        setattr(job, size_attr, st.st_size)
        setattr(job, mtime_attr, st.st_mtime_ns)
        setattr(job, sha_attr, digest)
        self._save(job)
        return st.st_size, digest

    async def _upload(self, job: UploadJob) -> None:
        path = self._path(job)
        await self._wait_for_file(job, path)
        self._assign_take_key(job)

        while True:
            await self._set(job, HASHING)
            size, sha = await self._retrying(job, lambda: self._checksum(job, path, False))
            preview_path: Path | None = None
            preview_body = None
            if self._ensure_preview is not None:
                preview_path = await self._ensure_preview(job, path)
            if preview_path is not None and preview_path.is_file():
                p_size, p_sha = await self._retrying(job, lambda: self._checksum(job, preview_path, True))
                preview_body = {"size": p_size, "sha256": p_sha}
            else:
                preview_path = None
            job.total_bytes = size + (preview_body["size"] if preview_body else 0)

            init = {
                "session_id": job.session_id, "transcription_id": job.transcription_id,
                "take_key": job.take_key, "angle": job.angle, "is_valid": job.is_valid,
                "filename": job.filename, "size": size, "sha256": sha,
                "camera": job.camera, "preview": preview_body,
            }
            if self.requested_chunk_bytes:
                init["chunk_size"] = self.requested_chunk_bytes
            try:
                state = await self._call(job, "POST", "/uploads", json_body=init)
                job.upload_id = state["upload_id"]
                self._save(job)
                await self._transfer(job, state, {"original": path, "preview": preview_path})
                break
            except RestartUpload as exc:
                job.restarts += 1
                if job.restarts > MAX_RESTARTS:
                    raise UploadError(f"The upload could not be verified after {MAX_RESTARTS} new attempts: {exc}")
                logger.warning("Upload of %s starts again: %s", job.filename, exc)
                if exc.rehash:
                    job.sha256 = job.preview_sha256 = None
                job.sent_bytes = 0

        job.sent_bytes = job.total_bytes
        job.retries = 0
        await self._set(job, COMPLETED)
        logger.info("Upload verified by the backend: %s/%s/%s", job.take_id, job.camera_id, job.filename)
        if self._on_completed is not None:
            try:
                await self._on_completed(job)
            except Exception:  # noqa: BLE001
                logger.exception("Could not mark %s as uploaded", job.filename)

    @staticmethod
    def _confirmed_bytes(state: dict) -> int:
        return state["original"]["received_bytes"] + (state["preview"]["received_bytes"] if state.get("preview") else 0)

    async def _transfer(self, job: UploadJob, state: dict, paths: dict) -> None:
        """Sends what the backend is missing, then has it verified."""
        while True:
            server_status = state["status"]
            if server_status == "COMPLETED":
                return
            if server_status in ("FAILED", "CANCELLED"):
                raise RestartUpload(state.get("error") or f"the backend marked the upload {server_status}", rehash=True)
            if server_status == "VERIFYING":
                await self._set(job, VERIFYING)
                await asyncio.sleep(VERIFY_POLL_S)
                state = await self._call(job, "GET", f"/uploads/{job.upload_id}")
                continue

            job.sent_bytes = self._confirmed_bytes(state)
            missing = [
                (part, index)
                for part in PARTS if state.get(part)
                for index in state[part]["missing_chunks"]
            ]
            if missing:
                await self._set(job, UPLOADING)
                logger.info(
                    "Uploading %s: %d chunk(s) to send, %d already on the server",
                    job.filename, len(missing),
                    sum(state[p]["received_chunks"] for p in PARTS if state.get(p)),
                )
                await self._send_chunks(job, state, paths, missing)
                state = await self._call(job, "GET", f"/uploads/{job.upload_id}")
                continue

            await self._set(job, VERIFYING)
            try:
                state = await self._call(
                    job, "POST", f"/uploads/{job.upload_id}/finalize", timeout=FINALIZE_TIMEOUT_S,
                )
            except RestartUpload:
                raise
            if state["status"] not in ("COMPLETED", "VERIFYING"):
                # e.g. a chunk went missing in between: look again.
                state = await self._call(job, "GET", f"/uploads/{job.upload_id}")

    async def _send_chunks(self, job: UploadJob, state: dict, paths: dict, missing: list) -> None:
        chunk_size = state["chunk_size"]
        queue: asyncio.Queue = asyncio.Queue()
        for item in missing:
            queue.put_nowait(item)
        workers = self.parallel_chunks
        # "Network-friendly": an error closes all slots but one, and they only
        # reopen one by one after chunks go through again. More parallel
        # requests do not help a link that is already struggling.
        gate = {"open": workers, "ok": 0}

        async def worker(slot: int) -> None:
            while True:
                while slot >= gate["open"]:
                    if queue.empty():
                        return
                    await asyncio.sleep(0.2)
                try:
                    part, index = queue.get_nowait()
                except asyncio.QueueEmpty:
                    return
                total = state[part]["total_size"]
                offset = index * chunk_size
                length = min(chunk_size, total - offset)
                data = await asyncio.to_thread(read_chunk, paths[part], offset, length)
                if len(data) != length:
                    raise RestartUpload(f"{paths[part].name} changed on disk during the upload", rehash=True)
                headers = {
                    "Content-Type": "application/octet-stream",
                    "X-Chunk-SHA256": hashlib.sha256(data).hexdigest(),
                }

                def on_failure() -> None:
                    gate["open"], gate["ok"] = 1, 0

                await self._call(
                    job, "PUT", f"/uploads/{job.upload_id}/{part}/chunks/{index}",
                    data=data, headers=headers, timeout=self.chunk_timeout_s, on_failure=on_failure,
                )
                gate["ok"] += 1
                if gate["ok"] >= RAMP_UP_AFTER_SUCCESSES and gate["open"] < workers:
                    gate["open"] += 1
                    gate["ok"] = 0
                job.sent_bytes += length
                if job.status != UPLOADING:
                    await self._set(job, UPLOADING)
                else:
                    await self._emit(job, force=False)

        tasks = [asyncio.create_task(worker(i)) for i in range(workers)]
        try:
            await asyncio.gather(*tasks)
        finally:
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    # ------------------------------------------------------------ HTTP

    async def _retrying(self, job: UploadJob, action: Callable[[], Awaitable[Any]],
                        on_failure: Callable[[], None] | None = None) -> Any:
        """Runs `action`, retrying _Transient failures for as long as it takes
        with exponential backoff + jitter. The job shows as "retrying" (the web
        app calls this Interrupted) with the reason and the attempt count."""
        while True:
            try:
                result = await action()
            except _Transient as exc:
                if on_failure is not None:
                    on_failure()
                job.retries += 1
                job.total_retries += 1
                delay = min(self.max_backoff_s, BACKOFF_BASE_S * (2 ** min(job.retries - 1, 16)))
                delay *= random.uniform(0.5, 1.0)
                logger.warning(
                    "Upload of %s interrupted (%s) -- attempt %d, trying again in %.1fs",
                    job.filename, exc, job.retries, delay,
                )
                await self._set(job, RETRYING, str(exc))
                await asyncio.sleep(delay)
                continue
            if job.retries:
                job.retries = 0
                job.error = None
            return result

    async def _call(self, job: UploadJob, method: str, path: str, *, json_body: Any = None,
                    data: bytes | None = None, headers: dict | None = None,
                    timeout: float = JSON_TIMEOUT_S, retry: bool = True,
                    on_failure: Callable[[], None] | None = None) -> dict:
        assert self._http is not None
        url = job.backend_url + path
        all_headers = {"Authorization": f"Bearer {job.token}", **(headers or {})}
        client_timeout = aiohttp.ClientTimeout(total=timeout, sock_connect=20)

        async def once() -> dict:
            try:
                async with self._http.request(
                    method, url, json=json_body, data=data, headers=all_headers, timeout=client_timeout,
                ) as resp:
                    text = await resp.text()
                    status = resp.status
            except asyncio.TimeoutError:
                raise _Transient("the server did not answer in time")
            except (aiohttp.ClientError, OSError) as exc:
                raise _Transient(f"no connection to the server ({type(exc).__name__})")

            try:
                payload = json.loads(text) if text else {}
            except ValueError:
                payload = {}
            if 200 <= status < 300 and isinstance(payload, dict):
                return payload
            detail = payload.get("detail") if isinstance(payload, dict) else None
            detail = detail if isinstance(detail, str) else f"HTTP {status}"
            if status in (401, 403):
                raise UploadError(AUTH_EXPIRED if status == 401 else detail)
            if status in (408, 425, 429) or status >= 500:
                raise _Transient(f"server answered {status}")
            if status == 404 and path != "/uploads":
                raise RestartUpload("the backend no longer has this upload")
            if status == 409 and method == "PUT":
                return {"conflict": True}       # state changed under us; the caller re-reads it
            if status == 409 and path.endswith("/finalize"):
                return {"status": "UPLOADING"}  # chunks missing after all; the caller re-reads
            if status == 422 and path.endswith("/finalize"):
                raise RestartUpload(detail, rehash=True)
            if status == 400 and method == "PUT":
                raise _Transient(f"chunk rejected ({detail})")   # damaged in transit: send it again
            raise UploadError(detail)

        if not retry:
            return await once()
        return await self._retrying(job, once, on_failure)
