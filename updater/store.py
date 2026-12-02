"""Updater settings and state, kept in the agent's data folder.

    ~/.signlanguage-agent/updater.json        settings (changed from the window, never by hand)
    ~/.signlanguage-agent/updater-state.json  last check, and the update in progress
    ~/.signlanguage-agent/updates/            downloaded installers
    ~/.signlanguage-agent/update.log          everything the updater did

Environment overrides (for testing/IT): GOPRO_AGENT_UPDATE_URL,
GOPRO_AGENT_UPDATE_CHANNEL, GOPRO_AGENT_UPDATE_INTERVAL_HOURS.
"""

from __future__ import annotations

import contextlib
import json
import os
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

import agent_info

from .versioning import CHANNELS, STABLE

DATA_DIR = Path.home() / ".signlanguage-agent"
SETTINGS_FILE = "updater.json"
STATE_FILE = "updater-state.json"
DOWNLOADS_DIR = "updates"
LOG_FILE = "update.log"

MIN_INTERVAL_HOURS = 1.0


def _write_json(path: Path, data: dict) -> None:
    """Atomic write: never leaves a half-written file behind."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def _read_json(path: Path) -> dict:
    with contextlib.suppress(OSError, ValueError):
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
    return {}


@dataclass
class Settings:
    channel: str = STABLE
    auto_check: bool = True
    check_interval_hours: float = 6.0
    api_url: str = agent_info.UPDATE_API_URL

    @classmethod
    def load(cls, data_dir: Path = DATA_DIR) -> "Settings":
        raw = _read_json(data_dir / SETTINGS_FILE)
        s = cls()
        if raw.get("channel") in CHANNELS:
            s.channel = raw["channel"]
        if isinstance(raw.get("auto_check"), bool):
            s.auto_check = raw["auto_check"]
        with contextlib.suppress(TypeError, ValueError):
            s.check_interval_hours = max(MIN_INTERVAL_HOURS, float(raw.get("check_interval_hours", s.check_interval_hours)))
        saved_url = raw.get("api_url")
        if (isinstance(saved_url, str) and saved_url.startswith("https://")
                and saved_url.rstrip("/") not in agent_info.LEGACY_UPDATE_API_URLS):
            s.api_url = saved_url
        # Environment overrides win (IT deployments, testing).
        env = os.environ
        if env.get("GOPRO_AGENT_UPDATE_CHANNEL") in CHANNELS:
            s.channel = env["GOPRO_AGENT_UPDATE_CHANNEL"]
        if env.get("GOPRO_AGENT_UPDATE_URL", "").startswith(("https://", "http://127.0.0.1", "http://localhost")):
            s.api_url = env["GOPRO_AGENT_UPDATE_URL"]
        with contextlib.suppress(TypeError, ValueError):
            if env.get("GOPRO_AGENT_UPDATE_INTERVAL_HOURS"):
                s.check_interval_hours = max(MIN_INTERVAL_HOURS, float(env["GOPRO_AGENT_UPDATE_INTERVAL_HOURS"]))
        s.api_url = s.api_url.rstrip("/")
        return s

    def save(self, data_dir: Path = DATA_DIR) -> None:
        data = asdict(self)
        # Only persist a custom URL: storing the default would pin this
        # install to it and hide a future change of agent_info.UPDATE_API_URL.
        if data["api_url"] == agent_info.UPDATE_API_URL or data["api_url"] in agent_info.LEGACY_UPDATE_API_URLS:
            data.pop("api_url")
        _write_json(data_dir / SETTINGS_FILE, data)


@dataclass
class State:
    last_check: float | None = None           # unix time of the last completed check
    last_error: str | None = None             # why the last check failed, if it did
    latest_version: str | None = None         # latest version seen at the last check
    pending: dict | None = None               # update in progress: {expected, previous, started_at, method}
    last_result: dict = field(default_factory=dict)  # outcome of the last install: {version, ok, message, at}

    @classmethod
    def load(cls, data_dir: Path = DATA_DIR) -> "State":
        raw = _read_json(data_dir / STATE_FILE)
        known = {k: raw[k] for k in cls.__dataclass_fields__ if k in raw}
        try:
            return cls(**known)
        except TypeError:
            return cls()

    def save(self, data_dir: Path = DATA_DIR) -> None:
        _write_json(data_dir / STATE_FILE, asdict(self))


def resolve_pending(state: State, running_version: str, after_update: str | None = None,
                    failed_message: str | None = None, now: float | None = None) -> dict | None:
    """Decides how the last update went, ONLY from the version that is
    actually running now (never from the installer's say-so). Returns the
    outcome {version, ok, message, at}, or None if no update was in progress.
    Clears `pending` and stores the outcome in `last_result`."""
    expected = after_update or (state.pending or {}).get("expected")
    if expected is None and failed_message is None:
        return None
    now = time.time() if now is None else now
    previous = (state.pending or {}).get("previous")
    if failed_message:
        result = {"version": expected, "ok": False, "at": now,
                  "message": f"The update was not installed: {failed_message} You are still on {running_version}."}
    elif expected == running_version:
        result = {"version": expected, "ok": True, "at": now,
                  "message": f"Updated to {running_version}" + (f" (from {previous})." if previous else ".")}
    else:
        result = {"version": expected, "ok": False, "at": now,
                  "message": f"The update to {expected} did not complete. You are still on {running_version}."}
    state.pending = None
    state.last_result = result
    return result
