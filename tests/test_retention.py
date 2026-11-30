"""Retention / cleanup tests.  Run:  python -m unittest discover -s tests -v"""

from __future__ import annotations

import json
import os
import struct
import sys
import tempfile
import time
import unittest
from collections import namedtuple
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import retention  # noqa: E402
from agent_settings import GB, StorageSettings, load_settings  # noqa: E402

DAY = 86400
NOW = time.time()


def box(kind: bytes, payload: bytes = b"") -> bytes:
    return struct.pack(">I4s", 8 + len(payload), kind) + payload


VALID_MP4 = box(b"ftyp", b"isom" + b"\0" * 4) + box(b"mdat", b"x" * 64) + box(b"moov", b"y" * 16)
TRUNCATED_MP4 = (box(b"ftyp", b"isom" + b"\0" * 4) + struct.pack(">I4s", 8 + 10_000, b"mdat") + b"x" * 100)


class RetentionTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "recordings"
        self.root.mkdir()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def clip(self, take="take1", cam="CAM1", stem="GX010001", web=True, age_days=0.0, data=VALID_MP4):
        d = self.root / take / cam
        d.mkdir(parents=True, exist_ok=True)
        files = [d / f"{stem}.MP4"]
        files[0].write_bytes(data)
        if web:
            files.append(d / f"{stem}_web.mp4")
            files[1].write_bytes(VALID_MP4)
        t = NOW - age_days * DAY
        for f in files:
            os.utime(f, (t, t))
        return files

    def confirm(self, take="take1", cam="CAM1", stem="GX010001", days_ago=0.0):
        when = datetime.fromtimestamp(NOW - days_ago * DAY, tz=timezone.utc)
        return retention.write_marker(self.root / take / cam, stem, when=when)

    def cleanup(self, dry_run=False, is_busy=None, only_takes=None, **settings):
        return retention.run_cleanup(
            self.root, StorageSettings(**settings), now=NOW, is_busy=is_busy,
            dry_run=dry_run, only_takes=only_takes,
        )


class UnconfirmedClipsAreNeverDeleted(RetentionTestCase):
    def test_old_unuploaded_clip_is_kept(self):
        orig, web = self.clip(age_days=400)
        report = self.cleanup(keep_originals_days=0)
        self.assertTrue(orig.exists())
        self.assertTrue(web.exists())
        self.assertEqual(report.deleted, [])
        self.assertEqual(report.kept_unconfirmed, 1)

    def test_original_without_web_copy_but_valid_is_kept(self):
        (orig,) = self.clip(web=False, age_days=30)
        self.cleanup(keep_originals_days=0)
        self.assertTrue(orig.exists())


class ConfirmedClips(RetentionTestCase):
    def test_web_copy_deleted_immediately_original_kept_until_retention(self):
        orig, web = self.clip()
        marker = self.confirm(days_ago=1)
        self.cleanup(keep_originals_days=7)
        self.assertFalse(web.exists())
        self.assertTrue(orig.exists())
        self.assertTrue(marker.exists())

    def test_original_deleted_after_retention_and_folders_removed(self):
        orig, web = self.clip()
        marker = self.confirm(days_ago=8)
        report = self.cleanup(keep_originals_days=7)
        self.assertFalse(orig.exists())
        self.assertFalse(web.exists())
        self.assertFalse(marker.exists())
        self.assertFalse((self.root / "take1").exists())
        self.assertEqual(report.bytes_freed, 2 * len(VALID_MP4))

    def test_zero_days_deletes_immediately(self):
        orig, web = self.clip()
        self.confirm(days_ago=0)
        self.cleanup(keep_originals_days=0)
        self.assertFalse(orig.exists())
        self.assertFalse(web.exists())

    def test_negative_days_keeps_originals_forever(self):
        orig, web = self.clip()
        self.confirm(days_ago=1000)
        self.cleanup(keep_originals_days=-1)
        self.assertTrue(orig.exists())
        self.assertFalse(web.exists())

    def test_only_confirmed_clip_of_a_take_is_deleted(self):
        a_orig, a_web = self.clip(stem="GX010001")
        b_orig, b_web = self.clip(stem="GX010002")
        self.confirm(stem="GX010001")
        self.cleanup(keep_originals_days=0)
        self.assertFalse(a_orig.exists())
        self.assertTrue(b_orig.exists())
        self.assertTrue(b_web.exists())

    def test_busy_clip_is_skipped(self):
        orig, web = self.clip()
        self.confirm(days_ago=30)
        report = self.cleanup(keep_originals_days=0, is_busy=lambda t, c, s: t == "take1")
        self.assertTrue(orig.exists())
        self.assertTrue(web.exists())
        self.assertGreaterEqual(report.skipped_busy, 1)

    def test_dry_run_deletes_nothing_but_reports(self):
        orig, web = self.clip()
        marker = self.confirm(days_ago=30)
        report = self.cleanup(dry_run=True, keep_originals_days=7)
        self.assertTrue(orig.exists() and web.exists() and marker.exists())
        self.assertEqual(set(report.deleted), {orig, web})
        self.assertTrue(report.dry_run)
        self.assertIn("DRY RUN", report.summary())

    def test_dry_run_setting_is_respected(self):
        orig, _ = self.clip()
        self.confirm(days_ago=30)
        retention.run_cleanup(self.root, StorageSettings(cleanup_dry_run=True, keep_originals_days=0), now=NOW)
        self.assertTrue(orig.exists())

    def test_only_takes_limits_scope(self):
        o1, _ = self.clip(take="take1")
        o2, _ = self.clip(take="take2")
        self.confirm(take="take1")
        self.confirm(take="take2")
        self.cleanup(keep_originals_days=0, only_takes={"take2"})
        self.assertTrue(o1.exists())
        self.assertFalse(o2.exists())


class BrokenAndLeftoverFiles(RetentionTestCase):
    def test_zero_byte_file_is_deleted(self):
        (orig,) = self.clip(web=False, data=b"")
        self.cleanup()
        self.assertFalse(orig.exists())

    def test_old_truncated_clip_is_quarantined_not_deleted(self):
        (orig,) = self.clip(web=False, data=TRUNCATED_MP4, age_days=1)
        report = self.cleanup()
        self.assertFalse(orig.exists())
        moved = self.root / retention.FAILED_DIRNAME / "take1" / "CAM1" / orig.name
        self.assertTrue(moved.exists())
        self.assertEqual(len(report.quarantined), 1)
        self.assertIn("truncated", report.quarantined[0][1])

    def test_fresh_unproxied_clip_is_not_checked_yet(self):
        (orig,) = self.clip(web=False, data=TRUNCATED_MP4, age_days=0)
        self.cleanup()
        self.assertTrue(orig.exists())

    def test_stale_part_file_deleted_fresh_one_kept(self):
        d = self.root / "take1" / "CAM1"
        d.mkdir(parents=True)
        stale, fresh, tmp = d / "GX010001.MP4.part", d / "GX010002.MP4.part", d / "GX010003_web.tmp.mp4"
        for p in (stale, fresh, tmp):
            p.write_bytes(b"x" * 10)
        old = NOW - 2 * 3600
        os.utime(stale, (old, old))
        os.utime(tmp, (old, old))
        self.cleanup()
        self.assertFalse(stale.exists())
        self.assertFalse(tmp.exists())
        self.assertTrue(fresh.exists())

    def test_stale_part_file_of_busy_download_kept(self):
        d = self.root / "take1" / "CAM1"
        d.mkdir(parents=True)
        part = d / "GX010001.MP4.part"
        part.write_bytes(b"x")
        old = NOW - 2 * 3600
        os.utime(part, (old, old))
        self.cleanup(is_busy=lambda t, c, s: (t, c, s) == ("take1", "CAM1", "GX010001"))
        self.assertTrue(part.exists())

    def test_failed_folder_is_emptied_after_keep_failed_days(self):
        f = self.root / retention.FAILED_DIRNAME / "take1" / "CAM1"
        f.mkdir(parents=True)
        old, new = f / "GX1.MP4", f / "GX2.MP4"
        old.write_bytes(b"x")
        new.write_bytes(b"x")
        t = NOW - 8 * DAY
        os.utime(old, (t, t))
        self.cleanup(keep_failed_days=7)
        self.assertFalse(old.exists())
        self.assertTrue(new.exists())


class MarkUploaded(RetentionTestCase):
    def test_marks_existing_clip_and_reports_missing(self):
        self.clip()
        res = retention.mark_uploaded(self.root, "take1", [("CAM1", "GX010001.MP4"), ("CAM1", "GX999999.MP4")])
        self.assertEqual([c["filename"] for c in res["marked"]], ["GX010001.MP4"])
        self.assertEqual([c["filename"] for c in res["missing"]], ["GX999999.MP4"])
        self.assertTrue((self.root / "take1" / "CAM1" / "GX010001.uploaded").exists())

    def test_accepts_web_name_and_camera_path(self):
        self.clip()
        for name in ("GX010001_web.mp4", "100GOPRO/GX010001.MP4"):
            res = retention.mark_uploaded(self.root, "take1", [("CAM1", name)])
            self.assertEqual(len(res["marked"]), 1, name)

    def test_rejects_path_traversal(self):
        self.clip()
        for take, cam, fn in (("..", "CAM1", "GX010001.MP4"), ("take1", "../take1", "GX010001.MP4"),
                              ("_failed", "CAM1", "GX010001.MP4"), ("take1", "CAM1", "../../x.MP4")):
            res = retention.mark_uploaded(self.root, take, [(cam, fn)])
            self.assertEqual(res["marked"], [], (take, cam, fn))

    def test_cli_mark_take_dry_run(self):
        self.clip(stem="GX010001")
        self.clip(stem="GX010002", cam="CAM2")
        self.assertEqual(len(retention.mark_take_uploaded(self.root, "take1", dry_run=True)), 2)
        self.assertFalse(list(self.root.rglob("*.uploaded")))
        self.assertEqual(len(retention.mark_take_uploaded(self.root, "take1")), 2)
        self.assertEqual(len(list(self.root.rglob("*.uploaded"))), 2)


Usage = namedtuple("Usage", "total used free")


class DiskStatus(unittest.TestCase):
    def check(self, free_gb):
        with mock.patch("retention.shutil.disk_usage", return_value=Usage(250 * GB, 0, int(free_gb * GB))):
            return retention.disk_status(Path("."), StorageSettings(min_free_gb=10, warn_free_gb=20))

    def test_levels(self):
        self.assertEqual(self.check(5)["level"], "critical")
        self.assertEqual(self.check(15)["level"], "warning")
        self.assertEqual(self.check(50)["level"], "ok")

    def test_messages(self):
        self.assertIn("Not enough disk space", retention.disk_message(self.check(0)))
        self.assertIn("running low", retention.disk_message(self.check(15)))


class Settings(unittest.TestCase):
    def test_defaults(self):
        s = load_settings(config_file=Path("does-not-exist.json"), environ={})
        self.assertEqual((s.keep_originals_days, s.min_free_gb, s.warn_free_gb), (7, 10, 20))
        self.assertFalse(s.cleanup_dry_run)

    def test_json_then_env_override(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = Path(d) / "c.json"
            cfg.write_text(json.dumps({"keep_originals_days": 3, "min_free_gb": 15, "warn_free_gb": 30}))
            s = load_settings(cfg, {"GOPRO_AGENT_KEEP_ORIGINALS_DAYS": "0", "GOPRO_AGENT_CLEANUP_DRY_RUN": "1"})
        self.assertEqual(s.keep_originals_days, 0)
        self.assertEqual(s.min_free_gb, 15)
        self.assertTrue(s.cleanup_dry_run)

    def test_invalid_value_keeps_default_and_warn_never_below_min(self):
        s = load_settings(Path("nope.json"), {"GOPRO_AGENT_MIN_FREE_GB": "lots", "GOPRO_AGENT_WARN_FREE_GB": "5"})
        self.assertEqual(s.min_free_gb, 10)
        self.assertEqual(s.warn_free_gb, 10)


if __name__ == "__main__":
    unittest.main()
