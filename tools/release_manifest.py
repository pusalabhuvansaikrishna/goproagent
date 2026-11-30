"""Builds, signs and verifies the release manifest.

    python tools/release_manifest.py keygen  --out-dir <folder outside the repo>
    python tools/release_manifest.py build   --dist dist --tag gopro-agent-v2.3.0 [--out dist]
    python tools/release_manifest.py verify  --dist dist

build
    Reads the version from version.py, the identity from agent_info.py,
    packages and policy from release.json, and notes from CHANGELOG.md. It
    hashes each installer, writes dist/manifest.json and dist/SHA256SUMS.txt,
    and signs the manifest if AGENT_SIGNING_KEY is set (base64 32-byte
    Ed25519 private key; in CI that's a GitHub secret). Fails if the tag
    doesn't match version.py, a package is missing, or a stable release has
    no CHANGELOG entry.
verify
    Checks manifest.json.sig against the public keys built into the agent
    (updater/trusted_keys.py), and every package against its SHA-256. CI
    runs it before publishing, so a release signed with the wrong key is
    never published: installed agents would reject it.
keygen
    Creates a new key pair. The private key is written ONLY to --out-dir.
    It prints the public key line to paste into updater/trusted_keys.py.
"""

from __future__ import annotations

import argparse
import base64
import datetime as dt
import json
import os
import re
import secrets
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import agent_info  # noqa: E402
from updater import ed25519  # noqa: E402
from updater import manifest as mf  # noqa: E402
from updater.versioning import Version, tag_for  # noqa: E402


class ReleaseError(Exception):
    pass


def load_config(root: Path = ROOT) -> dict:
    return json.loads((root / "release.json").read_text(encoding="utf-8"))


def changelog_notes(version: str, root: Path = ROOT) -> str | None:
    """The CHANGELOG.md section for `version` ("## 2.3.0" or "## [2.3.0] - date")."""
    path = root / "CHANGELOG.md"
    if not path.is_file():
        return None
    text = path.read_text(encoding="utf-8")
    head = re.compile(r"^##\s+\[?" + re.escape(version) + r"\]?([ \t][^\n]*)?$", re.M)
    m = head.search(text)
    if not m:
        return None
    nxt = re.compile(r"^##\s", re.M).search(text, m.end())
    body = text[m.end():nxt.start() if nxt else len(text)].strip()
    return body or None


def build_manifest(dist: Path, tag: str, version: str, config: dict, notes: str | None,
                   repository: str, released_at: str | None = None, test_build: bool = False) -> dict:
    v = Version(version)
    expected_tag = tag_for(agent_info.AGENT_ID, version)
    if tag != expected_tag:
        raise ReleaseError(f"Tag {tag!r} does not match version.py ({version}); expected {expected_tag!r}")
    if notes is None and test_build:
        notes = "Test build (not published)."
    if notes is None:
        if not v.is_prerelease:
            raise ReleaseError(f"CHANGELOG.md has no '## {version}' section; stable releases need release notes")
        notes = "Beta release."

    platforms: dict = {}
    for spec in config["packages"]:
        name = spec["file"].format(version=version)
        path = dist / name
        if not path.is_file():
            raise ReleaseError(f"Package {name} for {spec['os']}/{spec['arch']} is missing from {dist}")
        if spec["format"] not in mf.FORMATS:
            raise ReleaseError(f"Unknown package format {spec['format']!r}")
        platforms.setdefault(spec["os"], {})[spec["arch"]] = {
            "package": name,
            "format": spec["format"],
            "download_url": f"https://github.com/{repository}/releases/download/{tag}/{name}",
            "sha256": mf.sha256_file(path),
            "size": path.stat().st_size,
        }

    m = {
        "schema_version": mf.SCHEMA_VERSION,
        "agent_id": agent_info.AGENT_ID,
        "name": agent_info.AGENT_NAME,
        "description": agent_info.AGENT_DESCRIPTION,
        "repository": repository,
        "version": version,
        "channel": v.channel,
        "tag": tag,
        "released_at": released_at or dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "release_notes": notes,
        "minimum_supported_version": config.get("minimum_supported_version"),
        "mandatory_update": bool(config.get("mandatory_update", False)),
        "minimum_backend_version": config.get("minimum_backend_version"),
        "signing": None,
        "platforms": platforms,
    }
    if m["minimum_supported_version"] and Version(m["minimum_supported_version"]) > v:
        raise ReleaseError("minimum_supported_version is newer than the release itself")
    mf.validate(m)
    return m


def _private_seed() -> bytes | None:
    raw = os.environ.get("AGENT_SIGNING_KEY", "").strip()
    if not raw:
        return None
    try:
        seed = base64.b64decode(raw, validate=True)
    except ValueError:
        raise ReleaseError("AGENT_SIGNING_KEY is not valid base64") from None
    if len(seed) != 32:
        raise ReleaseError("AGENT_SIGNING_KEY must decode to 32 bytes (an Ed25519 private key)")
    return seed


def cmd_build(args: argparse.Namespace) -> None:
    from version import __version__
    dist, out = Path(args.dist), Path(args.out or args.dist)
    out.mkdir(parents=True, exist_ok=True)
    m = build_manifest(dist, args.tag, __version__, load_config(), changelog_notes(__version__),
                       args.repository or agent_info.GITHUB_REPOSITORY, test_build=args.test_build)
    seed = _private_seed()
    if seed is not None:
        m["signing"] = {"algorithm": "ed25519", "key_id": mf.key_id(ed25519.public_key(seed))}
    data = (json.dumps(m, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    (out / mf.MANIFEST_ASSET).write_bytes(data)
    sums = "".join(f"{p['sha256']}  {p['package']}\n" for arches in m["platforms"].values() for p in arches.values())
    (out / "SHA256SUMS.txt").write_text(sums, encoding="utf-8", newline="\n")
    print(f"Wrote {out / mf.MANIFEST_ASSET} for {m['tag']} ({m['channel']})")
    if seed is None:
        if args.require_signature:
            raise ReleaseError("AGENT_SIGNING_KEY is not set; refusing to build an unsigned release")
        print("WARNING: AGENT_SIGNING_KEY not set -- manifest NOT signed; agents will refuse this release")
        return
    (out / mf.SIGNATURE_ASSET).write_bytes(mf.sign_manifest(data, seed))
    print(f"Signed with key {m['signing']['key_id']}")


def cmd_verify(args: argparse.Namespace) -> None:
    from updater.trusted_keys import TRUSTED_KEYS
    dist = Path(args.dist)
    data = (dist / mf.MANIFEST_ASSET).read_bytes()
    sig_path = dist / mf.SIGNATURE_ASSET
    if not sig_path.is_file():
        raise ReleaseError(f"{sig_path} is missing")
    m = mf.load_verified(data, sig_path.read_bytes(), TRUSTED_KEYS, agent_info.AGENT_ID)
    for arches in m["platforms"].values():
        for pkg in arches.values():
            path = dist / pkg["package"]
            if mf.sha256_file(path) != pkg["sha256"]:
                raise ReleaseError(f"{pkg['package']}: SHA-256 does not match the manifest")
    print(f"OK: {m['tag']} signature valid and all packages match")


def cmd_keygen(args: argparse.Namespace) -> None:
    out = Path(args.out_dir).resolve()
    if out == ROOT or ROOT in out.parents:
        raise ReleaseError("Write the private key OUTSIDE the repository")
    out.mkdir(parents=True, exist_ok=True)
    key_file = out / "agent-signing-ed25519.key"
    if key_file.exists():
        raise ReleaseError(f"{key_file} already exists; not overwriting a signing key")
    seed = secrets.token_bytes(32)
    pub = ed25519.public_key(seed)
    key_file.write_text(base64.b64encode(seed).decode("ascii") + "\n", encoding="ascii")
    try:
        key_file.chmod(0o600)
    except OSError:
        pass
    kid = mf.key_id(pub)
    print(f"Private key written to {key_file}")
    print("  Put its contents in the GitHub secret AGENT_SIGNING_KEY, keep a backup offline.")
    print("Add this line to _KEYS_B64 in updater/trusted_keys.py:")
    print(f'    "{kid}": "{base64.b64encode(pub).decode("ascii")}",')


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("build")
    b.add_argument("--dist", required=True)
    b.add_argument("--tag", required=True)
    b.add_argument("--out")
    b.add_argument("--repository", help="owner/name (default: agent_info.GITHUB_REPOSITORY)")
    b.add_argument("--require-signature", action="store_true")
    b.add_argument("--test-build", action="store_true", help="allow missing release notes (nothing is published)")
    v = sub.add_parser("verify")
    v.add_argument("--dist", required=True)
    k = sub.add_parser("keygen")
    k.add_argument("--out-dir", required=True)
    args = p.parse_args(argv)
    try:
        {"build": cmd_build, "verify": cmd_verify, "keygen": cmd_keygen}[args.cmd](args)
    except (ReleaseError, mf.ManifestError, OSError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
