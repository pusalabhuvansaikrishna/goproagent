"""End-to-end checks of the recording -> download -> validate -> confirm ->
cleanup flow with a fake camera driver (no GoPro needed).
Run:  python -m unittest discover -s tests -v"""

from __future__ import annotations

import asyncio
import struct
import sys
import tempfile
import unittest
from collections import namedtuple
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

try:
    from aiohttp.test_utils import TestClient, TestServer

    import camera_manager as cm
    import retention
    from agent_settings import GB, StorageSettings
except ImportError as exc:  # agent dependencies not installed
    cm = None
    IMPORT_ERROR = exc


def box(kind: bytes, payload: bytes = b"") -> bytes:
    return struct.pack(">I4s", 8 + len(payload), kind) + payload


GOOD = box(b"ftyp", b"isom\0\0\0\0") + box(b"mdat", b"x" * 64) + box(b"moov", b"m" * 8)
TRUNCATED = box(b"ftyp", b"isom\0\0\0\0") + struct.pack(">I4s", 100_000, b"mdat") + b"x" * 64
Usage = namedtuple("Usage", "total used free")


class FakeDriver:
    def __init__(self, serial, payload):
        self.name = f"GoPro ({serial[-4:]})"
        self.payload = payload
        self.n = 0

    async def prepare_for_take(self): ...
    async def set_shutter(self, enabled): ...
    async def close(self): ...

    async def get_last_captured_media(self):
        self.n += 1
        return f"100GOPRO/GX01{self.n:04d}.MP4", f"GX01{self.n:04d}.MP4"

    async def download_file(self, camera_path, local_file: Path):
        if isinstance(self.payload, Exception):
            local_file.write_bytes(b"partial")
            raise self.payload
        local_file.write_bytes(self.payload)


@unittest.skipIf(cm is None, "agent dependencies not installed")
class AgentFlow(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "recordings"
        self.root.mkdir()
        self.patches = [
            mock.patch.object(cm, "RECORDINGS_DIR", self.root),
            mock.patch.object(cm, "WEB_PROXY_ENABLED", False),
            mock.patch("retention.shutil.disk_usage", side_effect=lambda _p: Usage(250 * GB, 0, self.free)),
        ]
        for p in self.patches:
            p.start()
        self.free = 100 * GB
        self.events: list[dict] = []

        async def on_event(ev):
            self.events.append(ev)

        self.m = cm.CameraManager(on_event=on_event)
        self.m.settings = StorageSettings(keep_originals_days=0)
        self.m.ffprobe_path = None  # structure check only (deterministic)

    async def asyncTearDown(self):
        for p in self.patches:
            p.stop()
        self._tmp.cleanup()

    def add_cam(self, serial, payload):
        self.m.cameras[serial] = cm.ManagedCamera(
            serial=serial, driver=FakeDriver(serial, payload), name=f"GoPro ({serial[-4:]})", ip="x", mdns_name="x"
        )

    async def record(self, take="take1"):
        await self.m.start_recording(take_id=take)
        await self.m.stop_recording()
        await self.wait_downloads()

    async def wait_downloads(self):
        for _ in range(50):  # downloads run in a background task
            await asyncio.sleep(0.02)
            if not self.m._downloading and not any(self.root.rglob("*.part")):
                break
        await asyncio.sleep(0.05)

    def types(self):
        return [e["type"] for e in self.events]

    async def test_refuses_to_record_when_disk_nearly_full(self):
        self.add_cam("C111", GOOD)
        self.free = 5 * GB
        with self.assertRaisesRegex(RuntimeError, "Not enough disk space"):
            await self.m.start_recording(take_id="t")
        self.assertEqual(self.m.state, "idle")

    async def test_warns_when_disk_low_but_records(self):
        self.add_cam("C111", GOOD)
        self.free = 15 * GB
        await self.m.start_recording(take_id="t")
        self.assertEqual(self.m.state, "recording")
        self.assertIn("warning", self.types())

    async def test_good_clip_is_validated_and_renamed(self):
        self.add_cam("C111", GOOD)
        await self.record()
        self.assertTrue((self.root / "take1" / "C111" / "GX010001.MP4").exists())
        self.assertFalse(list(self.root.rglob("*.part")))
        self.assertNotIn("clipFailed", self.types())

    async def test_truncated_clip_is_quarantined_and_reported(self):
        self.add_cam("C222", TRUNCATED)
        await self.record()
        self.assertFalse((self.root / "take1" / "C222" / "GX010001.MP4").exists())
        self.assertTrue((self.root / "_failed" / "take1" / "C222" / "GX010001.MP4").exists())
        failed = [e for e in self.events if e["type"] == "clipFailed"]
        self.assertEqual(len(failed), 1)
        self.assertIn("unplayable", failed[0]["error"])
        # Browsers that reconnect see the failure too.
        self.assertTrue(self.m.last_recording_complete_event["previews"]["C222"][0]["error"])

    async def test_empty_clip_is_deleted_and_reported(self):
        self.add_cam("C333", b"")
        await self.record()
        self.assertFalse([p for p in self.root.rglob("*") if p.is_file()])
        self.assertIn("clipFailed", self.types())

    async def test_interrupted_download_leaves_no_file(self):
        self.add_cam("C444", OSError("connection dropped"))
        await self.record()
        self.assertFalse([p for p in self.root.rglob("*") if p.is_file()])
        self.assertIn("clipFailed", self.types())

    async def test_camera_disconnected_mid_recording_is_reported(self):
        self.add_cam("C555", GOOD)
        self.add_cam("C666", GOOD)
        await self.m.start_recording(take_id="t")
        self.m.cameras.pop("C666")
        await self.m.stop_recording()
        await self.wait_downloads()
        segs = self.m.last_recording_complete_event["previews"]["C666"]
        self.assertIn("disconnected during recording", segs[0]["error"])

    async def test_not_downloaded_when_disk_below_floor(self):
        self.add_cam("C777", GOOD)
        await self.m.start_recording(take_id="take1")
        self.free = 1 * GB
        await self.m.stop_recording()
        await asyncio.sleep(0.1)
        self.assertFalse([p for p in self.root.rglob("*") if p.is_file()])
        self.assertIn("clipFailed", self.types())

    async def test_upload_endpoint_then_cleanup(self):
        import agent_server

        self.add_cam("C888", GOOD)
        await self.record()
        clip = self.root / "take1" / "C888" / "GX010001.MP4"
        self.assertTrue(clip.exists())

        with mock.patch.object(agent_server, "manager", self.m), \
                mock.patch.object(agent_server, "RECORDINGS_DIR", self.root):
            app = _build_app_without_static(agent_server)
            async with TestClient(TestServer(app)) as client:
                r = await client.post("/takes/take1/uploaded", json={"clips": []})
                self.assertEqual(r.status, 400)
                r = await client.post("/takes/..%2Fetc/uploaded", json={"clips": [{"cameraId": "C888",
                                                                                  "filename": "GX010001.MP4"}]})
                self.assertIn(r.status, (400, 404))
                self.assertTrue(clip.exists())
                r = await client.post("/takes/take1/uploaded",
                                      json={"clips": [{"cameraId": "C888", "filename": "GX010001.MP4"}]})
                body = await r.json()
                self.assertEqual(r.status, 200, body)
                self.assertEqual(len(body["marked"]), 1)
                self.assertFalse(clip.exists())  # keep_originals_days=0 -> deleted at once

                r = await client.get("/storage")
                body = await r.json()
                self.assertEqual(body["disk"]["level"], "ok")
                self.assertIn("recordingsBytes", body)


def _build_app_without_static(agent_server):
    """build_app() with the static routes pointed at the temp folder."""
    from aiohttp import web

    from cors import cors_middleware

    app = web.Application(middlewares=[cors_middleware])
    app.router.add_get("/storage", agent_server.storage_handler)
    app.router.add_post("/takes/{takeId}/uploaded", agent_server.take_uploaded_handler)
    return app


if __name__ == "__main__":
    unittest.main()


@unittest.skipIf(cm is None, "agent dependencies not installed")
class UsbDiscoveryHelpers(unittest.TestCase):
    def test_usb_ip_for_serial(self):
        self.assertEqual(cm.usb_ip_for_serial("C3501324500711"), "172.27.111.51")
        self.assertIsNone(cm.usb_ip_for_serial("C35013245007AB"))

    def test_finds_camera_address_from_local_interfaces(self):
        IP = namedtuple("IP", "ip")
        Adapter = namedtuple("Adapter", "ips")
        adapters = [
            Adapter([IP("192.168.1.20"), IP(("fe80::1", 0, 0))]),
            Adapter([IP("172.27.111.55")]),   # this computer on the GoPro USB network
            Adapter([IP("172.20.5.3")]),      # Docker-style network, not a GoPro
        ]
        with mock.patch.object(cm.ifaddr, "get_adapters", return_value=adapters):
            self.assertEqual(cm.gopro_usb_camera_ips(), ["172.27.111.51"])
