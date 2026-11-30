"""Release manifest: the signed description of one agent release.

Each GitHub Release carries two assets:
    manifest.json       the document below (UTF-8 JSON)
    manifest.json.sig   {"algorithm": "ed25519", "key_id": "...", "signature": "<base64>"}

The signature covers the exact bytes of manifest.json. The manifest holds
the SHA-256 of every installer, so one valid signature vouches for all of
them. An installer is trusted only if the manifest signature is valid AND
the installer's SHA-256 matches the value in the manifest.

Schema (schema_version 1):
{
  "schema_version": 1,
  "agent_id": "gopro-agent",
  "name": "GoPro Agent",
  "description": "...",
  "repository": "owner/repo",
  "version": "2.3.0",
  "channel": "stable" | "beta",
  "tag": "gopro-agent-v2.3.0",
  "released_at": "2026-11-30T10:00:00Z",
  "release_notes": "markdown",
  "minimum_supported_version": "2.0.0",     # older installs must update
  "mandatory_update": false,                # every older install must update
  "minimum_backend_version": null,          # optional, informational
  "signing": {"algorithm": "ed25519", "key_id": "..."},
  "platforms": {
    "<os>": {                               # windows | linux | macos
      "<arch>": {                           # x64 | arm64 | x86
        "package": "GoProAgent-Setup-2.3.0.exe",
        "format": "windows-setup",          # windows-setup | deb | linux-setup
        "download_url": "https://github.com/.../releases/download/<tag>/<package>",
        "sha256": "<64 hex>",
        "size": 12345678
      }
    }
  }
}
Readers must ignore unknown fields, so later releases can add some
(e.g. "rpm" packages or "macos/arm64") without breaking older agents.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import re

from . import ed25519
from .versioning import CHANNELS, InvalidVersion, Version

SCHEMA_VERSION = 1
MANIFEST_ASSET = "manifest.json"
SIGNATURE_ASSET = "manifest.json.sig"
FORMATS = ("windows-setup", "deb", "linux-setup")

_SHA256_RE = re.compile(r"[0-9a-f]{64}")


class ManifestError(ValueError):
    """The manifest is malformed, unsigned, or signed by an unknown key."""


def key_id(public_key: bytes) -> str:
    return hashlib.sha256(public_key).hexdigest()[:16]


# ------------------------------------------------------------ signatures


def sign_manifest(manifest_bytes: bytes, private_seed: bytes) -> bytes:
    """Bytes of manifest.json.sig for `manifest_bytes`."""
    pub = ed25519.public_key(private_seed)
    sig = ed25519.sign(private_seed, manifest_bytes)
    doc = {"algorithm": "ed25519", "key_id": key_id(pub),
           "signature": base64.b64encode(sig).decode("ascii")}
    return (json.dumps(doc, indent=2) + "\n").encode("utf-8")


def verify_signature(manifest_bytes: bytes, signature_bytes: bytes,
                     trusted_keys: dict[str, bytes]) -> str:
    """Checks the detached signature and returns the key id that signed it.
    Raises ManifestError if the signature doesn't verify against a trusted key."""
    try:
        doc = json.loads(signature_bytes.decode("utf-8"))
        algorithm, kid = doc["algorithm"], doc["key_id"]
        sig = base64.b64decode(doc["signature"], validate=True)
    except (ValueError, KeyError, TypeError, UnicodeDecodeError, binascii.Error) as exc:
        raise ManifestError(f"Signature file is malformed: {exc}") from None
    if algorithm != "ed25519":
        raise ManifestError(f"Unsupported signature algorithm {algorithm!r}")
    pub = trusted_keys.get(kid)
    if pub is None:
        raise ManifestError(f"Release is signed with an unknown key ({kid})")
    if not ed25519.verify(pub, manifest_bytes, sig):
        raise ManifestError("Release signature is INVALID: the manifest was altered or not signed by us")
    return kid


# ----------------------------------------------------------- validation


def _require(cond: bool, msg: str) -> None:
    if not cond:
        raise ManifestError(msg)


def parse(manifest_bytes: bytes) -> dict:
    """Parses and validates manifest.json. Returns the dict."""
    try:
        m = json.loads(manifest_bytes.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise ManifestError(f"Manifest is not valid JSON: {exc}") from None
    validate(m)
    return m


def validate(m: dict) -> None:
    _require(isinstance(m, dict), "Manifest must be a JSON object")
    _require(m.get("schema_version") == SCHEMA_VERSION,
             f"Unsupported manifest schema_version {m.get('schema_version')!r}")
    for field in ("agent_id", "name", "version", "channel", "tag", "released_at"):
        _require(isinstance(m.get(field), str) and m[field], f"Manifest field {field!r} is missing")
    try:
        v = Version(m["version"])
        if m.get("minimum_supported_version"):
            Version(m["minimum_supported_version"])
    except InvalidVersion as exc:
        raise ManifestError(str(exc)) from None
    _require(m["channel"] in CHANNELS, f"Unknown channel {m['channel']!r}")
    _require(m["channel"] == v.channel,
             f"Version {v} belongs to the {v.channel} channel, not {m['channel']}")
    _require(isinstance(m.get("mandatory_update", False), bool), "mandatory_update must be true/false")
    platforms = m.get("platforms")
    _require(isinstance(platforms, dict) and platforms, "Manifest lists no platforms")
    for os_name, arches in platforms.items():
        _require(isinstance(arches, dict) and arches, f"Platform {os_name!r} lists no architectures")
        for arch, pkg in arches.items():
            where = f"{os_name}/{arch}"
            _require(isinstance(pkg, dict), f"{where}: entry must be an object")
            for field in ("package", "format", "download_url", "sha256"):
                _require(isinstance(pkg.get(field), str) and pkg[field], f"{where}: {field!r} is missing")
            _require(bool(_SHA256_RE.fullmatch(pkg["sha256"])), f"{where}: sha256 must be 64 lowercase hex digits")
            _require(pkg["download_url"].startswith("https://"), f"{where}: download_url must be https")
            _require("/" not in pkg["package"] and "\\" not in pkg["package"] and pkg["package"] not in (".", ".."),
                     f"{where}: package must be a plain file name")
            _require(isinstance(pkg.get("size", 0), int) and pkg.get("size", 0) >= 0, f"{where}: size must be bytes")


def load_verified(manifest_bytes: bytes, signature_bytes: bytes,
                  trusted_keys: dict[str, bytes], expected_agent_id: str | None = None) -> dict:
    """Signature check first, then schema check. This is the only way the
    updater should turn downloaded bytes into a manifest."""
    verify_signature(manifest_bytes, signature_bytes, trusted_keys)
    m = parse(manifest_bytes)
    if expected_agent_id is not None:
        _require(m["agent_id"] == expected_agent_id,
                 f"Manifest is for {m['agent_id']!r}, not {expected_agent_id!r}")
    return m


# ------------------------------------------------------------ selection


def package_for(m: dict, os_name: str, arch: str) -> dict | None:
    """The installer entry for this OS/architecture, or None if there isn't one."""
    return (m.get("platforms") or {}).get(os_name, {}).get(arch)


def update_required(m: dict, installed_version: str | None) -> bool:
    """True if the installed version must be updated: it is older than
    minimum_supported_version, or this release is mandatory and newer."""
    try:
        installed = Version(installed_version or "")
    except InvalidVersion:
        return True
    if m.get("minimum_supported_version") and installed < Version(m["minimum_supported_version"]):
        return True
    return bool(m.get("mandatory_update")) and installed < Version(m["version"])


def sha256_file(path, chunk: int = 1 << 20) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            block = f.read(chunk)
            if not block:
                break
            h.update(block)
    return h.hexdigest()
