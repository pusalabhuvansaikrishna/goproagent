"""Names for the current operating system and CPU architecture, as used in
release manifests ("windows"/"linux"/"macos", "x64"/"arm64")."""

from __future__ import annotations

import platform
import sys

_ARCH_ALIASES = {
    "amd64": "x64", "x86_64": "x64", "x64": "x64",
    "arm64": "arm64", "aarch64": "arm64", "armv8l": "arm64",
    "x86": "x86", "i386": "x86", "i686": "x86",
}


def normalize_os(name: str) -> str:
    n = (name or "").lower()
    if n.startswith("win"):
        return "windows"
    if n.startswith("linux"):
        return "linux"
    if n in ("darwin", "mac", "macos", "osx"):
        return "macos"
    return n


def normalize_arch(name: str) -> str:
    return _ARCH_ALIASES.get((name or "").lower(), (name or "").lower())


def current_os() -> str:
    return normalize_os(sys.platform)


def current_arch() -> str:
    return normalize_arch(platform.machine())
