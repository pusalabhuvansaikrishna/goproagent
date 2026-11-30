"""Starts a GitHub release: sets the version, commits, tags and pushes.
GitHub Actions (.github/workflows/release.yml) then builds, tests, signs and
publishes it.

    publish.bat                 next patch version (2.3.0 -> 2.3.1)
    publish.bat 2.4.0           this version
    publish.bat 2.4.0-beta.1    a beta (GitHub pre-release; only beta-channel agents get it)
    publish.bat --dry-run ...   show what would happen, change nothing

Checks before anything is changed:
  - on branch main, no uncommitted changes, in sync with origin/main
  - the version is newer than version.py and has no tag yet
  - a stable version has a "## <version>" section in CHANGELOG.md
  - the unit tests pass
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import agent_info  # noqa: E402
from tools.release_manifest import changelog_notes  # noqa: E402
from updater.versioning import InvalidVersion, Version, tag_for  # noqa: E402

VERSION_FILE = ROOT / "version.py"


class PublishError(Exception):
    pass


def git(*args: str, check: bool = True) -> str:
    r = subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True)
    if check and r.returncode != 0:
        raise PublishError(f"git {' '.join(args)} failed: {r.stderr.strip() or r.stdout.strip()}")
    return r.stdout.strip()


def current_version() -> str:
    m = re.search(r'__version__\s*=\s*"([^"]+)"', VERSION_FILE.read_text(encoding="utf-8"))
    if not m:
        raise PublishError("could not read __version__ from version.py")
    return m.group(1)


def choose_version(arg: str | None, current: str) -> str:
    cur = Version(current)
    if not arg:
        if cur.is_prerelease:
            raise PublishError(f"current version {current} is a beta; give the next version explicitly")
        major, minor, patch = cur.release[:3]
        return f"{major}.{minor}.{patch + 1}"
    try:
        new = Version(arg)
    except InvalidVersion as exc:
        raise PublishError(str(exc)) from None
    if new <= cur and arg != current:
        raise PublishError(f"{arg} is not newer than the current {current}")
    return arg


def write_version(v: str) -> None:
    text = VERSION_FILE.read_text(encoding="utf-8")
    VERSION_FILE.write_text(re.sub(r'__version__\s*=\s*"[^"]+"', f'__version__ = "{v}"', text),
                            encoding="utf-8", newline="\n")


def main(argv: list[str]) -> int:
    dry = "--dry-run" in argv
    args = [a for a in argv if a != "--dry-run"]
    try:
        if git("rev-parse", "--abbrev-ref", "HEAD") != "main":
            raise PublishError("switch to the main branch first")
        if git("status", "--porcelain"):
            raise PublishError("commit or stash your changes first (git status shows uncommitted files)")
        git("fetch", "--quiet", "--tags", "origin")
        if git("rev-parse", "HEAD") != git("rev-parse", "origin/main"):
            raise PublishError("main is not in sync with origin/main: pull and/or push first")

        current = current_version()
        version = choose_version(args[0] if args else None, current)
        tag = tag_for(agent_info.AGENT_ID, version)
        if git("tag", "--list", tag):
            raise PublishError(f"tag {tag} already exists")
        if not Version(version).is_prerelease and changelog_notes(version) is None:
            raise PublishError(f"add a '## {version}' section with release notes to CHANGELOG.md, commit it, "
                               f"and run this again")

        print(f"Release {version} (tag {tag}), current version {current}")
        print("Running the tests ...")
        r = subprocess.run([sys.executable, "-m", "unittest", "discover", "-s", "tests"], cwd=ROOT)
        if r.returncode != 0:
            raise PublishError("tests failed; nothing was changed")
        if dry:
            print("Dry run: would commit version.py, tag and push. Nothing changed.")
            return 0

        if version != current:
            write_version(version)
            git("add", "version.py")
            git("commit", "-m", f"Release {agent_info.AGENT_NAME} {version}")
        git("tag", "-a", tag, "-m", f"{agent_info.AGENT_NAME} {version}")
        try:
            git("push", "--atomic", "origin", "main", tag)
        except PublishError:
            git("tag", "-d", tag, check=False)
            if version != current:
                git("reset", "--hard", "HEAD~1", check=False)  # undo our own version commit only
            raise
        repo = agent_info.GITHUB_REPOSITORY
        print(f"\nPushed {tag}. GitHub Actions is building and publishing it:")
        print(f"  https://github.com/{repo}/actions/workflows/release.yml")
        print(f"When it finishes (about 15 minutes) it appears at https://github.com/{repo}/releases")
        return 0
    except PublishError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
