"""HTTPS networking for the updater (standard library only).

- Only https:// URLs are fetched, and redirects to anything else are refused
  (GitHub redirects downloads to its https storage host). The one exception
  is a loopback http:// API URL, for local testing.
- Responses are size-limited.
- Downloads resume after an interruption (HTTP Range), are written to a
  ".part" file, and are renamed to their final name only after their size
  and SHA-256 match the signed manifest. A corrupted file is deleted.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import ssl
import threading
import urllib.error
import urllib.request
from pathlib import Path
from typing import Callable
from urllib.parse import urlsplit

import agent_info

TIMEOUT = 20
MAX_JSON_BYTES = 2 << 20
USER_AGENT = f"GoProAgent/{agent_info.VERSION} (updater)"


class NetworkError(Exception):
    """Could not reach the server, or it answered with an error."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class IntegrityError(Exception):
    """A download doesn't match its signed checksum/size."""


class Cancelled(Exception):
    pass


def _allowed(url: str) -> bool:
    parts = urlsplit(url)
    if parts.scheme == "https":
        return True
    return parts.scheme == "http" and parts.hostname in ("127.0.0.1", "localhost", "::1")


class _SafeRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not _allowed(newurl):
            raise NetworkError(f"Refusing to follow a redirect to a non-HTTPS address ({urlsplit(newurl).scheme}://)")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _context() -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    try:  # PyInstaller builds may lack a CA bundle the system OpenSSL would find
        import certifi  # type: ignore

        ctx.load_verify_locations(certifi.where())
    except Exception:  # noqa: BLE001
        pass
    return ctx


_opener = urllib.request.build_opener(_SafeRedirects(), urllib.request.HTTPSHandler(context=_context()))


def open_url(request: urllib.request.Request, timeout: float = TIMEOUT):
    """The one place that touches the network (tests replace it)."""
    return _opener.open(request, timeout=timeout)


def _request(url: str, data: bytes | None = None, headers: dict | None = None) -> urllib.request.Request:
    if not _allowed(url):
        raise NetworkError(f"Refusing a non-HTTPS address: {url}")
    h = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    h.update(headers or {})
    return urllib.request.Request(url, data=data, headers=h, method="POST" if data is not None else "GET")


def _read_limited(resp, limit: int) -> bytes:
    data = resp.read(limit + 1)
    if len(data) > limit:
        raise NetworkError("Response is unexpectedly large")
    return data


def fetch_bytes(url: str, limit: int = MAX_JSON_BYTES, headers: dict | None = None) -> bytes:
    try:
        with open_url(_request(url, headers=headers)) as resp:
            return _read_limited(resp, limit)
    except urllib.error.HTTPError as exc:
        raise NetworkError(f"{urlsplit(url).hostname} answered HTTP {exc.code}", exc.code) from None
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise NetworkError(f"Could not reach {urlsplit(url).hostname}: {getattr(exc, 'reason', exc)}") from None


def get_json(url: str, headers: dict | None = None):
    try:
        return json.loads(fetch_bytes(url, headers=headers).decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        raise NetworkError(f"{urlsplit(url).hostname} returned invalid JSON") from None


def post_json(url: str, body: dict):
    data = json.dumps(body).encode("utf-8")
    try:
        with open_url(_request(url, data=data, headers={"Content-Type": "application/json"})) as resp:
            return json.loads(_read_limited(resp, MAX_JSON_BYTES).decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise NetworkError(f"{urlsplit(url).hostname} answered HTTP {exc.code}", exc.code) from None
    except (urllib.error.URLError, OSError) as exc:
        raise NetworkError(f"Could not reach {urlsplit(url).hostname}: {getattr(exc, 'reason', exc)}") from None
    except (ValueError, UnicodeDecodeError):
        raise NetworkError(f"{urlsplit(url).hostname} returned invalid JSON") from None


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def download(url: str, dest: Path, size: int, sha256: str,
             progress: Callable[[int, int], None] | None = None,
             cancel: threading.Event | None = None) -> Path:
    """Downloads `url` to `dest` and returns it, verified. Resumes a previous
    partial download. Raises NetworkError, IntegrityError or Cancelled."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.is_file() and sha256_file(dest) == sha256:
        return dest  # already downloaded and verified
    if size > 0:
        free = shutil.disk_usage(dest.parent).free
        if free < size + (64 << 20):
            raise NetworkError(f"Not enough free disk space for the update ({size >> 20} MB needed)")
    part = dest.with_name(dest.name + ".part")
    have = part.stat().st_size if part.is_file() else 0
    if size and have > size:
        part.unlink()
        have = 0
    headers = {"Accept": "application/octet-stream"}
    if have:
        headers["Range"] = f"bytes={have}-"
    try:
        with open_url(_request(url, headers=headers), timeout=60) as resp:
            status = getattr(resp, "status", 200)
            if have and status != 206:  # server ignored Range: start over
                have = 0
            with open(part, "ab" if have else "wb") as f:
                done = have
                while True:
                    if cancel is not None and cancel.is_set():
                        raise Cancelled()
                    block = resp.read(256 << 10)
                    if not block:
                        break
                    done += len(block)
                    if size and done > size:
                        raise IntegrityError("The download is larger than the release says; it was discarded")
                    f.write(block)
                    if progress:
                        progress(done, size)
    except urllib.error.HTTPError as exc:
        if exc.code == 416:  # range not satisfiable: our partial file is stale
            part.unlink(missing_ok=True)
        raise NetworkError(f"Download failed: HTTP {exc.code}", exc.code) from None
    except (urllib.error.URLError, OSError) as exc:
        raise NetworkError(f"Download interrupted: {getattr(exc, 'reason', exc)}. It will resume next time.") from None
    except IntegrityError:
        part.unlink(missing_ok=True)
        raise
    if size and part.stat().st_size != size:
        raise NetworkError("Download incomplete; it will resume next time.")
    if sha256_file(part) != sha256:
        part.unlink(missing_ok=True)
        raise IntegrityError("The downloaded file is corrupted (SHA-256 does not match the signed release); "
                             "it was deleted")
    os.replace(part, dest)
    return dest
