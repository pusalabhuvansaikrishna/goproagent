"""Release pipeline checks (tools/ci_release.py) and publish.bat's version
logic (tools/tag_release.py).  Run:  python -m unittest discover -s tests -v"""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools import ci_release, tag_release  # noqa: E402
from tools.ci_release import CheckFailed, release_info  # noqa: E402

NOTES = "- notes"


class ReleaseInfo(unittest.TestCase):
    def test_first_stable_release(self):
        info = release_info("2.3.0", "push", "gopro-agent-v2.3.0", [], NOTES)
        self.assertEqual(info, {"version": "2.3.0", "tag": "gopro-agent-v2.3.0",
                                "prerelease": "false", "make_latest": "true"})

    def test_manual_run_ignores_ref_name(self):
        info = release_info("2.3.0", "workflow_dispatch", "main", ["gopro-agent-v2.2.1"], NOTES)
        self.assertEqual(info["tag"], "gopro-agent-v2.3.0")

    def test_tag_must_match_version_py(self):
        with self.assertRaisesRegex(CheckFailed, "does not match"):
            release_info("2.3.0", "push", "gopro-agent-v2.3.1", [], NOTES)

    def test_existing_release_is_never_replaced(self):
        with self.assertRaisesRegex(CheckFailed, "already has a GitHub Release"):
            release_info("2.3.0", "push", "gopro-agent-v2.3.0", ["gopro-agent-v2.3.0"], NOTES)

    def test_must_be_newer_than_published(self):
        with self.assertRaisesRegex(CheckFailed, "not newer"):
            release_info("2.3.0", "workflow_dispatch", "main", ["gopro-agent-v2.4.0"], NOTES)
        with self.assertRaisesRegex(CheckFailed, "not newer"):
            release_info("2.3.0-beta.1", "workflow_dispatch", "main", ["gopro-agent-v2.3.0"], None)

    def test_other_agents_tags_are_ignored(self):
        info = release_info("2.3.0", "workflow_dispatch", "main", ["document-agent-v9.0.0"], NOTES)
        self.assertEqual(info["make_latest"], "true")

    def test_stable_needs_changelog_beta_does_not(self):
        with self.assertRaisesRegex(CheckFailed, "CHANGELOG"):
            release_info("2.3.0", "push", "gopro-agent-v2.3.0", [], None)
        info = release_info("2.4.0-beta.1", "push", "gopro-agent-v2.4.0-beta.1", ["gopro-agent-v2.3.0"], None)
        self.assertEqual((info["prerelease"], info["make_latest"]), ("true", "false"))

    def test_test_build_warns_instead_of_failing(self):
        # Manual run with "publish" unticked: nothing is published, so release-only rules don't block it.
        info = release_info("2.2.1", "workflow_dispatch", "main", ["gopro-agent-v2.2.1"], None, test_build=True)
        self.assertEqual(info["version"], "2.2.1")
        # ...but a tag push (always publishes) still enforces them.
        with self.assertRaises(CheckFailed):
            release_info("2.2.1", "push", "gopro-agent-v2.2.1", [], None, test_build=False)

    def test_cli_test_build_prints_outputs(self):
        import contextlib
        import io

        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            rc = ci_release.main(["info", "--event", "workflow_dispatch", "--ref-name", "main", "--test-build"])
        self.assertEqual(rc, 0)
        self.assertRegex(out.getvalue(), r"(?m)^version=\d")

    def test_final_after_beta(self):
        info = release_info("2.4.0", "push", "gopro-agent-v2.4.0",
                            ["gopro-agent-v2.3.0", "gopro-agent-v2.4.0-beta.2"], NOTES)
        self.assertEqual(info["make_latest"], "true")


class Notes(unittest.TestCase):
    def manifest(self, **over):
        m = {"version": "2.3.0", "tag": "gopro-agent-v2.3.0", "repository": "o/r", "release_notes": "- Faster",
             "minimum_supported_version": "2.0.0", "mandatory_update": False,
             "platforms": {"windows": {"x64": {"package": "GoProAgent-Setup-2.3.0.exe", "sha256": "a" * 64,
                                               "download_url": "https://github.com/o/r/releases/download/x/w.exe"}},
                           "linux": {"x64": {"package": "goproagent_2.3.0_amd64.deb", "sha256": "b" * 64,
                                             "download_url": "https://github.com/o/r/releases/download/x/l.deb"}}}}
        m.update(over)
        return m

    def test_notes(self):
        text = ci_release.release_notes(self.manifest())
        self.assertTrue(text.startswith("- Faster"))
        self.assertIn("Windows 10/11", text)
        self.assertIn(f"{'b' * 64}  goproagent_2.3.0_amd64.deb", text)
        self.assertIn("older than 2.0.0 must update", text)
        self.assertLess(text.index("Windows"), text.index("Ubuntu"))

    def test_mandatory_banner(self):
        self.assertTrue(ci_release.release_notes(self.manifest(mandatory_update=True)).startswith("> **Required update."))


class PublishVersion(unittest.TestCase):
    def test_choose(self):
        self.assertEqual(tag_release.choose_version(None, "2.2.1"), "2.2.2")
        self.assertEqual(tag_release.choose_version("2.3.0", "2.2.1"), "2.3.0")
        self.assertEqual(tag_release.choose_version("2.3.0-beta.1", "2.2.1"), "2.3.0-beta.1")
        self.assertEqual(tag_release.choose_version("2.3.0", "2.3.0-beta.2"), "2.3.0")
        self.assertEqual(tag_release.choose_version("2.2.1", "2.2.1"), "2.2.1")  # tag the current version
        for bad in ("2.2.0", "2.2.1-beta.1", "latest"):
            with self.assertRaises(tag_release.PublishError, msg=bad):
                tag_release.choose_version(bad, "2.2.1")
        with self.assertRaises(tag_release.PublishError):
            tag_release.choose_version(None, "2.3.0-beta.1")


if __name__ == "__main__":
    unittest.main()
