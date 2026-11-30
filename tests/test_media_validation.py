"""Clip validation tests.  Run:  python -m unittest discover -s tests -v

The ffprobe tests make a real 1-second clip with ffmpeg and cut it short the
same way an interrupted copy does (GX016369/70/71 on Nov 10). They are
skipped if ffmpeg/ffprobe are not installed."""

from __future__ import annotations

import asyncio
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from media_validation import check_mp4_structure, find_ffprobe, validate_clip  # noqa: E402


def box(kind: bytes, payload: bytes = b"") -> bytes:
    return struct.pack(">I4s", 8 + len(payload), kind) + payload


FTYP = box(b"ftyp", b"isom" + b"\0" * 4)


class StructureCheck(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def write(self, data: bytes) -> Path:
        p = self.dir / "clip.MP4"
        p.write_bytes(data)
        return p

    def test_valid(self):
        self.assertTrue(check_mp4_structure(self.write(FTYP + box(b"mdat", b"x" * 50) + box(b"moov", b"m"))).ok)

    def test_valid_with_64bit_mdat(self):
        payload = b"x" * 40
        mdat = struct.pack(">I4sQ", 1, b"mdat", 16 + len(payload)) + payload
        self.assertTrue(check_mp4_structure(self.write(FTYP + mdat + box(b"moov", b"m"))).ok)

    def test_zero_bytes(self):
        r = check_mp4_structure(self.write(b""))
        self.assertFalse(r.ok)
        self.assertTrue(r.empty)
        self.assertIn("0 bytes", r.reason)

    def test_missing_file(self):
        self.assertFalse(check_mp4_structure(self.dir / "nope.MP4").ok)

    def test_cut_off_mdat(self):
        data = FTYP + struct.pack(">I4s", 8 + 1_000_000, b"mdat") + b"x" * 500
        r = check_mp4_structure(self.write(data))
        self.assertFalse(r.ok)
        self.assertFalse(r.empty)
        self.assertIn("truncated", r.reason)

    def test_no_moov(self):
        r = check_mp4_structure(self.write(FTYP + box(b"mdat", b"x" * 50)))
        self.assertFalse(r.ok)
        self.assertIn("moov atom not found", r.reason)

    def test_mdat_size_zero_runs_to_eof_without_moov(self):
        # What a GoPro file looks like while it is still being written.
        data = FTYP + struct.pack(">I4s", 0, b"mdat") + b"x" * 100
        self.assertFalse(check_mp4_structure(self.write(data)).ok)

    def test_garbage(self):
        self.assertFalse(check_mp4_structure(self.write(b"\x00\x00\x00\x10junkjunkjunkjunk" * 3)).ok)
        self.assertFalse(check_mp4_structure(self.write(b"hello world, not a video")).ok)


FFMPEG = shutil.which("ffmpeg")
FFPROBE = find_ffprobe(FFMPEG)


@unittest.skipUnless(FFMPEG and FFPROBE, "ffmpeg/ffprobe not installed")
class FfprobeCheck(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.good = Path(cls._tmp.name) / "GX010001.MP4"
        subprocess.run(
            [FFMPEG, "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=size=320x240:rate=10",
             "-t", "1", "-c:v", "mpeg4", str(cls.good)],
            check=True,
        )

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def run_validate(self, p: Path):
        return asyncio.run(validate_clip(p, FFPROBE))

    def test_good_clip_passes(self):
        r = self.run_validate(self.good)
        self.assertTrue(r.ok, r.reason)

    def test_truncated_clip_fails(self):
        cut = self.good.with_name("GX016369.MP4")
        cut.write_bytes(self.good.read_bytes()[: self.good.stat().st_size // 2])
        r = self.run_validate(cut)
        self.assertFalse(r.ok)

    def test_ffprobe_alone_rejects_file_without_moov(self):
        # Bypass the structure check to confirm ffprobe agrees ("moov atom not found").
        from media_validation import ffprobe_check

        cut = self.good.with_name("GX016370.MP4")
        data = self.good.read_bytes()
        # Cut right before the moov box: all video data present, index missing.
        cut.write_bytes(data[: data.find(b"moov") - 4])
        r = asyncio.run(ffprobe_check(cut, FFPROBE))
        self.assertFalse(r.ok)

    def test_empty_clip_fails(self):
        empty = self.good.with_name("GX016371.MP4")
        empty.write_bytes(b"")
        r = self.run_validate(empty)
        self.assertFalse(r.ok)
        self.assertTrue(r.empty)


if __name__ == "__main__":
    unittest.main()
