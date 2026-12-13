"""Storage / retention settings for the GoPro agent.

Every setting can be given in two places (the environment variable wins):

  1. An environment variable, e.g.  GOPRO_AGENT_KEEP_ORIGINALS_DAYS=3
  2. ~/.signlanguage-agent/agent-config.json, e.g.
        {"keep_originals_days": 3, "min_free_gb": 15}

  Setting (JSON key / env var)                          Default  Meaning
  keep_originals_days / GOPRO_AGENT_KEEP_ORIGINALS_DAYS  7       Days to keep a GoPro original after its
                                                                 upload was confirmed. 0 = delete right
                                                                 after confirmation. -1 = never delete
                                                                 originals (the _web copy is still removed).
  keep_failed_days / GOPRO_AGENT_KEEP_FAILED_DAYS        7       Days to keep broken/truncated clips in
                                                                 recordings/_failed. -1 = keep forever.
  min_free_gb / GOPRO_AGENT_MIN_FREE_GB                  10      Below this, new recordings are refused.
  warn_free_gb / GOPRO_AGENT_WARN_FREE_GB                20      Below this, the UI gets a low-disk warning.
  download_min_free_gb / GOPRO_AGENT_DOWNLOAD_MIN_FREE_GB 2      Below this, clips are NOT copied off the
                                                                 camera (they stay on its SD card).
  cleanup_interval_min / GOPRO_AGENT_CLEANUP_INTERVAL_MIN 60     How often cleanup + disk check run (also
                                                                 run once at startup).
  cleanup_dry_run / GOPRO_AGENT_CLEANUP_DRY_RUN          false   Only log what cleanup would delete.

Uploading original clips to the backend (uploader.py):

  upload_concurrent_videos / GOPRO_AGENT_UPLOAD_CONCURRENT_VIDEOS  1   Videos uploaded at the same time.
  upload_parallel_chunks / GOPRO_AGENT_UPLOAD_PARALLEL_CHUNKS      2   Chunks of one video sent at the same time.
                                                                 More is NOT faster on a slow link: it only
                                                                 splits the same bandwidth. Use 1 on a very
                                                                 slow or unstable connection.
  upload_chunk_mb / GOPRO_AGENT_UPLOAD_CHUNK_MB                    0   Chunk size in MB. 0 = use the backend's
                                                                 size (8 MB by default). Smaller chunks lose
                                                                 less when a connection drops.
  upload_chunk_timeout_s / GOPRO_AGENT_UPLOAD_CHUNK_TIMEOUT_S      900 Give up on one chunk after this long and
                                                                 send it again.
  upload_max_backoff_s / GOPRO_AGENT_UPLOAD_MAX_BACKOFF_S          60  Longest wait between retries while the
                                                                 connection is down (2s, 4s, 8s ... up to this).
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger("gopro-agent.settings")

DATA_DIR = Path.home() / ".signlanguage-agent"
CONFIG_FILE = DATA_DIR / "agent-config.json"

GB = 1024 ** 3


@dataclass(frozen=True)
class StorageSettings:
    keep_originals_days: float = 7
    keep_failed_days: float = 7
    min_free_gb: float = 10
    warn_free_gb: float = 20
    download_min_free_gb: float = 2
    cleanup_interval_min: float = 60
    cleanup_dry_run: bool = False
    upload_concurrent_videos: float = 1
    upload_parallel_chunks: float = 2
    upload_chunk_mb: float = 0
    upload_chunk_timeout_s: float = 900
    upload_max_backoff_s: float = 60

    @property
    def min_free_bytes(self) -> int:
        return int(self.min_free_gb * GB)

    @property
    def warn_free_bytes(self) -> int:
        return int(self.warn_free_gb * GB)

    @property
    def download_min_free_bytes(self) -> int:
        return int(self.download_min_free_gb * GB)


_FIELDS = {
    "keep_originals_days": float,
    "keep_failed_days": float,
    "min_free_gb": float,
    "warn_free_gb": float,
    "download_min_free_gb": float,
    "cleanup_interval_min": float,
    "cleanup_dry_run": bool,
    "upload_concurrent_videos": float,
    "upload_parallel_chunks": float,
    "upload_chunk_mb": float,
    "upload_chunk_timeout_s": float,
    "upload_max_backoff_s": float,
}


def _parse_bool(value) -> bool:
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("1", "true", "yes", "on")


def load_settings(config_file: Path | None = None, environ: dict | None = None) -> StorageSettings:
    """Reads the JSON file (if any), then applies env var overrides.
    An unreadable or invalid value is logged and its default kept."""
    config_file = CONFIG_FILE if config_file is None else config_file
    environ = os.environ if environ is None else environ

    raw: dict = {}
    if config_file.is_file():
        try:
            data = json.loads(config_file.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                raw.update(data)
            else:
                logger.warning("%s does not contain a JSON object -- ignoring it", config_file)
        except (OSError, ValueError) as exc:
            logger.warning("Could not read %s (%s) -- using defaults", config_file, exc)

    for key in _FIELDS:
        env_value = environ.get(f"GOPRO_AGENT_{key.upper()}")
        if env_value not in (None, ""):
            raw[key] = env_value

    values = {}
    for key, kind in _FIELDS.items():
        if key not in raw:
            continue
        try:
            values[key] = _parse_bool(raw[key]) if kind is bool else float(raw[key])
        except (TypeError, ValueError):
            logger.warning("Invalid value for %s: %r -- using the default", key, raw[key])

    settings = StorageSettings(**values)
    if settings.warn_free_gb < settings.min_free_gb:
        logger.warning(
            "warn_free_gb (%s) is below min_free_gb (%s) -- raising it to match",
            settings.warn_free_gb, settings.min_free_gb,
        )
        settings = StorageSettings(**{**values, "warn_free_gb": settings.min_free_gb})
    return settings
