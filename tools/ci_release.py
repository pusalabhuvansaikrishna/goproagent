"""Helpers for the GitHub Actions release workflow (.github/workflows/release.yml).

    python tools/ci_release.py info  --event push --ref-name gopro-agent-v2.3.0 --existing-tags tags.txt
        Checks that a release may be made and prints key=value lines for
        $GITHUB_OUTPUT: version, tag, prerelease, make_latest.
    python tools/ci_release.py notes --manifest dist/manifest.json --out notes.md
        Writes the GitHub Release description.

Rules enforced by `info` (any failure stops the workflow before building):
  - On a tag push, the tag must be exactly <agent_id>-v<version.py>.
  - The tag must not have a release yet (published releases are never
    replaced; delete a leftover draft first).
  - The version must be newer than every published release. A stable one needs
    a "## <version>" section in CHANGELOG.md.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import agent_info  # noqa: E402
from tools.release_manifest import changelog_notes  # noqa: E402
from updater.versioning import Version, tag_for, version_from_tag  # noqa: E402


class CheckFailed(Exception):
    pass


def release_info(version: str, event: str, ref_name: str, existing_tags: list[str],
                 notes: str | None, test_build: bool = False) -> dict[str, str]:
    """test_build=True (manual run with "publish" unticked): nothing will be
    published, so the release-only rules (new version, release notes) are
    reported as warnings instead of stopping the build."""
    v = Version(version)
    tag = tag_for(agent_info.AGENT_ID, version)
    if event == "push" and ref_name != tag:
        raise CheckFailed(f"Tag {ref_name!r} does not match version.py ({version}); expected {tag!r}. "
                          f"Update version.py, commit, and tag that commit.")
    problems = []
    if tag in existing_tags:
        problems.append(f"{tag} already has a GitHub Release (or a leftover draft). Releases are never "
                        f"replaced: raise the version in version.py, or delete the draft first.")
    released = [x for x in (version_from_tag(agent_info.AGENT_ID, t) for t in existing_tags) if x is not None]
    newer = [x for x in released if x >= v]
    if newer and tag not in existing_tags:
        problems.append(f"{version} is not newer than the already released {max(newer)}; "
                        f"installed agents would never update to it.")
    if notes is None and not v.is_prerelease:
        problems.append(f"CHANGELOG.md has no '## {version}' section; stable releases need release notes.")
    if problems and not test_build:
        raise CheckFailed(" ".join(problems))
    for p in problems:
        print(f"::warning::Test build only (would block a release): {p}", file=sys.stderr)
    newest_stable = max((x for x in released if not x.is_prerelease), default=None)
    make_latest = not v.is_prerelease and (newest_stable is None or v > newest_stable)
    return {
        "version": version,
        "tag": tag,
        "prerelease": "true" if v.is_prerelease else "false",
        "make_latest": "true" if make_latest else "false",
    }


def release_notes(manifest: dict) -> str:
    v = manifest["version"]
    lines = [manifest.get("release_notes") or "", "", "## Download", "",
             "| Your computer | File |", "|---|---|"]
    labels = {("windows", "x64"): "Windows 10/11 (64-bit)",
              ("linux", "x64"): "Ubuntu 20.04+, Debian 11+, Mint 20+ (64-bit)"}
    for os_name, arches in sorted(manifest["platforms"].items(), reverse=True):
        for arch, pkg in sorted(arches.items()):
            label = labels.get((os_name, arch), f"{os_name} {arch}")
            lines.append(f"| {label} | [`{pkg['package']}`]({pkg['download_url']}) |")
    lines += ["", "Installation help: [docs/INSTALL.md]"
              f"(https://github.com/{manifest['repository']}/blob/{manifest['tag']}/docs/INSTALL.md)", "",
              "## Verify", "",
              "`manifest.json` lists every installer's SHA-256 and is signed (Ed25519, `manifest.json.sig`); "
              "the agent's updater checks both before installing. To check a download by hand, compare it "
              "with `SHA256SUMS.txt`:", "", "```",
              *[f"{p['sha256']}  {p['package']}" for a in manifest["platforms"].values() for p in a.values()],
              "```"]
    if manifest.get("mandatory_update"):
        lines.insert(0, f"> **Required update.** Versions older than {v} must update.\n")
    elif manifest.get("minimum_supported_version"):
        lines += ["", f"Versions older than {manifest['minimum_supported_version']} must update."]
    return "\n".join(lines).strip() + "\n"


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser()
    sub = p.add_subparsers(dest="cmd", required=True)
    i = sub.add_parser("info")
    i.add_argument("--event", required=True)
    i.add_argument("--ref-name", default="")
    i.add_argument("--existing-tags", help="file with one existing release tag per line")
    i.add_argument("--test-build", action="store_true", help="nothing will be published: warn instead of fail")
    n = sub.add_parser("notes")
    n.add_argument("--manifest", required=True)
    n.add_argument("--out", required=True)
    args = p.parse_args(argv)
    try:
        if args.cmd == "info":
            from version import __version__
            tags = []
            if args.existing_tags:
                tags = [t.strip() for t in Path(args.existing_tags).read_text(encoding="utf-8").splitlines() if t.strip()]
            info = release_info(__version__, args.event, args.ref_name, tags, changelog_notes(__version__),
                                test_build=args.test_build)
            for k, val in info.items():
                print(f"{k}={val}")
        else:
            manifest = json.loads(Path(args.manifest).read_text(encoding="utf-8"))
            Path(args.out).write_text(release_notes(manifest), encoding="utf-8")
    except (CheckFailed, ValueError, OSError) as exc:
        print(f"::error::{exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
