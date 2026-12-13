"""Background resumable uploads (uploader.py) against a fake backend that
speaks the real protocol and can misbehave on purpose: drop connections,
answer 500, go away completely, reject the token, fail verification.
Also the quick-look preview added for the review screen.
Run:  python -m unittest discover -s tests -v"""

from __future__ import annotations

import asyncio
import hashlib
import os
import socket
import struct
import sys
import tempfile
import unittest
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

try:
    from aiohttp import web
    from aiohttp.test_utils import TestClient, TestServer

    import camera_manager as cm
    import retention
    import uploader as up
    from agent_settings import StorageSettings, load_settings
except ImportError as exc:  # agent dependencies not installed
    up = None
    IMPORT_ERROR = exc

CHUNK = 1000
SESSION = "11111111-1111-1111-1111-111111111111"
TRANSCRIPTION = "22222222-2222-2222-2222-222222222222"


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class FakeBackend:
    """In-memory version of the backend's /uploads API (routers/uploads.py)."""

    def __init__(self) -> None:
        self.uploads: dict[str, dict] = {}
        self.token = "good-token"
        self.puts = Counter()          # (upload_id, part, index) -> chunks STORED
        self.put_requests = 0
        self.fail_500 = 0              # next N chunk requests answer 500
        self.drop = 0                  # next N chunk requests: connection cut mid-request
        self.corrupt_finalize = 0      # next N finalize calls fail verification
        self.hold_after: int | None = None   # block chunk requests once this many are stored
        self.release = asyncio.Event()
        self.reached_hold = asyncio.Event()
        self.active_videos: set[str] = set()
        self.max_active_videos = 0
        self.max_parallel = 0
        self._in_flight = 0
        self.deleted: list[str] = []
        self.inits: list[dict] = []
        self.runner: web.AppRunner | None = None
        self.port = free_port()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    async def start(self) -> None:
        app = web.Application(client_max_size=64 * 1024 * 1024)
        app.router.add_post("/uploads", self.init)
        app.router.add_get("/uploads/{id}", self.status)
        app.router.add_put("/uploads/{id}/{part}/chunks/{index}", self.chunk)
        app.router.add_post("/uploads/{id}/finalize", self.finalize)
        app.router.add_delete("/uploads/{id}", self.delete)
        # Requests the test is holding must not delay a simulated crash.
        self.runner = web.AppRunner(app, shutdown_timeout=0.05)
        await self.runner.setup()
        await web.TCPSite(self.runner, "127.0.0.1", self.port).start()

    async def stop(self) -> None:
        if self.runner is not None:
            await self.runner.cleanup()
            self.runner = None

    def _auth(self, request) -> None:
        if request.headers.get("Authorization") != f"Bearer {self.token}":
            raise web.HTTPUnauthorized(text='{"detail": "expired"}', content_type="application/json")

    def _part(self, u: dict, part: str) -> dict | None:
        spec = u["parts"].get(part)
        if spec is None:
            return None
        total_chunks = -(-spec["size"] // CHUNK)
        have = sorted(spec["chunks"])
        return {
            "total_size": spec["size"], "total_chunks": total_chunks,
            "received_chunks": len(have), "received_bytes": sum(len(spec["chunks"][i]) for i in have),
            "missing_chunks": [i for i in range(total_chunks) if i not in spec["chunks"]],
        }

    def _state(self, u: dict) -> dict:
        return {
            "upload_id": u["id"], "status": u["status"], "error": u.get("error"), "chunk_size": CHUNK,
            "take_key": u["take_key"], "original": self._part(u, "original"), "preview": self._part(u, "preview"),
        }

    async def init(self, request):
        self._auth(request)
        body = await request.json()
        self.inits.append(body)
        key = (body["session_id"], body["transcription_id"], body["take_key"], body["angle"])
        u = next((x for x in self.uploads.values() if x["key"] == key and x["status"] != "CANCELLED"), None)
        if u is None or u["sha256"] != body["sha256"]:
            if u is not None:
                self.uploads.pop(u["id"])
            uid = f"up-{len(self.inits)}"
            u = {
                "id": uid, "key": key, "status": "PENDING", "take_key": body["take_key"], "sha256": body["sha256"],
                "parts": {"original": {"size": body["size"], "sha256": body["sha256"], "chunks": {}}},
                "body": body,
            }
            if body.get("preview"):
                u["parts"]["preview"] = {**body["preview"], "chunks": {}}
            self.uploads[uid] = u
        elif u["status"] == "FAILED":
            u["status"] = "PENDING"
        return web.json_response(self._state(u))

    def _get(self, request) -> dict:
        self._auth(request)
        u = self.uploads.get(request.match_info["id"])
        if u is None:
            raise web.HTTPNotFound(text='{"detail": "Upload not found"}', content_type="application/json")
        return u

    async def status(self, request):
        return web.json_response(self._state(self._get(request)))

    async def chunk(self, request):
        u = self._get(request)
        self.put_requests += 1
        part, index = request.match_info["part"], int(request.match_info["index"])
        if self.drop > 0:
            self.drop -= 1
            request.transport.close()          # the connection dies mid-chunk
            return web.Response()
        if self.fail_500 > 0:
            self.fail_500 -= 1
            return web.json_response({"detail": "boom"}, status=500)
        stored = sum(self.puts.values())
        if self.hold_after is not None and stored >= self.hold_after:
            self.reached_hold.set()
            await self.release.wait()
        self.active_videos.add(u["id"])
        self.max_active_videos = max(self.max_active_videos, len({x for x in self.active_videos}))
        self._in_flight += 1
        self.max_parallel = max(self.max_parallel, self._in_flight)
        try:
            data = await request.read()
            await asyncio.sleep(0.002)
        finally:
            self._in_flight -= 1
        if request.headers.get("X-Chunk-SHA256") != sha(data):
            return web.json_response({"detail": "Chunk SHA-256 does not match"}, status=400)
        if u["status"] not in ("PENDING", "UPLOADING"):
            return web.json_response({"detail": "no chunks"}, status=409)
        u["parts"][part]["chunks"][index] = data
        u["status"] = "UPLOADING"
        self.puts[u["id"], part, index] += 1
        return web.json_response({"index": index, "received": True, "duplicate": False})

    async def finalize(self, request):
        u = self._get(request)
        self.active_videos.discard(u["id"])
        state = self._state(u)
        if state["original"]["missing_chunks"] or (state["preview"] and state["preview"]["missing_chunks"]):
            return web.json_response({"detail": "Not all chunks"}, status=409)
        if self.corrupt_finalize > 0:
            self.corrupt_finalize -= 1
            u["status"], u["error"] = "FAILED", "SHA-256 mismatch"
            for spec in u["parts"].values():
                spec["chunks"].clear()
            return web.json_response({"detail": "SHA-256 mismatch on the original file"}, status=422)
        for spec in u["parts"].values():
            rebuilt = b"".join(spec["chunks"][i] for i in sorted(spec["chunks"]))
            assert sha(rebuilt) == spec["sha256"], "fake backend rebuilt a different file"
            spec["rebuilt"] = rebuilt
        u["status"] = "COMPLETED"
        return web.json_response(self._state(u))

    async def delete(self, request):
        u = self._get(request)
        u["status"] = "CANCELLED"
        self.deleted.append(u["id"])
        return web.json_response(self._state(u))

    def rebuilt(self, part: str = "original") -> list[bytes]:
        return [u["parts"][part]["rebuilt"] for u in self.uploads.values() if "rebuilt" in u["parts"].get(part, {})]


@unittest.skipIf(up is None, "agent dependencies not installed")
class UploaderTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        base = Path(self._tmp.name)
        self.recordings = base / "recordings"
        self.state = base / "uploads"
        self.recordings.mkdir()
        self.backend = FakeBackend()
        await self.backend.start()
        self.events: list[dict] = []
        self.completed: list[tuple] = []
        self.settings = SimpleNamespace(
            upload_concurrent_videos=1, upload_parallel_chunks=2, upload_chunk_mb=0,
            upload_chunk_timeout_s=10, upload_max_backoff_s=0.05,
        )
        self.patches = [
            mock.patch.object(up, "BACKOFF_BASE_S", 0.01),
            mock.patch.object(up, "VERIFY_POLL_S", 0.01),
            mock.patch.object(up, "WAIT_POLL_S", 0.02),
            mock.patch.object(up, "MISSING_FILE_GRACE_S", 0.2),
            mock.patch.object(up, "PROGRESS_EVENT_INTERVAL_S", 0.0),
        ]
        for p in self.patches:
            p.start()
        self.managers: list = []
        self.m = await self.new_manager()

    async def asyncTearDown(self):
        self.backend.release.set()
        for m in self.managers:
            await m.stop()
        await self.backend.stop()
        for p in self.patches:
            p.stop()
        self._tmp.cleanup()

    async def new_manager(self, **kwargs):
        async def on_event(ev):
            self.events.append(ev)

        async def on_completed(job):
            self.completed.append((job.take_id, job.camera_id, job.filename))

        async def ensure_preview(job, path):
            proxy = path.with_name(path.stem + "_web.mp4")
            return proxy if proxy.is_file() else None

        m = up.UploadManager(
            self.recordings, self.state, self.settings, on_event,
            ensure_preview=ensure_preview, on_completed=on_completed,
            origin_allowed=lambda origin: origin.startswith("http://127.0.0.1"), **kwargs,
        )
        await m.start()
        self.managers.append(m)
        return m

    def clip(self, camera="C111", name="GX010001.MP4", size=CHUNK * 7 + 123, take="take1", preview=0) -> bytes:
        folder = self.recordings / take / camera
        folder.mkdir(parents=True, exist_ok=True)
        data = os.urandom(size)
        (folder / name).write_bytes(data)
        if preview:
            (folder / (Path(name).stem + "_web.mp4")).write_bytes(os.urandom(preview))
        return data

    def request(self, clips=None, **over) -> dict:
        body = {
            "backendUrl": self.backend.url, "token": self.backend.token, "sessionId": SESSION,
            "transcriptionId": TRANSCRIPTION, "takeId": "take1", "isValid": True,
            "clips": clips or [{"cameraId": "C111", "filename": "GX010001.MP4", "angle": "FRONT",
                                "camera": {"serial_number": "C111"}}],
        }
        body.update(over)
        return body

    async def wait(self, m, *statuses, job_id=None, timeout=10.0):
        deadline = asyncio.get_running_loop().time() + timeout
        while True:
            jobs = [j for j in m.jobs.values() if job_id is None or j.job_id == job_id]
            if jobs and all(j.status in statuses for j in jobs):
                return jobs
            if asyncio.get_running_loop().time() > deadline:
                self.fail(f"timed out waiting for {statuses}: {[(j.filename, j.status, j.error) for j in jobs]}")
            await asyncio.sleep(0.01)

    # ------------------------------------------------------------------

    async def test_uploads_original_and_preview_byte_identical(self):
        data = self.clip(preview=CHUNK * 2 + 5)
        preview = (self.recordings / "take1" / "C111" / "GX010001_web.mp4").read_bytes()
        queued = await self.m.enqueue(self.request())
        self.assertEqual(queued[0]["status"], "queued")
        self.assertNotIn("token", queued[0])
        await self.wait(self.m, "completed")

        self.assertEqual(self.backend.rebuilt(), [data])                 # no compression, no change
        self.assertEqual(self.backend.rebuilt("preview"), [preview])
        init = self.backend.inits[0]
        self.assertEqual((init["size"], init["sha256"]), (len(data), sha(data)))
        self.assertEqual((init["angle"], init["is_valid"], init["camera"]), ("FRONT", True, {"serial_number": "C111"}))
        self.assertEqual(self.completed, [("take1", "C111", "GX010001.MP4")])
        job = next(iter(self.m.jobs.values()))
        self.assertEqual(job.sent_bytes, len(data) + len(preview))
        self.assertTrue((self.recordings / "take1" / "C111" / "GX010001.MP4").exists())   # original kept
        statuses = [e["upload"]["status"] for e in self.events]
        self.assertEqual(statuses[-1], "completed")
        self.assertIn("uploading", statuses)
        self.assertIn("verifying", statuses)
        self.assertLessEqual(self.backend.max_parallel, 2)

    async def test_angles_of_one_take_share_a_take_key_and_run_one_video_at_a_time(self):
        a = self.clip("C111")
        b = self.clip("C222")
        c = self.clip("C111", "GX010002.MP4")                # a later take: separate request
        await self.m.enqueue(self.request(clips=[
            {"cameraId": "C111", "filename": "GX010001.MP4", "angle": "FRONT"},
            {"cameraId": "C222", "filename": "GX010001.MP4", "angle": "LEFT"},
        ]))
        await self.m.enqueue(self.request(clips=[{"cameraId": "C111", "filename": "GX010002.MP4", "angle": "FRONT"}]))
        await self.wait(self.m, "completed")
        keys = [i["take_key"] for i in self.backend.inits]
        self.assertEqual(keys[0], keys[1])
        self.assertNotEqual(keys[0], keys[2])
        self.assertTrue(keys[0].startswith("take1:"))
        self.assertCountEqual(self.backend.rebuilt(), [a, b, c])
        self.assertEqual(self.backend.max_active_videos, 1)   # upload_concurrent_videos=1
        self.assertEqual(len(self.completed), 3)

    async def test_unstable_network_retries_without_resending_stored_chunks(self):
        data = self.clip(size=CHUNK * 12)
        self.backend.drop, self.backend.fail_500 = 4, 3
        await self.m.enqueue(self.request())
        await self.wait(self.m, "completed")
        self.assertEqual(self.backend.rebuilt(), [data])
        self.assertEqual(set(self.backend.puts.values()), {1})           # every chunk stored exactly once
        self.assertEqual(len(self.backend.puts), 12)
        job = next(iter(self.m.jobs.values()))
        self.assertGreaterEqual(job.total_retries, 3)                    # the failures were retried...
        self.assertGreater(self.backend.put_requests, 12 + 3)            # (some by the HTTP client itself)
        self.assertEqual(job.retries, 0)                                 # ...and it recovered
        retrying = [e["upload"] for e in self.events if e["upload"]["status"] == "retrying"]
        self.assertTrue(retrying and retrying[0]["error"])               # shown to the user while it happens

    async def test_backend_restart_mid_upload(self):
        data = self.clip(size=CHUNK * 10)
        self.backend.hold_after = 4
        await self.m.enqueue(self.request())
        await asyncio.wait_for(self.backend.reached_hold.wait(), 5)
        await self.backend.stop()                                        # backend goes away mid-upload
        await self.wait(self.m, "retrying")
        self.backend.hold_after = None
        self.backend.release.set()
        await self.backend.start()                                       # ... and comes back
        await self.wait(self.m, "completed")
        self.assertEqual(self.backend.rebuilt(), [data])
        self.assertEqual(set(self.backend.puts.values()), {1})

    async def test_agent_restart_resumes_from_what_the_backend_has(self):
        data = self.clip(size=CHUNK * 10)
        self.backend.hold_after = 4
        await self.m.enqueue(self.request())
        await asyncio.wait_for(self.backend.reached_hold.wait(), 5)
        await self.m.stop()                                              # agent "crashes" mid-upload
        stored_before = dict(self.backend.puts)
        self.assertIn(len(stored_before), (4, 5))                        # 2 chunks were in flight at the hold
        requests_before = self.backend.put_requests
        self.assertEqual(self.completed, [])
        self.backend.hold_after = None
        self.backend.release.set()

        m2 = await self.new_manager()                                    # agent starts again: only the job file is left
        self.assertEqual(len(m2.jobs), 1)
        await self.wait(m2, "completed")
        self.assertEqual(self.backend.rebuilt(), [data])
        self.assertEqual(len(self.backend.puts), 10)
        self.assertEqual(set(self.backend.puts.values()), {1})           # the early chunks were not sent again
        self.assertLessEqual(self.backend.put_requests - requests_before, 10 - len(stored_before) + 2)
        self.assertEqual(len(self.backend.uploads), 1)                   # same upload, not a second one
        self.assertEqual(len(self.completed), 1)

    async def test_pause_resume_and_cancel(self):
        data = self.clip(size=CHUNK * 10)
        self.backend.hold_after = 3
        job_id = (await self.m.enqueue(self.request()))[0]["id"]
        await asyncio.wait_for(self.backend.reached_hold.wait(), 5)
        self.assertEqual((await self.m.pause(job_id))["status"], "paused")
        self.backend.hold_after = None
        self.backend.release.set()
        await asyncio.sleep(0.1)
        self.assertEqual(self.m.jobs[job_id].status, "paused")           # stays paused
        self.assertEqual(self.completed, [])
        await self.m.resume(job_id)
        await self.wait(self.m, "completed")
        self.assertEqual(self.backend.rebuilt(), [data])
        self.assertEqual(set(self.backend.puts.values()), {1})

        other = self.clip("C222", size=CHUNK * 10)
        self.backend.hold_after = sum(self.backend.puts.values()) + 2
        self.backend.release.clear()
        self.backend.reached_hold.clear()
        job2 = (await self.m.enqueue(self.request(clips=[{"cameraId": "C222", "filename": "GX010001.MP4", "angle": "LEFT"}])))[0]["id"]
        await asyncio.wait_for(self.backend.reached_hold.wait(), 5)
        self.assertEqual((await self.m.cancel(job2))["status"], "cancelled")
        self.assertEqual(len(self.backend.deleted), 1)                   # server-side chunks freed
        self.assertEqual(len(self.completed), 1)                         # never reported as uploaded
        self.assertEqual((self.recordings / "take1" / "C222" / "GX010001.MP4").read_bytes(), other)
        with self.assertRaises(KeyError):
            await self.m.pause("nope")

    async def test_failed_verification_is_never_marked_uploaded(self):
        self.clip()
        self.backend.corrupt_finalize = 99
        await self.m.enqueue(self.request())
        jobs = await self.wait(self.m, "failed")
        self.assertIn("could not be verified", jobs[0].error)
        self.assertEqual(self.completed, [])
        self.assertTrue((self.recordings / "take1" / "C111" / "GX010001.MP4").exists())
        # One bad verification is recovered from by sending the file again.
        self.backend.corrupt_finalize = 1
        await self.m.resume(jobs[0].job_id)
        await self.wait(self.m, "completed")
        self.assertEqual(len(self.completed), 1)

    async def test_expired_token_fails_until_the_web_app_sends_a_new_one(self):
        data = self.clip()
        self.backend.token = "new-token"
        await self.m.enqueue(self.request(token="old-token"))
        jobs = await self.wait(self.m, "failed")
        self.assertIn("authorisation", jobs[0].error)
        await self.m.enqueue(self.request(token="new-token"))            # user clicks Upload again
        await self.wait(self.m, "completed")
        self.assertEqual(len(self.m.jobs), 1)
        self.assertEqual(self.backend.rebuilt(), [data])

    async def test_waits_for_a_clip_still_being_copied_off_the_camera(self):
        folder = self.recordings / "take1" / "C111"
        folder.mkdir(parents=True)
        part = folder / "GX010001.MP4.part"
        part.write_bytes(b"x" * 10)
        await self.m.enqueue(self.request())
        await self.wait(self.m, "waiting")
        await asyncio.sleep(0.4)                                         # longer than the "missing" grace period
        self.assertEqual(next(iter(self.m.jobs.values())).status, "waiting")
        data = os.urandom(CHUNK * 3)
        part.write_bytes(data)
        part.replace(folder / "GX010001.MP4")
        await self.wait(self.m, "completed")
        self.assertEqual(self.backend.rebuilt(), [data])

    async def test_missing_clip_fails_with_a_clear_message(self):
        await self.m.enqueue(self.request())
        jobs = await self.wait(self.m, "failed")
        self.assertIn("not on this computer", jobs[0].error)
        self.assertEqual(self.backend.inits, [])

    async def test_enqueue_validation(self):
        self.clip()
        bad = [
            self.request(backendUrl="https://evil.example.com/api"),      # not the web app's address
            self.request(backendUrl="file:///etc/passwd"),
            self.request(token=""),
            self.request(takeId="../../etc"),
            self.request(sessionId="not-a-uuid"),
            self.request(isValid="yes"),
            self.request(clips="all of them"),
            self.request(clips=[{"cameraId": "../x", "filename": "GX010001.MP4", "angle": "FRONT"}]),
            self.request(clips=[{"cameraId": "C111", "filename": "GX010001.MP4", "angle": "TOP"}]),
            self.request(clips=[{"cameraId": "C111", "filename": "GX010001_web.mp4", "angle": "FRONT"}]),
            self.request(clips=[{"cameraId": "C111", "filename": "a.MP4", "angle": "FRONT"},
                                {"cameraId": "C222", "filename": "a.MP4", "angle": "FRONT"}]),
            "nope",
        ]
        for body in bad:
            with self.assertRaises(ValueError, msg=str(body)[:80]):
                await self.m.enqueue(body)
        self.assertEqual(self.m.jobs, {})
        # A path in the filename is reduced to its name: nothing outside the take folder is read.
        queued = await self.m.enqueue(self.request(clips=[
            {"cameraId": "C111", "filename": "..\\..\\secret/GX010001.MP4", "angle": "FRONT"}]))
        self.assertEqual(queued[0]["filename"], "GX010001.MP4")
        # Asking again for the same clip does not create a second upload.
        again = await self.m.enqueue(self.request())
        self.assertEqual(again[0]["id"], queued[0]["id"])
        await self.wait(self.m, "completed")
        self.assertEqual(len(self.backend.uploads), 1)

    async def test_parallel_chunks_setting_and_slowdown_on_errors(self):
        self.settings.upload_parallel_chunks = 4
        self.clip(size=CHUNK * 40)
        await self.m.enqueue(self.request())
        await self.wait(self.m, "completed")
        self.assertGreater(self.backend.max_parallel, 1)
        self.assertLessEqual(self.backend.max_parallel, 4)
        self.settings.upload_parallel_chunks = 1
        self.backend.max_parallel = 0
        self.clip("C222", size=CHUNK * 10)
        await self.m.enqueue(self.request(clips=[{"cameraId": "C222", "filename": "GX010001.MP4", "angle": "LEFT"}]))
        await self.wait(self.m, "completed")
        self.assertEqual(self.backend.max_parallel, 1)

    async def test_settings(self):
        s = load_settings(config_file=Path(self._tmp.name) / "none.json", environ={
            "GOPRO_AGENT_UPLOAD_PARALLEL_CHUNKS": "3", "GOPRO_AGENT_UPLOAD_CHUNK_MB": "4",
        })
        m = up.UploadManager(self.recordings, self.state, s, on_event=None)
        self.assertEqual((m.parallel_chunks, m.max_videos, m.requested_chunk_bytes), (3, 1, 4 * 1024 * 1024))
        self.assertIsNone(up.UploadManager(self.recordings, self.state, StorageSettings(), None).requested_chunk_bytes)


# ---------------------------------------------------------------- quick preview


def box(kind: bytes, payload: bytes = b"") -> bytes:
    return struct.pack(">I4s", 8 + len(payload), kind) + payload


CLIP = box(b"ftyp", b"isom\0\0\0\0") + box(b"mdat", b"x" * 64) + box(b"moov", b"m" * 8)
LRV = box(b"ftyp", b"isom\0\0\0\0") + box(b"mdat", b"l" * 2000) + box(b"moov", b"m" * 8)


class LrvDriver:
    def __init__(self, serial, has_lrv=True):
        self.name = f"GoPro ({serial[-4:]})"
        self.has_lrv = has_lrv
        self.requested: list[str] = []
        self.release_original = asyncio.Event()

    async def prepare_for_take(self): ...
    async def set_shutter(self, enabled): ...
    async def close(self): ...

    async def get_last_captured_media(self):
        return "100GOPRO/GX010007.MP4", "GX010007.MP4"

    async def download_file(self, camera_path, local_file: Path):
        self.requested.append(camera_path)
        if camera_path.endswith(".LRV"):
            if not self.has_lrv:
                raise RuntimeError("404")
            local_file.write_bytes(LRV)
            return
        await self.release_original.wait()       # the big original takes its time
        local_file.write_bytes(CLIP)


@unittest.skipIf(up is None, "agent dependencies not installed")
class QuickPreviewTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "recordings"
        self.root.mkdir()
        self.patches = [
            mock.patch.object(cm, "RECORDINGS_DIR", self.root),
            mock.patch.object(cm, "WEB_PROXY_ENABLED", False),
        ]
        for p in self.patches:
            p.start()

        async def on_event(_ev): ...

        self.m = cm.CameraManager(on_event=on_event)
        self.m.ffprobe_path = None

    async def asyncTearDown(self):
        for p in self.patches:
            p.stop()
        self._tmp.cleanup()

    def add(self, serial, **kw):
        driver = LrvDriver(serial, **kw)
        self.m.cameras[serial] = cm.ManagedCamera(serial=serial, driver=driver, name=driver.name, ip="x", mdns_name="x")
        return driver

    def test_lrv_names(self):
        self.assertEqual(cm.lrv_camera_path("100GOPRO/GX010001.MP4"), "100GOPRO/GL010001.LRV")
        self.assertEqual(cm.lrv_camera_path("101GOPRO/GH020345.MP4"), "101GOPRO/GL020345.LRV")
        self.assertEqual(cm.lrv_camera_path("GX010001.mp4"), "GL010001.LRV")
        self.assertIsNone(cm.lrv_camera_path("100GOPRO/GOPR0001.MP4"))
        self.assertIsNone(cm.lrv_camera_path(""))

    async def test_quick_preview_is_ready_before_the_original_finishes_copying(self):
        driver = self.add("C111")
        await self.m.start_recording(take_id="take1")
        await self.m.stop_recording()
        for _ in range(100):
            await asyncio.sleep(0.01)
            if self.m.find_quick_preview("C111", "100GOPRO/GX010007.MP4"):
                break
        quick = self.m.find_quick_preview("C111", "100GOPRO/GX010007.MP4")
        self.assertIsNotNone(quick)                                       # watchable already...
        self.assertEqual(quick.name, "GX010007_lrv.mp4")
        self.assertEqual(quick.read_bytes(), LRV)
        self.assertFalse((self.root / "take1" / "C111" / "GX010007.MP4").exists())   # ...original still copying
        self.assertTrue(self.m.is_downloading("take1", "C111", "GX010007.MP4"))
        self.assertEqual(driver.requested[0], "100GOPRO/GL010007.LRV")    # asked for first

        driver.release_original.set()
        for _ in range(100):
            await asyncio.sleep(0.01)
            if not self.m._downloading:
                break
        self.assertEqual((self.root / "take1" / "C111" / "GX010007.MP4").read_bytes(), CLIP)
        self.assertFalse(self.m.is_downloading("take1", "C111", "GX010007.MP4"))

    async def test_camera_without_lrv_still_gets_its_original(self):
        driver = self.add("C222", has_lrv=False)
        driver.release_original.set()
        await self.m.start_recording(take_id="take1")
        await self.m.stop_recording()
        for _ in range(100):
            await asyncio.sleep(0.01)
            if (self.root / "take1" / "C222" / "GX010007.MP4").exists():
                break
        self.assertTrue((self.root / "take1" / "C222" / "GX010007.MP4").exists())
        self.assertIsNone(self.m.find_quick_preview("C222", "100GOPRO/GX010007.MP4"))
        self.assertFalse(list(self.root.rglob("*.part")))

    async def test_stream_route_serves_quick_preview_then_web_copy(self):
        import agent_server

        folder = self.root / "take1" / "C111"
        folder.mkdir(parents=True)
        (folder / "GX010007_lrv.mp4").write_bytes(LRV)
        # RECORDINGS_DIR too: another test module may have imported
        # agent_server with a temporary folder that no longer exists.
        with mock.patch.object(agent_server, "manager", self.m), \
                mock.patch.object(agent_server, "RECORDINGS_DIR", self.root):
            async with TestClient(TestServer(agent_server.build_app())) as client:
                url = "/media/stream/C111?path=100GOPRO%2FGX010007.MP4"
                resp = await client.get(url, headers={"Range": "bytes=0-99"})
                self.assertEqual(resp.status, 206)                        # seeking works
                self.assertEqual(await resp.read(), LRV[:100])
                self.assertEqual(resp.headers["Cache-Control"], "no-store")
                web_copy = os.urandom(3000)
                (folder / "GX010007_web.mp4").write_bytes(web_copy)       # the full-quality copy appears
                resp = await client.get(url)
                self.assertEqual(await resp.read(), web_copy)

    def test_retention_treats_quick_preview_as_a_copy(self):
        folder = self.root / "take1" / "C111"
        folder.mkdir(parents=True)
        for name in ("GX010007.MP4", "GX010007_web.mp4", "GX010007_lrv.mp4"):
            (folder / name).write_bytes(CLIP)
        self.assertEqual(retention.clip_stem("GX010007_lrv.mp4"), "GX010007")
        self.assertFalse(retention.is_original(folder / "GX010007_lrv.mp4"))
        self.assertTrue(retention.is_original(folder / "GX010007.MP4"))
        settings = StorageSettings(keep_originals_days=7)
        report = retention.run_cleanup(self.root, settings)
        self.assertEqual(sorted(p.name for p in folder.iterdir()),
                         ["GX010007.MP4", "GX010007_lrv.mp4", "GX010007_web.mp4"])   # nothing without a marker
        self.assertEqual(report.kept_unconfirmed, 1)
        retention.mark_uploaded(self.root, "take1", [("C111", "GX010007.MP4")])
        retention.run_cleanup(self.root, settings)
        self.assertEqual(sorted(p.name for p in folder.iterdir()), ["GX010007.MP4", "GX010007.uploaded"])

    async def test_quick_preview_falls_back_to_software_decoding(self):
        """The hardware decoder is tried first; a PC without one still gets
        its preview, and the playback copy never uses hardware decoding."""
        src = self.root / "GX010009.MP4"
        src.write_bytes(CLIP)
        calls = []

        class FakeFfmpeg:
            def __init__(self, args):
                self.args, self.returncode = args, None

            async def communicate(self):
                if "-hwaccel" in self.args:
                    self.returncode = 1
                    return b"", b"Device creation failed"
                Path(self.args[-1]).write_bytes(b"v" * 4096)
                self.returncode = 0
                return b"", b""

        async def fake_exec(*args, **_kw):
            calls.append(args)
            return FakeFfmpeg(args)

        with mock.patch.object(cm, "WEB_PROXY_ENABLED", True), mock.patch.object(cm, "FFMPEG_PATH", "ffmpeg"), \
                mock.patch.object(cm, "QUICK_PREVIEW_HWACCELS", ["d3d11va"]), \
                mock.patch.object(cm.asyncio, "create_subprocess_exec", fake_exec):
            quick = await cm.make_quick_preview(src)
            web = await cm.make_web_proxy(src)
        self.assertEqual(quick.name, "GX010009_lrv.mp4")
        self.assertEqual(["-hwaccel" in c for c in calls], [True, False, False])
        self.assertEqual(web.name, "GX010009_web.mp4")
        self.assertIn("scale=1920:1080", calls[2])                    # playback copy unchanged
        self.assertFalse(list(self.root.glob("*.tmp.mp4")))


if __name__ == "__main__":
    unittest.main()
