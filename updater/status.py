"""The latest update status, shared with agent_server's /health so the web
app can tell the user that this agent is out of date (or must be updated).
Written by the update controller, read by the server, both in one process."""

from __future__ import annotations

import threading

_lock = threading.Lock()
_snapshot: dict | None = None


def update(result, kind: str | None) -> None:
    global _snapshot
    if result.status == "error" and _snapshot is not None:
        return  # keep the last good answer rather than forget it
    with _lock:
        _snapshot = {
            "latestVersion": result.latest,
            "updateAvailable": result.status == "update_available",
            "updateRequired": bool(result.mandatory),
            "canSelfUpdate": kind is not None,
            "checkedAt": int(result.checked_at),
        }


def snapshot() -> dict | None:
    with _lock:
        return dict(_snapshot) if _snapshot else None
