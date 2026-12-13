"""Disk-space protection and retention for ~/.signlanguage-agent/recordings.

Layout handled here:
  recordings/<take-id>/<camera-serial>/GX010001.MP4            GoPro original
  recordings/<take-id>/<camera-serial>/GX010001_web.mp4        browser-playable copy (uploaded next to the original)
  recordings/<take-id>/<camera-serial>/GX010001_lrv.mp4        small quick-look copy for the review screen
  recordings/<take-id>/<camera-serial>/GX010001.uploaded       upload-confirmation marker
  recordings/<take-id>/<camera-serial>/GX010001.MP4.part       download in progress
  recordings/_failed/<take-id>/<camera-serial>/...             broken/truncated clips

A clip gets its ".uploaded" marker in one of two ways: the agent's own
uploader (uploader.py) writes it once the backend has verified the original's
checksum, or -- for uploads done by the web app itself -- the web app calls
POST /takes/<takeId>/uploaded (see agent_server.py). Cleanup rules:

  * A clip WITHOUT a marker is never deleted (the only exceptions: 0-byte
    files and stale ".part"/".tmp" leftovers, which hold no usable video).
  * With a marker: the _web and _lrv copies are deleted right away (the
    backend has what it needs); the original after keep_originals_days.
  * Clips that are still downloading/converting (is_busy) are skipped.
  * Unplayable clips are moved to recordings/_failed and deleted after
    keep_failed_days.

Command line (run with the agent's Python):
  python retention.py --dry-run                 show what cleanup would delete
  python retention.py                           run cleanup now
  python retention.py --status                  folder size + free disk space
  python retention.py --mark-uploaded TAKE_ID [TAKE_ID ...] [--dry-run]
      mark EVERY clip currently in those takes as uploaded (for sessions you
      have checked on the backend yourself, e.g. the pre-fix backlog)
"""

from __future__ import annotations

import argparse
import logging
import os
import re
import shutil
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable

from agent_settings import DATA_DIR, StorageSettings, load_settings
from media_validation import check_mp4_structure

logger = logging.getLogger("gopro-agent.retention")

RECORDINGS_DIR = DATA_DIR / "recordings"
FAILED_DIRNAME = "_failed"
MARKER_SUFFIX = ".uploaded"
WEB_SUFFIX = "_web.mp4"
# Quick-look copy shown in the review screen: the camera's own low-resolution
# file, or a fast low-quality conversion when the camera has none.
LRV_SUFFIX = "_lrv.mp4"
DERIVED_SUFFIXES = (WEB_SUFFIX, LRV_SUFFIX)
PARTIAL_SUFFIXES = (".part", "_web.tmp.mp4", "_lrv.tmp.mp4")
# Leftover partial files younger than this may still be in use.
STALE_PARTIAL_AGE_S = 3600
# An original without a web copy is only checked for truncation once it is
# this old, so a clip that has just been downloaded isn't raced.
UNPROXIED_CHECK_MIN_AGE_S = 600

DAY_S = 86400

# take ids and camera serials come from the browser -- only allow plain names.
_SAFE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.\-]{0,127}$")

IsBusy = Callable[[str, str, str], bool]  # (take_id, camera_id, clip_stem) -> bool


def safe_name(value: str) -> bool:
    return bool(value) and bool(_SAFE_NAME.match(value)) and ".." not in value


def clip_stem(filename: str) -> str:
    """"100GOPRO/GX010001.MP4" / "GX010001_web.mp4" / "GX010001_lrv.mp4" -> "GX010001"."""
    stem = Path(filename.replace("\\", "/")).stem
    return stem[:-4] if stem.endswith(("_web", "_lrv")) else stem


def is_derived(p: Path) -> bool:
    """A copy the agent made from a clip (never the only copy of anything)."""
    return p.name.lower().endswith(DERIVED_SUFFIXES)


def is_original(p: Path) -> bool:
    return p.suffix.lower() == ".mp4" and not is_derived(p) and not _is_partial(p)


def _is_partial(p: Path) -> bool:
    return any(p.name.lower().endswith(s) for s in PARTIAL_SUFFIXES)


def _partial_stem(name: str) -> str:
    """"GX010001.MP4.part" / "GX010001_web.tmp.mp4" -> "GX010001"."""
    lower = name.lower()
    if lower.endswith(("_web.tmp.mp4", "_lrv.tmp.mp4")):
        return name[: -len("_web.tmp.mp4")]
    if lower.endswith(".part"):
        return clip_stem(name[: -len(".part")])
    return clip_stem(name)


def _now() -> float:
    return time.time()


# ------------------------------------------------------------ disk status


def disk_status(path: Path, settings: StorageSettings) -> dict:
    """Free space on the volume holding `path`, with a level:
    "ok", "warning" (below warn_free_gb) or "critical" (below min_free_gb)."""
    probe = path
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    usage = shutil.disk_usage(probe)
    if usage.free < settings.min_free_bytes:
        level = "critical"
    elif usage.free < settings.warn_free_bytes:
        level = "warning"
    else:
        level = "ok"
    return {
        "freeBytes": usage.free,
        "totalBytes": usage.total,
        "freeGB": round(usage.free / 1024 ** 3, 1),
        "level": level,
        "minFreeGB": settings.min_free_gb,
        "warnFreeGB": settings.warn_free_gb,
    }


def disk_message(status: dict) -> str:
    if status["level"] == "critical":
        return (
            f"Not enough disk space to record: only {status['freeGB']} GB free "
            f"(minimum {status['minFreeGB']:g} GB). Free up space on the agent computer -- "
            f"uploaded recordings are removed automatically; un-uploaded ones are kept "
            f"in the recordings folder."
        )
    if status["level"] == "warning":
        return (
            f"Disk space is running low: {status['freeGB']} GB free. Recording will be "
            f"refused below {status['minFreeGB']:g} GB."
        )
    return f"{status['freeGB']} GB free"


def folder_size(path: Path) -> int:
    total = 0
    for root, _dirs, files in os.walk(path):
        for name in files:
            try:
                total += os.lstat(os.path.join(root, name)).st_size
            except OSError:
                pass
    return total


# ------------------------------------------------------- upload markers


def write_marker(cam_dir: Path, stem: str, when: datetime | None = None) -> Path:
    marker = cam_dir / f"{stem}{MARKER_SUFFIX}"
    when = when or datetime.now(timezone.utc)
    marker.write_text(when.isoformat(), encoding="utf-8")
    return marker


def read_marker_time(marker: Path) -> float:
    try:
        return datetime.fromisoformat(marker.read_text(encoding="utf-8").strip()).timestamp()
    except (OSError, ValueError):
        return marker.stat().st_mtime


def _clip_files(cam_dir: Path, stem: str) -> list[Path]:
    """Original + web copy for one clip (matching is case-insensitive on the extension)."""
    out = []
    for p in cam_dir.iterdir():
        if p.is_file() and p.suffix.lower() == ".mp4" and not _is_partial(p) and clip_stem(p.name) == stem:
            out.append(p)
    return out


def mark_uploaded(recordings_dir: Path, take_id: str, clips: list[tuple[str, str]]) -> dict:
    """Records that the backend accepted these clips. `clips` is
    [(camera_id, filename)], filename as the agent reported it ("GX010001.MP4")
    or the web copy's name. Returns {"marked": [...], "missing": [...], "invalid": [...]}."""
    result: dict[str, list] = {"marked": [], "missing": [], "invalid": []}
    if not safe_name(take_id) or take_id == FAILED_DIRNAME:
        result["invalid"] = [{"cameraId": c, "filename": f} for c, f in clips]
        return result
    for camera_id, filename in clips:
        stem = clip_stem(filename or "")
        entry = {"cameraId": camera_id, "filename": filename}
        if not safe_name(camera_id) or not safe_name(stem):
            result["invalid"].append(entry)
            continue
        cam_dir = recordings_dir / take_id / camera_id
        if not cam_dir.is_dir() or not _clip_files(cam_dir, stem):
            result["missing"].append(entry)
            continue
        write_marker(cam_dir, stem)
        logger.info("Upload confirmed: %s/%s/%s", take_id, camera_id, stem)
        result["marked"].append(entry)
    return result


def mark_take_uploaded(recordings_dir: Path, take_id: str, dry_run: bool = False) -> list[Path]:
    """CLI helper: marks every clip currently in a take as uploaded."""
    take_dir = recordings_dir / take_id
    if not safe_name(take_id) or not take_dir.is_dir():
        raise ValueError(f"No such take folder: {take_dir}")
    marked = []
    for cam_dir in sorted(p for p in take_dir.iterdir() if p.is_dir()):
        stems = {clip_stem(p.name) for p in cam_dir.iterdir() if p.is_file() and p.suffix.lower() == ".mp4"
                 and not _is_partial(p)}
        for stem in sorted(stems):
            marker = cam_dir / f"{stem}{MARKER_SUFFIX}"
            if marker.exists():
                continue
            if not dry_run:
                write_marker(cam_dir, stem)
            marked.append(marker)
    return marked


# ------------------------------------------------------------- cleanup


@dataclass
class CleanupReport:
    dry_run: bool = False
    deleted: list[Path] = field(default_factory=list)
    quarantined: list[tuple[Path, str]] = field(default_factory=list)
    skipped_busy: int = 0
    kept_unconfirmed: int = 0
    bytes_freed: int = 0
    errors: list[str] = field(default_factory=list)

    def summary(self) -> str:
        prefix = "[DRY RUN] would free" if self.dry_run else "freed"
        return (
            f"{prefix} {self.bytes_freed / 1024 ** 3:.2f} GB: {len(self.deleted)} file(s) deleted, "
            f"{len(self.quarantined)} broken clip(s) moved to {FAILED_DIRNAME}, "
            f"{self.kept_unconfirmed} un-uploaded clip(s) kept, {self.skipped_busy} busy clip(s) skipped"
            + (f", {len(self.errors)} error(s)" if self.errors else "")
        )


class _Cleaner:
    def __init__(self, recordings_dir: Path, settings: StorageSettings, now: float,
                 is_busy: IsBusy | None, dry_run: bool, only_takes: set[str] | None = None) -> None:
        self.root = recordings_dir
        self.only_takes = only_takes
        self.settings = settings
        self.now = now
        self.is_busy = is_busy or (lambda *_: False)
        self.report = CleanupReport(dry_run=dry_run)

    @property
    def dry(self) -> bool:
        return self.report.dry_run

    def _tag(self) -> str:
        return "[DRY RUN] would delete" if self.dry else "Deleting"

    def delete(self, p: Path, why: str) -> None:
        try:
            size = p.stat().st_size
        except OSError:
            return
        logger.info("Cleanup: %s %s (%s, %.1f MB)", self._tag(), p, why, size / 1024 ** 2)
        if not self.dry:
            try:
                p.unlink()
            except OSError as exc:
                # e.g. Windows: the file is open in a browser stream. Retried next run.
                self.report.errors.append(f"{p}: {exc}")
                logger.warning("Cleanup: could not delete %s: %s", p, exc)
                return
        self.report.deleted.append(p)
        self.report.bytes_freed += size

    def quarantine(self, p: Path, take_id: str, cam_id: str, reason: str) -> None:
        dest = self.root / FAILED_DIRNAME / take_id / cam_id / p.name
        logger.warning("Cleanup: %s broken clip %s -> %s (%s)",
                       "[DRY RUN] would move" if self.dry else "Moving", p, dest, reason)
        if not self.dry:
            try:
                quarantine_file(p, dest)
            except OSError as exc:
                self.report.errors.append(f"{p}: {exc}")
                logger.warning("Cleanup: could not move %s: %s", p, exc)
                return
        self.report.quarantined.append((p, reason))

    def rmdir_if_empty(self, d: Path) -> None:
        if self.dry:
            return
        try:
            d.rmdir()  # only succeeds when empty
            logger.info("Cleanup: removed empty folder %s", d)
        except OSError:
            pass

    # -- per camera folder
    def clean_cam_dir(self, take_id: str, cam_dir: Path) -> None:
        cam_id = cam_dir.name
        files = [p for p in cam_dir.iterdir() if p.is_file()]
        markers = {clip_stem(p.name[: -len(MARKER_SUFFIX)]): p for p in files if p.name.endswith(MARKER_SUFFIX)}
        handled: set[str] = set()

        for stem, marker in markers.items():
            handled.add(stem)
            if self.is_busy(take_id, cam_id, stem):
                self.report.skipped_busy += 1
                continue
            uploaded_at = read_marker_time(marker)
            clip = _clip_files(cam_dir, stem)
            for p in clip:
                if is_derived(p):
                    self.delete(p, "uploaded; local copy no longer needed")
            originals = [p for p in clip if is_original(p)]
            keep_days = self.settings.keep_originals_days
            if keep_days < 0:
                continue  # originals kept forever by configuration
            age_days = (self.now - uploaded_at) / DAY_S
            if keep_days == 0 or age_days >= keep_days:
                for p in originals:
                    self.delete(p, f"original, uploaded {age_days:.1f} day(s) ago, keep_originals_days={keep_days:g}")
                if not self.dry and not any(p.exists() for p in clip):
                    marker.unlink(missing_ok=True)

        for p in files:
            name = p.name
            if name.endswith(MARKER_SUFFIX):
                continue
            stem = _partial_stem(name) if _is_partial(p) else clip_stem(name)
            if _is_partial(p):
                if self.now - _mtime(p) >= STALE_PARTIAL_AGE_S and not self.is_busy(take_id, cam_id, stem):
                    self.delete(p, "leftover from an interrupted download/conversion")
                continue
            if p.suffix.lower() != ".mp4" or stem in handled:
                continue
            if self.is_busy(take_id, cam_id, stem):
                self.report.skipped_busy += 1
                continue
            if not p.exists():
                continue
            if p.stat().st_size == 0:
                self.delete(p, "empty (0 bytes) -- recording was interrupted")
                continue
            if is_original(p) and not (cam_dir / f"{stem}{WEB_SUFFIX}").exists() \
                    and self.now - _mtime(p) >= UNPROXIED_CHECK_MIN_AGE_S:
                check = check_mp4_structure(p)
                if not check.ok:
                    self.quarantine(p, take_id, cam_id, check.reason)
                    continue
            self.report.kept_unconfirmed += 1 if is_original(p) else 0

        self.rmdir_if_empty(cam_dir)

    def clean_failed(self) -> None:
        failed_root = self.root / FAILED_DIRNAME
        if not failed_root.is_dir():
            return
        keep = self.settings.keep_failed_days
        for root, dirs, files in os.walk(failed_root, topdown=False):
            for name in files:
                p = Path(root) / name
                if keep >= 0 and (self.now - _mtime(p)) / DAY_S >= keep:
                    self.delete(p, f"broken clip older than keep_failed_days={keep:g}")
            if Path(root) != failed_root:
                self.rmdir_if_empty(Path(root))

    def run(self) -> CleanupReport:
        if not self.root.is_dir():
            return self.report
        for take_dir in sorted(self.root.iterdir()):
            if not take_dir.is_dir() or take_dir.name == FAILED_DIRNAME:
                continue
            if self.only_takes is not None and take_dir.name not in self.only_takes:
                continue
            for cam_dir in sorted(p for p in take_dir.iterdir() if p.is_dir()):
                try:
                    self.clean_cam_dir(take_dir.name, cam_dir)
                except OSError as exc:
                    self.report.errors.append(f"{cam_dir}: {exc}")
                    logger.warning("Cleanup: error in %s: %s", cam_dir, exc)
            self.rmdir_if_empty(take_dir)
        if self.only_takes is None:
            self.clean_failed()
        return self.report


def _mtime(p: Path) -> float:
    try:
        return p.stat().st_mtime
    except OSError:
        return 0.0


def quarantine_file(src: Path, dest: Path) -> Path:
    """Moves a broken clip into recordings/_failed/... and stamps it with the
    move time, so keep_failed_days counts from when it was found broken."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        dest = dest.with_name(f"{dest.stem}.{int(time.time())}{dest.suffix}")
    shutil.move(str(src), str(dest))
    os.utime(dest, None)
    return dest


def run_cleanup(
    recordings_dir: Path,
    settings: StorageSettings,
    *,
    now: float | None = None,
    is_busy: IsBusy | None = None,
    dry_run: bool | None = None,
    only_takes: set[str] | None = None,
) -> CleanupReport:
    """Applies the retention rules. `only_takes` limits the run to those take
    folders (used right after an upload is confirmed)."""
    dry = settings.cleanup_dry_run if dry_run is None else dry_run
    now = _now() if now is None else now
    report = _Cleaner(recordings_dir, settings, now, is_busy, dry, only_takes).run()
    scope = f"take(s) {', '.join(sorted(only_takes))}" if only_takes is not None else str(recordings_dir)
    logger.info("Cleanup of %s finished: %s", scope, report.summary())
    return report


# ----------------------------------------------------------------- CLI


def main(argv: Iterable[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="GoPro agent recordings cleanup")
    parser.add_argument("--dry-run", action="store_true", help="only print what would be deleted")
    parser.add_argument("--recordings-dir", type=Path, default=RECORDINGS_DIR)
    parser.add_argument("--status", action="store_true", help="show folder size and free disk space")
    parser.add_argument("--mark-uploaded", nargs="+", metavar="TAKE_ID",
                        help="mark every clip in these takes as uploaded (check the backend first!)")
    args = parser.parse_args(list(argv) if argv is not None else None)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    settings = load_settings()

    if args.status:
        st = disk_status(args.recordings_dir, settings)
        size = folder_size(args.recordings_dir) if args.recordings_dir.is_dir() else 0
        print(f"Recordings folder: {args.recordings_dir} ({size / 1024 ** 3:.1f} GB)")
        print(f"Free disk space:   {st['freeGB']} GB of {st['totalBytes'] / 1024 ** 3:.0f} GB [{st['level']}]")
        return 0

    if args.mark_uploaded:
        for take_id in args.mark_uploaded:
            try:
                marked = mark_take_uploaded(args.recordings_dir, take_id, dry_run=args.dry_run)
            except ValueError as exc:
                print(exc, file=sys.stderr)
                return 1
            verb = "would mark" if args.dry_run else "marked"
            print(f"{take_id}: {verb} {len(marked)} clip(s) as uploaded")
        return 0

    report = run_cleanup(args.recordings_dir, settings, dry_run=args.dry_run or None)
    print(report.summary())
    return 1 if report.errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
