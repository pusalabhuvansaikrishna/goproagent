"""Is there a newer version for this computer?

1. Ask the website's backend: POST {api}/agents/{id}/update-check.
2. If that fails (backend down, offline LAN, old backend), read GitHub
   Releases directly.
Either way, the answer is only a hint. What counts is the release's own
manifest.json, and only after its Ed25519 signature verifies against
trusted_keys.py. The version offered, the installer URL and its SHA-256 all
come from that signed manifest. Older versions are never offered, so nobody
can make an agent downgrade.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field

import agent_info

from . import manifest as mf
from . import net
from .platform_info import current_arch, current_os
from .trusted_keys import TRUSTED_KEYS
from .versioning import Version, channel_accepts, is_newer, version_from_tag

logger = logging.getLogger("gopro-agent.updater")

GITHUB_API = "https://api.github.com"

UP_TO_DATE = "up_to_date"
AVAILABLE = "update_available"
NO_RELEASE = "no_release"
NO_PACKAGE = "no_package"      # newer version exists, but not for this OS/architecture
ERROR = "error"


@dataclass
class CheckResult:
    status: str
    installed: str
    latest: str | None = None
    mandatory: bool = False
    release_notes: str = ""
    released_at: str | None = None
    package: dict | None = None        # from the VERIFIED manifest
    manifest: dict | None = None       # the verified manifest
    source: str | None = None          # "backend" or "github"
    error: str | None = None
    checked_at: float = field(default_factory=time.time)

    @property
    def update_available(self) -> bool:
        return self.status == AVAILABLE


def _verified_manifest(manifest_url: str, signature_url: str) -> dict:
    data = net.fetch_bytes(manifest_url)
    sig = net.fetch_bytes(signature_url)
    return mf.load_verified(data, sig, TRUSTED_KEYS, agent_info.AGENT_ID)


def _from_backend(api_url: str, installed: str, os_name: str, arch: str, channel: str) -> dict | None:
    """Verified manifest of the latest release per the backend, or None if
    the backend says there is no newer release."""
    resp = net.post_json(f"{api_url}/agents/{agent_info.AGENT_ID}/update-check", {
        "current_version": installed, "platform": os_name, "arch": arch, "channel": channel})
    if not isinstance(resp, dict):
        raise net.NetworkError("Unexpected update-check response")
    if not resp.get("manifest_url") or not resp.get("signature_url"):
        latest = resp.get("latest_version")
        if latest and is_newer(latest, installed):
            raise net.NetworkError("The update server did not say where the release is")
        return {"_latest_hint": latest}  # up to date (or nothing published)
    return _verified_manifest(resp["manifest_url"], resp["signature_url"])


def _from_github(repository: str, channel: str) -> dict | None:
    releases = net.get_json(f"{GITHUB_API}/repos/{repository}/releases?per_page=30",
                            headers={"Accept": "application/vnd.github+json"})
    if not isinstance(releases, list):
        raise net.NetworkError("Unexpected response from GitHub")
    candidates = []
    for rel in releases:
        if not isinstance(rel, dict) or rel.get("draft"):
            continue
        v = version_from_tag(agent_info.AGENT_ID, rel.get("tag_name") or "")
        if v is None or not channel_accepts(channel, v):
            continue
        assets = {a.get("name"): a.get("browser_download_url") for a in rel.get("assets") or [] if isinstance(a, dict)}
        if assets.get(mf.MANIFEST_ASSET) and assets.get(mf.SIGNATURE_ASSET):
            candidates.append((v, assets))
    if not candidates:
        return None
    v, assets = max(candidates, key=lambda c: c[0])
    return _verified_manifest(assets[mf.MANIFEST_ASSET], assets[mf.SIGNATURE_ASSET])


def check(api_url: str, channel: str, installed: str | None = None,
          os_name: str | None = None, arch: str | None = None) -> CheckResult:
    installed = installed or agent_info.VERSION
    os_name, arch = os_name or current_os(), arch or current_arch()
    m: dict | None
    source = "backend"
    hint = None
    try:
        m = _from_backend(api_url, installed, os_name, arch, channel)
        if m is not None and "_latest_hint" in m:
            hint, m = m["_latest_hint"], None
    except net.NetworkError as exc:
        logger.info("Update server unavailable (%s); checking GitHub Releases directly", exc)
        source = "github"
        try:
            m = _from_github(agent_info.GITHUB_REPOSITORY, channel)
        except net.NetworkError as exc2:
            return CheckResult(ERROR, installed, error=f"Could not check for updates: {exc2}")
        except mf.ManifestError as exc2:
            logger.error("Rejected release from GitHub: %s", exc2)
            return CheckResult(ERROR, installed, error=f"The latest release failed verification: {exc2}")
    except mf.ManifestError as exc:
        logger.error("Rejected release: %s", exc)
        return CheckResult(ERROR, installed, error=f"The latest release failed verification: {exc}")

    if m is None:
        # Backend: no newer release (hint = latest published version, if any).
        # GitHub: no release with a signed manifest yet.
        return CheckResult(UP_TO_DATE if hint else NO_RELEASE, installed, latest=hint, source=source)

    latest = Version(m["version"])
    if not channel_accepts(channel, latest):
        return CheckResult(ERROR, installed, error=f"Server offered beta {latest} on the {channel} channel; ignored")
    common = dict(installed=installed, latest=m["version"], release_notes=m.get("release_notes") or "",
                  released_at=m.get("released_at"), manifest=m, source=source)
    if not is_newer(m["version"], installed):
        return CheckResult(UP_TO_DATE, **common)
    pkg = mf.package_for(m, os_name, arch)
    if pkg is None:
        return CheckResult(NO_PACKAGE, **common,
                           error=f"Version {m['version']} has no installer for {os_name}/{arch}")
    return CheckResult(AVAILABLE, **common, package=pkg, mandatory=mf.update_required(m, installed))
