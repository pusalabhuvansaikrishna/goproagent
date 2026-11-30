"""Coordinates update checks, downloads and installs for the app.

UI-agnostic: the launcher window and headless mode both use it. Everything
slow runs on background threads, and results are reported through the
`notify(event, payload)` callback (the window forwards them to the Tk thread).

Events:
    "checking"     None
    "checked"      CheckResult
    "progress"     (done_bytes, total_bytes)
    "downloaded"   Path of the verified installer
    "error"        message (str)
"""

from __future__ import annotations

import logging
import logging.handlers
import threading
import time
from pathlib import Path
from typing import Callable

import agent_info

from . import apply, checker, net, status
from .store import DATA_DIR, DOWNLOADS_DIR, LOG_FILE, Settings, State, resolve_pending

logger = logging.getLogger("gopro-agent.updater")

FIRST_CHECK_DELAY = 15.0   # seconds after start, so startup isn't slowed down
RETRY_AFTER_ERROR = 1800.0  # 30 min, when a check failed (offline, server down)


def _attach_update_log(data_dir: Path) -> None:
    if any(getattr(h, "_updater_log", False) for h in logger.handlers):
        return
    try:
        data_dir.mkdir(parents=True, exist_ok=True)
        fh = logging.handlers.RotatingFileHandler(data_dir / LOG_FILE, maxBytes=500_000, backupCount=2, encoding="utf-8")
    except OSError:
        return
    fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    fh._updater_log = True  # type: ignore[attr-defined]
    logger.addHandler(fh)


def detach_update_log() -> None:
    """Closes update.log (tests; the app keeps it open while running)."""
    for h in list(logger.handlers):
        if getattr(h, "_updater_log", False):
            logger.removeHandler(h)
            h.close()


class UpdateController:
    def __init__(self, notify: Callable[[str, object], None], data_dir: Path = DATA_DIR,
                 check_fn=checker.check, installed: str | None = None) -> None:
        self.notify = notify
        self.data_dir = data_dir
        self.settings = Settings.load(data_dir)
        self.state = State.load(data_dir)
        self.installed = installed or agent_info.VERSION
        self.kind = apply.install_kind()
        self.result: checker.CheckResult | None = None
        self.downloaded: Path | None = None
        self._check_fn = check_fn
        self._lock = threading.Lock()
        self._busy = False                 # a check or download is running
        self._cancel = threading.Event()
        self._wake = threading.Event()
        self._stopped = threading.Event()
        _attach_update_log(data_dir)

    # ------------------------------------------------------------ startup

    def resolve_previous_update(self, after_update: str | None, failed_message: str | None) -> dict | None:
        """Call once at startup. Verifies an update that was in progress
        against the version actually running now."""
        outcome = resolve_pending(self.state, self.installed, after_update, failed_message)
        if outcome is not None:
            self.state.save(self.data_dir)
            (logger.info if outcome["ok"] else logger.error)("%s", outcome["message"])
            self._cleanup_downloads(keep=None)
        return outcome

    # ------------------------------------------------------------- checks

    def start_periodic(self) -> None:
        threading.Thread(target=self._periodic, name="update-checker", daemon=True).start()

    def stop(self) -> None:
        self._stopped.set()
        self._cancel.set()
        self._wake.set()

    def _periodic(self) -> None:
        delay = FIRST_CHECK_DELAY
        while not self._stopped.is_set():
            self._wake.wait(delay)
            self._wake.clear()
            if self._stopped.is_set():
                return
            if self.settings.auto_check:
                self._run_check()
            ok = self.result is not None and self.result.status != checker.ERROR
            delay = self.settings.check_interval_hours * 3600 if ok else RETRY_AFTER_ERROR

    def check_now(self) -> bool:
        """Starts a check in the background. False if one is already running."""
        with self._lock:
            if self._busy:
                return False
            self._busy = True
        threading.Thread(target=self._run_check, kwargs={"locked": True}, name="update-check", daemon=True).start()
        return True

    def _run_check(self, locked: bool = False) -> None:
        if not locked:
            with self._lock:
                if self._busy:
                    return
                self._busy = True
        try:
            self.notify("checking", None)
            try:
                result = self._check_fn(self.settings.api_url, self.settings.channel, self.installed)
            except Exception as exc:  # noqa: BLE001 - never let a check crash the app
                logger.exception("Update check failed")
                result = checker.CheckResult(checker.ERROR, self.installed, error=f"Update check failed: {exc}")
            self.result = result
            self.state.last_check = result.checked_at
            self.state.last_error = result.error if result.status == checker.ERROR else None
            if result.latest:
                self.state.latest_version = result.latest
            self.state.save(self.data_dir)
            if result.status == checker.AVAILABLE:
                logger.info("Update available: %s -> %s%s", self.installed, result.latest,
                            " (REQUIRED)" if result.mandatory else "")
            elif result.status == checker.ERROR:
                logger.warning("%s", result.error)
            status.update(result, self.kind)
            self.notify("checked", result)
        finally:
            with self._lock:
                self._busy = False

    def set_channel(self, channel: str) -> None:
        if channel != self.settings.channel:
            self.settings.channel = channel
            self.settings.save(self.data_dir)
            logger.info("Update channel: %s", channel)
            self.check_now()

    # ------------------------------------------------------------ install

    def why_not(self) -> str | None:
        r = self.result
        if r is None or not r.update_available:
            return "No update is available."
        return apply.why_not_installable(self.kind, r.package)

    def download(self) -> bool:
        """Downloads the available update in the background ("progress",
        then "downloaded" or "error"). False if it can't start."""
        r = self.result
        if r is None or not r.update_available or r.package is None:
            return False
        with self._lock:
            if self._busy:
                return False
            self._busy = True
        self._cancel.clear()
        threading.Thread(target=self._download, args=(r,), name="update-download", daemon=True).start()
        return True

    def cancel(self) -> None:
        self._cancel.set()

    def _download(self, r: checker.CheckResult) -> None:
        pkg = r.package
        dest = self.data_dir / DOWNLOADS_DIR / r.latest / pkg["package"]
        try:
            logger.info("Downloading %s (%s bytes)", pkg["package"], pkg.get("size"))
            path = net.download(pkg["download_url"], dest, int(pkg.get("size") or 0), pkg["sha256"],
                                progress=lambda d, t: self.notify("progress", (d, t)), cancel=self._cancel)
            logger.info("Downloaded and verified %s (SHA-256 %s)", path.name, pkg["sha256"])
            self.downloaded = path
            self._cleanup_downloads(keep=r.latest)
            self.notify("downloaded", path)
        except net.Cancelled:
            logger.info("Download cancelled; it will resume next time")
            self.notify("error", "Download cancelled.")
        except (net.NetworkError, net.IntegrityError, OSError) as exc:
            logger.error("Update download failed: %s", exc)
            self.notify("error", str(exc))
        finally:
            with self._lock:
                self._busy = False

    def install(self, resume_agent: bool) -> None:
        """Starts the installer for the downloaded update. The caller must
        exit the app right after this returns. Raises apply.InstallError."""
        r = self.result
        if r is None or self.downloaded is None or r.package is None:
            raise apply.InstallError("Download the update first.")
        reason = apply.why_not_installable(self.kind, r.package)
        if reason:
            raise apply.InstallError(reason)
        apply.launch(self.kind, self.downloaded, r.package, r.latest, self.installed, resume_agent,
                     self.state, self.data_dir)

    def _cleanup_downloads(self, keep: str | None) -> None:
        root = self.data_dir / DOWNLOADS_DIR
        if not root.is_dir():
            return
        import shutil

        for child in root.iterdir():
            if child.name != keep:
                shutil.rmtree(child, ignore_errors=True)


def describe_check_time(ts: float | None) -> str:
    if not ts:
        return "never"
    return time.strftime("%d %b %Y %H:%M", time.localtime(ts))
