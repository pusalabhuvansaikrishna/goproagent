"""Checks that a downloaded clip is a complete, playable MP4.

Two layers:
  1. check_mp4_structure(): pure Python, always available. Walks the top-level
     MP4 boxes. A clip whose transfer was cut off is either 0 bytes, has a box
     running past the end of the file, or has no "moov" box (the index GoPro
     writes at the END of the file) -- ffprobe reports that as
     "moov atom not found".
  2. ffprobe (if installed, next to ffmpeg or on PATH): confirms the file
     actually opens and has a duration.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import struct
from dataclasses import dataclass
from pathlib import Path

# Box types allowed at the top level of an MP4/MOV. Anything else at the start
# of a box header means we are reading garbage, i.e. the file is corrupt.
_KNOWN_TOP_LEVEL = {
    b"ftyp", b"mdat", b"moov", b"free", b"skip", b"wide", b"udta", b"uuid",
    b"meta", b"pnot", b"PICT", b"pdin", b"moof", b"mfra", b"styp", b"sidx",
    b"prfl", b"junk",
}


@dataclass
class ValidationResult:
    ok: bool
    reason: str = ""
    empty: bool = False  # 0-byte file -- nothing worth keeping


def check_mp4_structure(path: Path) -> ValidationResult:
    try:
        size = path.stat().st_size
    except OSError as exc:
        return ValidationResult(False, f"file missing or unreadable ({exc})")
    if size == 0:
        return ValidationResult(False, "file is empty (0 bytes)", empty=True)

    found_moov = False
    pos = 0
    try:
        with open(path, "rb") as f:
            while pos < size:
                f.seek(pos)
                header = f.read(8)
                if len(header) < 8:
                    return ValidationResult(False, f"truncated box header at byte {pos}")
                box_size, box_type = struct.unpack(">I4s", header)
                header_len = 8
                if box_size == 1:  # 64-bit size follows
                    ext = f.read(8)
                    if len(ext) < 8:
                        return ValidationResult(False, f"truncated box header at byte {pos}")
                    box_size = struct.unpack(">Q", ext)[0]
                    header_len = 16
                elif box_size == 0:  # box runs to end of file
                    box_size = size - pos
                if box_type not in _KNOWN_TOP_LEVEL:
                    return ValidationResult(False, f"unexpected data {box_type!r} at byte {pos}")
                if box_size < header_len:
                    return ValidationResult(False, f"invalid box size at byte {pos}")
                if pos + box_size > size:
                    return ValidationResult(
                        False,
                        f"truncated: '{box_type.decode(errors='replace')}' box needs "
                        f"{pos + box_size} bytes but file has {size}",
                    )
                if box_type == b"moov":
                    found_moov = True
                pos += box_size
    except OSError as exc:
        return ValidationResult(False, f"could not read file ({exc})")

    if not found_moov:
        return ValidationResult(False, "moov atom not found (recording/transfer was cut off)")
    return ValidationResult(True)


def find_ffprobe(ffmpeg_path: str | None) -> str | None:
    if os.environ.get("FFPROBE_PATH"):
        return os.environ["FFPROBE_PATH"]
    if ffmpeg_path:
        ffmpeg = Path(ffmpeg_path)
        for name in ("ffprobe.exe", "ffprobe"):
            candidate = ffmpeg.with_name(name)
            if candidate.is_file():
                return str(candidate)
    return shutil.which("ffprobe")


async def ffprobe_check(path: Path, ffprobe_path: str, timeout_s: float = 60.0) -> ValidationResult:
    proc = await asyncio.create_subprocess_exec(
        ffprobe_path, "-v", "error",
        "-show_entries", "format=duration", "-of", "default=noprint_wrappers=1:nokey=1",
        str(path),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout_s)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        # Don't condemn a clip just because the machine is slow.
        return ValidationResult(True, "ffprobe timed out (structure check passed)")
    if proc.returncode != 0:
        msg = err.decode(errors="replace").strip().splitlines()
        return ValidationResult(False, f"ffprobe: {msg[-1] if msg else f'exit {proc.returncode}'}")
    try:
        duration = float(out.decode().strip().splitlines()[0])
    except (ValueError, IndexError):
        return ValidationResult(False, "ffprobe could not read a duration")
    if duration <= 0:
        return ValidationResult(False, "clip has zero duration")
    return ValidationResult(True)


async def validate_clip(path: Path, ffprobe_path: str | None) -> ValidationResult:
    """Structure check first (cheap, catches truncation); ffprobe second."""
    result = await asyncio.to_thread(check_mp4_structure, path)
    if not result.ok or ffprobe_path is None:
        return result
    try:
        return await ffprobe_check(path, ffprobe_path)
    except OSError:
        return result  # ffprobe could not be started -- rely on the structure check
