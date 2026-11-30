"""Version numbers: parsing, comparison, channels and release tags.

Versions look like "2.3.0" (stable) or "2.3.0-beta.1" (beta). They follow
semantic-versioning order, so a pre-release sorts BEFORE its final release:
    2.2.1 < 2.3.0-beta.1 < 2.3.0-beta.2 < 2.3.0
"""

from __future__ import annotations

import functools
import re

_VERSION_RE = re.compile(r"(\d+(?:\.\d+){1,3})(?:-([0-9A-Za-z.-]+))?")

STABLE = "stable"
BETA = "beta"
CHANNELS = (STABLE, BETA)


class InvalidVersion(ValueError):
    pass


@functools.total_ordering
class Version:
    __slots__ = ("text", "release", "pre")

    def __init__(self, text: str) -> None:
        text = (text or "").strip().lstrip("vV")
        m = _VERSION_RE.fullmatch(text)
        if not m:
            raise InvalidVersion(f"{text!r} is not a version like 2.3.0 or 2.3.0-beta.1")
        nums = [int(p) for p in m.group(1).split(".")]
        while len(nums) < 3:
            nums.append(0)
        while len(nums) > 3 and nums[-1] == 0:  # 2.3.0.0 == 2.3.0
            nums.pop()
        self.text = text
        self.release = tuple(nums)
        self.pre = tuple(int(p) if p.isdigit() else p for p in m.group(2).split(".")) if m.group(2) else ()

    @property
    def is_prerelease(self) -> bool:
        return bool(self.pre)

    @property
    def channel(self) -> str:
        return BETA if self.pre else STABLE

    def _key(self) -> tuple:
        # Final release sorts after any pre-release of the same numbers.
        # Within a pre-release, numbers sort before words (semver rule 11).
        pre = tuple((0, p, "") if isinstance(p, int) else (1, 0, p) for p in self.pre)
        return (self.release, 1 if not self.pre else 0, pre)

    def __eq__(self, other: object) -> bool:
        return isinstance(other, Version) and self._key() == other._key()

    def __lt__(self, other: "Version") -> bool:
        return self._key() < other._key()

    def __hash__(self) -> int:
        return hash(self._key())

    def __str__(self) -> str:
        return self.text

    def __repr__(self) -> str:
        return f"Version({self.text!r})"


def parse(text: str) -> Version:
    return Version(text)


def try_parse(text: str | None) -> Version | None:
    try:
        return Version(text or "")
    except InvalidVersion:
        return None


def is_newer(candidate: str, current: str | None) -> bool:
    """True if `candidate` is newer than `current`. A missing or unreadable
    current version counts as older, so the candidate wins."""
    cur = try_parse(current)
    return cur is None or Version(candidate) > cur


def channel_accepts(channel: str, version: Version) -> bool:
    """Stable users only see stable releases. Beta users see both, so they
    move on to the final release once it ships."""
    return channel == BETA or not version.is_prerelease


def tag_for(agent_id: str, version: str) -> str:
    return f"{agent_id}-v{version}"


def version_from_tag(agent_id: str, tag: str) -> Version | None:
    prefix = f"{agent_id}-v"
    if not tag.startswith(prefix):
        return None
    return try_parse(tag[len(prefix):])
