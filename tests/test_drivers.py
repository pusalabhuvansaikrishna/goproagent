"""Driver tests against a fake GoPro HTTP server (no camera needed).
Run:  python -m unittest discover -s tests -v"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import aiohttp  # noqa: E402
from aiohttp import web  # noqa: E402
from aiohttp.test_utils import TestServer  # noqa: E402

import gopro_drivers as gd  # noqa: E402


class FakeOpenGoPro:
    """Answers the Open GoPro HTTP API the way a HERO11/12 does over USB."""

    def __init__(self):
        self.requests: list[str] = []
        self.encoding = False
        self.busy_polls = 0  # report busy for this many /state polls
        self.clip = 0
        self.wired_status = 200
        self.group = 1000
        self.last = None

    def app(self) -> web.Application:
        app = web.Application()
        app.router.add_get("/{tail:.*}", self.handle)
        return app

    async def handle(self, request: web.Request) -> web.Response:
        path = request.path_qs
        self.requests.append(path)
        p = request.path
        if p == "/gopro/camera/control/wired_usb":
            return web.json_response({}, status=self.wired_status)
        if p == "/gopro/camera/info":
            return web.json_response({"model_name": "HERO12 Black", "serial_number": "C3501324500711",
                                      "firmware_version": "H23.01.01.10.00"})
        if p == "/gopro/version":
            return web.json_response({"version": "2.0"})
        if p == "/gopro/camera/state":
            busy = self.busy_polls > 0
            self.busy_polls = max(0, self.busy_polls - 1)
            return web.json_response({"status": {"8": int(busy), "10": int(self.encoding), "70": 88, "2": 3,
                                                 "54": 1024 * 1024}})
        if p == "/gopro/camera/presets/set_group":
            self.group = int(request.query["id"])
            return web.json_response({})
        if p == "/gopro/camera/shutter/start":
            self.clip += 1
            if self.group == 1001:  # photo: file appears at once
                self.last = f"GOPR{self.clip:04d}.JPG"
            else:
                self.encoding = True
            return web.json_response({})
        if p == "/gopro/camera/shutter/stop":
            if self.encoding:
                self.last = f"GX01{self.clip:04d}.MP4"
            self.encoding = False
            return web.json_response({})
        if p == "/gopro/media/last_captured":
            if self.last is None:
                return web.json_response({}, status=404)
            return web.json_response({"folder": "100GOPRO", "file": self.last})
        if p.startswith("/videos/DCIM/"):
            return web.Response(body=b"VIDEO" * 1000)
        if p in ("/gopro/camera/stream/start", "/gopro/camera/stream/stop",
                 "/gopro/camera/analytics/set_client_info", "/gopro/camera/keep_alive"):
            return web.json_response({})
        return web.json_response({"error": "unknown"}, status=404)


class OpenGoProDriverTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.cam = FakeOpenGoPro()
        self.server = TestServer(self.cam.app(), host="127.0.0.1")
        await self.server.start_server()
        self.session = aiohttp.ClientSession()
        self.patches = [
            mock.patch.object(gd, "HTTP_PORT", self.server.port),
            mock.patch.object(gd, "OGP_STATE_POLL_S", 0.01),
            mock.patch.object(gd, "MEDIA_POLL_INITIAL_DELAY_S", 0.01),
            mock.patch.object(gd, "ENABLE_WIRED_RETRY_DELAY_S", 0.01),
            mock.patch.object(gd, "PROBE_INFO_RETRY_DELAY_S", 0.01),
        ]
        for p in self.patches:
            p.start()

    async def asyncTearDown(self):
        for p in self.patches:
            p.stop()
        await self.session.close()
        await self.server.close()

    async def connect(self):
        return await gd.detect_and_connect("C3501324500711", "127.0.0.1", self.session)

    async def test_detects_open_gopro_and_reads_metadata(self):
        d = await self.connect()
        self.assertIsInstance(d, gd.OpenGoProCameraDriver)
        self.assertEqual(d.name, "HERO12 Black (0711)")
        self.assertEqual(d.metadata.firmware_version, "H23.01.01.10.00")
        self.assertEqual(self.cam.requests[0], "/gopro/camera/control/wired_usb?p=1")
        self.assertIn("/gopro/camera/presets/set_group?id=1000", self.cam.requests)

    async def test_record_take_and_download(self):
        d = await self.connect()
        await d.prepare_for_take()
        await d.set_shutter(True)
        self.assertTrue(self.cam.encoding)
        await d.set_shutter(False)
        camera_path, filename = await d.get_last_captured_media()
        self.assertEqual((camera_path, filename), ("100GOPRO/GX010001.MP4", "GX010001.MP4"))
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "clip.part"
            await d.download_file(camera_path, out)
            self.assertEqual(out.read_bytes(), b"VIDEO" * 1000)
        self.assertIn("/videos/DCIM/100GOPRO/GX010001.MP4", self.cam.requests)

    async def test_second_take_ignores_previous_clip(self):
        d = await self.connect()
        for expected in ("GX010001.MP4", "GX010002.MP4"):
            await d.prepare_for_take()
            await d.set_shutter(True)
            await d.set_shutter(False)
            self.assertEqual((await d.get_last_captured_media())[1], expected)

    async def test_waits_while_camera_busy_then_sends(self):
        d = await self.connect()
        self.cam.busy_polls = 3
        await d.set_shutter(True)
        state_polls = [r for r in self.cam.requests if r == "/gopro/camera/state"]
        self.assertGreaterEqual(len(state_polls), 4)
        self.assertTrue(self.cam.encoding)

    async def test_busy_forever_does_not_hang(self):
        d = await self.connect()
        self.cam.busy_polls = 10 ** 9
        with mock.patch.object(gd, "OGP_READY_TIMEOUT_S", 0.2):
            await d._load_preset_group(gd.OGP_PRESET_GROUP_PHOTO)  # returns after the timeout

    async def test_preview_and_status(self):
        d = await self.connect()
        await d.start_preview()
        await d.stop_preview()
        self.assertIn(f"/gopro/camera/stream/start?port={gd.PREVIEW_UDP_PORT}", self.cam.requests)
        self.assertIn("/gopro/camera/stream/stop", self.cam.requests)
        st = await d.get_status()
        self.assertEqual(st["batteryPercent"], 88)
        self.assertTrue(await d.is_reachable())

    async def test_photo(self):
        d = await self.connect()
        _path, name = await d.capture_photo()
        self.assertEqual(name, "GOPR0001.JPG")
        groups = [r for r in self.cam.requests if r.startswith("/gopro/camera/presets/set_group")]
        self.assertEqual(groups[-2:], ["/gopro/camera/presets/set_group?id=1001",
                                       "/gopro/camera/presets/set_group?id=1000"])

    async def test_wired_control_http_500_raises_with_hint(self):
        self.cam.wired_status = 500
        with self.assertRaisesRegex(gd.CameraUnreachable, "GoPro Connect"):
            await self.connect()




class FakeHero8:
    """A HERO8 Black over USB ("GoPro Connect"): legacy gpControl API only."""

    def __init__(self):
        self.requests: list[str] = []
        self.encoding = False
        self.files: list[str] = ["GX010100.MP4"]  # already on the card

    def app(self) -> web.Application:
        app = web.Application()
        app.router.add_get("/{tail:.*}", self.handle)
        return app

    async def handle(self, request: web.Request) -> web.Response:
        self.requests.append(request.path_qs)
        p, q = request.path, request.query
        if p == "/gp/gpControl/info":
            return web.json_response({"info": {"model_name": "HERO8 Black", "serial_number": "C3221324786472",
                                               "firmware_version": "HD8.01.02.51.00"}})
        if p == "/gp/gpControl/status":
            return web.json_response({"status": {"8": 0, "10": int(self.encoding), "43": 0, "70": 64, "2": 2,
                                                 "54": 2048}})
        if p == "/gp/gpControl/command/mode":
            return web.json_response({})
        if p == "/gp/gpControl/command/shutter":
            if q.get("p") == "1":
                self.encoding = True
            elif self.encoding:
                self.encoding = False
                self.files.append(f"GX01{100 + len(self.files):04d}.MP4")
            return web.json_response({})
        if p == "/gp/gpMediaList":
            return web.json_response({"media": [{"d": "100GOPRO", "fs": [
                {"n": n, "cre": str(1700000000 + i)} for i, n in enumerate(self.files)]}]})
        if p.startswith("/videos/DCIM/"):
            return web.Response(body=b"H8VIDEO" * 100)
        # Everything Open GoPro-only is missing on a HERO8.
        return web.json_response({"error": "not found"}, status=404)


class LegacyHero8DriverTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.cam = FakeHero8()
        self.server = TestServer(self.cam.app(), host="127.0.0.1")
        await self.server.start_server()
        self.session = aiohttp.ClientSession()
        self.patches = [mock.patch.object(gd, name, value) for name, value in (
            ("HTTP_PORT", self.server.port), ("MEDIA_POLL_INITIAL_DELAY_S", 0.01),
            ("LEGACY_STATE_POLL_INTERVAL_S", 0.01), ("ENABLE_WIRED_RETRY_DELAY_S", 0.01),
            ("PROBE_INFO_RETRY_DELAY_S", 0.01), ("POST_SHUTTER_SETTLE_S", 0.0),
        ) if hasattr(gd, name)]
        for p in self.patches:
            p.start()

    async def asyncTearDown(self):
        for p in self.patches:
            p.stop()
        await self.session.close()
        await self.server.close()

    async def test_probe_serial_falls_back_to_gpcontrol(self):
        self.assertEqual(await gd.probe_serial(self.session, "127.0.0.1"), "C3221324786472")

    async def test_hero8_connects_with_legacy_driver(self):
        d = await gd.detect_and_connect("C3221324786472", "127.0.0.1", self.session)
        self.assertIsInstance(d, gd.LegacyCameraDriver)
        self.assertEqual(d.name, "HERO8 Black (6472)")
        self.assertEqual(d.metadata.protocol, "legacy")

    async def test_hero8_record_take_and_download(self):
        d = await gd.detect_and_connect("C3221324786472", "127.0.0.1", self.session)
        await d.prepare_for_take()
        await d.set_shutter(True)
        await d.set_shutter(False)
        camera_path, filename = await d.get_last_captured_media()
        self.assertEqual(filename, "GX010101.MP4")
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "clip.part"
            await d.download_file(camera_path, out)
            self.assertEqual(out.read_bytes(), b"H8VIDEO" * 100)
        st = await d.get_status()
        self.assertEqual(st["batteryPercent"], 64)


if __name__ == "__main__":
    unittest.main()
