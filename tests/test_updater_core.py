"""Signatures, versions, platforms and the release manifest.

Run:  python -m unittest discover -s tests -v
"""

import base64
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import agent_info  # noqa: E402
from tools import release_manifest as rm  # noqa: E402
from updater import ed25519, platform_info  # noqa: E402
from updater import manifest as mf  # noqa: E402
from updater.versioning import (BETA, STABLE, InvalidVersion, Version, channel_accepts,  # noqa: E402
                                is_newer, tag_for, version_from_tag)

# RFC 8032 section 7.1, tests 1-3.
RFC_VECTORS = [
    ("9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60",
     "d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a", "",
     "e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e065224901555fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b"),
    ("4ccd089b28ff96da9db6c346ec114e0f5b8a319f35aba624da8cf6ed4fb8a6fb",
     "3d4017c3e843895a92b70aa74d1b7ebc9c982ccf2ec4968cc0cd55f12af4660c", "72",
     "92a009a9f0d4cab8720e820b5f642540a2b27b5416503f8fb3762223ebdb69da085ac1e43e15996e458f3613d0f11d8c387b2eaeb4302aeeb00d291612bb0c00"),
    ("c5aa8df43f9f837bedb7442f31dcb7b166d38535076f094b85ce3a2e0b4458f7",
     "fc51cd8e6218a1a38da47ed00230f0580816ed13ba3303ac5deb911548908025", "af82",
     "6291d657deec24024827e69c3abe01a30ce548a284743a445e3680d7db5ac3ac18ff9b538d16f290ae67f760984dc6594a7c15e9716ed28dc027beceea1ec40a"),
]

SEED = bytes(range(32))


class Ed25519(unittest.TestCase):
    def test_rfc8032_vectors(self):
        for sk, pk, msg, sig in RFC_VECTORS:
            sk, pk, msg, sig = map(bytes.fromhex, (sk, pk, msg, sig))
            self.assertEqual(ed25519.public_key(sk), pk)
            self.assertEqual(ed25519.sign(sk, msg), sig)
            self.assertTrue(ed25519.verify(pk, msg, sig))

    def test_rejects_tampering(self):
        pk = ed25519.public_key(SEED)
        sig = ed25519.sign(SEED, b"hello")
        self.assertFalse(ed25519.verify(pk, b"hellO", sig))
        bad = bytearray(sig)
        bad[5] ^= 1
        self.assertFalse(ed25519.verify(pk, b"hello", bytes(bad)))
        self.assertFalse(ed25519.verify(ed25519.public_key(bytes(32)), b"hello", sig))
        self.assertFalse(ed25519.verify(pk, b"hello", sig[:63]))
        # s >= group order (malleability) is rejected
        s = int.from_bytes(sig[32:], "little") + ed25519._Q
        self.assertFalse(ed25519.verify(pk, b"hello", sig[:32] + s.to_bytes(32, "little")))

    def test_matches_cryptography_library(self):
        try:
            from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
            from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
        except ImportError:
            self.skipTest("cryptography not installed")
        for seed in (SEED, os.urandom(32)):
            key = Ed25519PrivateKey.from_private_bytes(seed)
            pub = key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
            self.assertEqual(ed25519.public_key(seed), pub)
            msg = os.urandom(300)
            self.assertEqual(ed25519.sign(seed, msg), key.sign(msg))


class Versions(unittest.TestCase):
    def test_ordering(self):
        order = ["1.9.9", "2.2.1", "2.3.0-alpha", "2.3.0-beta.1", "2.3.0-beta.2", "2.3.0-beta.10",
                 "2.3.0-rc.1", "2.3.0", "2.3.1", "2.10.0"]
        parsed = [Version(v) for v in order]
        self.assertEqual(sorted(reversed(parsed)), parsed)

    def test_equivalent_forms(self):
        self.assertEqual(Version("v2.3"), Version("2.3.0"))
        self.assertEqual(Version("2.3.0.0"), Version("2.3.0"))

    def test_invalid(self):
        for bad in ("", "latest", "2", "2.x.0", "2.3.0-", "2.3.0 beta"):
            with self.assertRaises(InvalidVersion, msg=bad):
                Version(bad)

    def test_channels(self):
        self.assertEqual(Version("2.3.0").channel, STABLE)
        self.assertEqual(Version("2.3.0-beta.1").channel, BETA)
        self.assertFalse(channel_accepts(STABLE, Version("2.3.0-beta.1")))
        self.assertTrue(channel_accepts(BETA, Version("2.3.0-beta.1")))
        self.assertTrue(channel_accepts(BETA, Version("2.3.0")))

    def test_is_newer(self):
        self.assertTrue(is_newer("2.3.0", "2.2.1"))
        self.assertFalse(is_newer("2.2.1", "2.2.1"))
        self.assertTrue(is_newer("2.3.0", None))
        self.assertTrue(is_newer("2.3.0", "garbage"))

    def test_tags(self):
        self.assertEqual(tag_for("gopro-agent", "2.3.0"), "gopro-agent-v2.3.0")
        self.assertEqual(version_from_tag("gopro-agent", "gopro-agent-v2.3.0-beta.1"), Version("2.3.0-beta.1"))
        self.assertIsNone(version_from_tag("gopro-agent", "document-agent-v1.0.0"))
        self.assertIsNone(version_from_tag("gopro-agent", "gopro-agent-vNEXT"))


class Platforms(unittest.TestCase):
    def test_normalize(self):
        self.assertEqual(platform_info.normalize_os("win32"), "windows")
        self.assertEqual(platform_info.normalize_os("linux"), "linux")
        self.assertEqual(platform_info.normalize_os("darwin"), "macos")
        self.assertEqual(platform_info.normalize_arch("AMD64"), "x64")
        self.assertEqual(platform_info.normalize_arch("x86_64"), "x64")
        self.assertEqual(platform_info.normalize_arch("aarch64"), "arm64")

    def test_current_is_known(self):
        self.assertIn(platform_info.current_os(), ("windows", "linux", "macos"))
        self.assertTrue(platform_info.current_arch())


def sample_manifest(version="2.3.0", **over) -> dict:
    m = {
        "schema_version": 1, "agent_id": "gopro-agent", "name": "GoPro Agent", "description": "d",
        "repository": "o/r", "version": version, "channel": Version(version).channel,
        "tag": f"gopro-agent-v{version}", "released_at": "2026-11-30T00:00:00Z", "release_notes": "n",
        "minimum_supported_version": "2.0.0", "mandatory_update": False, "minimum_backend_version": None,
        "platforms": {"windows": {"x64": {
            "package": f"GoProAgent-Setup-{version}.exe", "format": "windows-setup",
            "download_url": f"https://github.com/o/r/releases/download/gopro-agent-v{version}/x.exe",
            "sha256": "a" * 64, "size": 10}}},
    }
    m.update(over)
    return m


class Manifest(unittest.TestCase):
    def setUp(self):
        self.pub = ed25519.public_key(SEED)
        self.keys = {mf.key_id(self.pub): self.pub}
        self.data = json.dumps(sample_manifest()).encode()
        self.sig = mf.sign_manifest(self.data, SEED)

    def test_signed_roundtrip(self):
        m = mf.load_verified(self.data, self.sig, self.keys, "gopro-agent")
        self.assertEqual(m["version"], "2.3.0")

    def test_altered_manifest_rejected(self):
        altered = self.data.replace(b'"a' + b"a" * 63, b'"b' + b"a" * 63)
        with self.assertRaisesRegex(mf.ManifestError, "INVALID"):
            mf.load_verified(altered, self.sig, self.keys)

    def test_unknown_key_rejected(self):
        other = mf.sign_manifest(self.data, bytes(32))
        with self.assertRaisesRegex(mf.ManifestError, "unknown key"):
            mf.load_verified(self.data, other, self.keys)

    def test_malformed_signature_rejected(self):
        for bad in (b"", b"{}", b"not json", b'{"algorithm":"rsa","key_id":"x","signature":"AA=="}'):
            with self.assertRaises(mf.ManifestError):
                mf.verify_signature(self.data, bad, self.keys)

    def test_wrong_agent_rejected(self):
        with self.assertRaisesRegex(mf.ManifestError, "not 'document-agent'"):
            mf.load_verified(self.data, self.sig, self.keys, "document-agent")

    def test_validation(self):
        bad_cases = [
            {"schema_version": 2},
            {"channel": "beta"},  # stable version on beta channel
            {"version": "nope"},
            {"platforms": {}},
            {"platforms": {"windows": {"x64": {**sample_manifest()["platforms"]["windows"]["x64"], "sha256": "xyz"}}}},
            {"platforms": {"windows": {"x64": {**sample_manifest()["platforms"]["windows"]["x64"],
                                              "download_url": "http://insecure"}}}},
            {"platforms": {"windows": {"x64": {**sample_manifest()["platforms"]["windows"]["x64"],
                                              "package": "../evil.exe"}}}},
        ]
        for over in bad_cases:
            m = sample_manifest()
            m.update(over)
            with self.assertRaises(mf.ManifestError, msg=over):
                mf.validate(m)

    def test_unknown_fields_ignored(self):
        mf.validate(sample_manifest(future_field={"x": 1}))

    def test_package_selection(self):
        m = sample_manifest()
        self.assertEqual(mf.package_for(m, "windows", "x64")["format"], "windows-setup")
        self.assertIsNone(mf.package_for(m, "linux", "x64"))
        self.assertIsNone(mf.package_for(m, "windows", "arm64"))

    def test_update_required(self):
        m = sample_manifest(minimum_supported_version="2.1.0")
        self.assertTrue(mf.update_required(m, "2.0.5"))
        self.assertFalse(mf.update_required(m, "2.2.0"))
        self.assertTrue(mf.update_required(m, None))
        mand = sample_manifest(mandatory_update=True)
        self.assertTrue(mf.update_required(mand, "2.2.0"))
        self.assertFalse(mf.update_required(mand, "2.3.0"))


class ReleaseTool(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dist = Path(self.tmp.name)
        (self.dist / "GoProAgent-Setup-2.3.0.exe").write_bytes(b"windows setup")
        (self.dist / "goproagent_2.3.0_amd64.deb").write_bytes(b"debian package")
        self.config = rm.load_config()

    def tearDown(self):
        self.tmp.cleanup()

    def test_build_manifest(self):
        m = rm.build_manifest(self.dist, "gopro-agent-v2.3.0", "2.3.0", self.config, "notes", "o/r")
        self.assertEqual(m["agent_id"], agent_info.AGENT_ID)
        self.assertEqual(set(m["platforms"]), {"windows", "linux"})
        deb = m["platforms"]["linux"]["x64"]
        self.assertEqual(deb["download_url"],
                         "https://github.com/o/r/releases/download/gopro-agent-v2.3.0/goproagent_2.3.0_amd64.deb")
        self.assertEqual(deb["sha256"], mf.sha256_file(self.dist / "goproagent_2.3.0_amd64.deb"))
        self.assertEqual(deb["size"], len(b"debian package"))

    def test_tag_must_match_version(self):
        with self.assertRaisesRegex(rm.ReleaseError, "does not match"):
            rm.build_manifest(self.dist, "gopro-agent-v2.4.0", "2.3.0", self.config, "n", "o/r")

    def test_missing_package(self):
        (self.dist / "goproagent_2.3.0_amd64.deb").unlink()
        with self.assertRaisesRegex(rm.ReleaseError, "missing"):
            rm.build_manifest(self.dist, "gopro-agent-v2.3.0", "2.3.0", self.config, "n", "o/r")

    def test_stable_needs_notes_beta_does_not(self):
        with self.assertRaisesRegex(rm.ReleaseError, "CHANGELOG"):
            rm.build_manifest(self.dist, "gopro-agent-v2.3.0", "2.3.0", self.config, None, "o/r")
        for name in ("GoProAgent-Setup-2.4.0-beta.1.exe", "goproagent_2.4.0-beta.1_amd64.deb"):
            (self.dist / name).write_bytes(b"x")
        m = rm.build_manifest(self.dist, "gopro-agent-v2.4.0-beta.1", "2.4.0-beta.1", self.config, None, "o/r")
        self.assertEqual(m["channel"], "beta")

    def test_changelog_section(self):
        with tempfile.TemporaryDirectory() as d:
            Path(d, "CHANGELOG.md").write_text(
                "# Changelog\n\n## [2.3.0] - 2026-11-30\n- new\n- fixed\n\n## 2.2.1\n- old\n", encoding="utf-8")
            self.assertEqual(rm.changelog_notes("2.3.0", Path(d)), "- new\n- fixed")
            self.assertEqual(rm.changelog_notes("2.2.1", Path(d)), "- old")
            self.assertIsNone(rm.changelog_notes("2.3", Path(d)))

    def test_build_sign_verify_cli(self):
        pub = ed25519.public_key(SEED)
        keys = {mf.key_id(pub): pub}
        env = {"AGENT_SIGNING_KEY": base64.b64encode(SEED).decode()}
        with mock.patch.dict(os.environ, env), \
                mock.patch("version.__version__", "2.3.0"), \
                mock.patch("updater.trusted_keys.TRUSTED_KEYS", keys):
            self.assertEqual(rm.main(["build", "--dist", str(self.dist), "--tag", "gopro-agent-v2.3.0",
                                      "--require-signature"]), 0)
            self.assertEqual(rm.main(["verify", "--dist", str(self.dist)]), 0)
            # A package altered after signing fails verification.
            (self.dist / "goproagent_2.3.0_amd64.deb").write_bytes(b"tampered")
            self.assertEqual(rm.main(["verify", "--dist", str(self.dist)]), 1)
        sums = (self.dist / "SHA256SUMS.txt").read_text()
        self.assertIn("GoProAgent-Setup-2.3.0.exe", sums)

    def test_unsigned_build_refused_when_required(self):
        with mock.patch.dict(os.environ, {"AGENT_SIGNING_KEY": ""}), mock.patch("version.__version__", "2.3.0"):
            self.assertEqual(rm.main(["build", "--dist", str(self.dist), "--tag", "gopro-agent-v2.3.0",
                                      "--require-signature"]), 1)

    def test_keygen_refuses_repo_folder(self):
        self.assertEqual(rm.main(["keygen", "--out-dir", str(ROOT / "signing")]), 1)


class InstallerVersions(unittest.TestCase):
    def test_beta_sorts_before_final(self):
        import installer
        self.assertLess(installer._version_tuple("2.3.0-beta.1"), installer._version_tuple("2.3.0"))
        self.assertGreater(installer._version_tuple("2.3.0-beta.1"), installer._version_tuple("2.2.9"))


if __name__ == "__main__":
    unittest.main()
