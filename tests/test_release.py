"""Version handling of release.py.  Run:  python -m unittest discover -s tests -v"""

import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import release  # noqa: E402


class Versions(unittest.TestCase):
    def test_next_version_counts_up_last_number(self):
        self.assertEqual(release.next_version("2.2.0"), "2.2.1")
        self.assertEqual(release.next_version("2.2.9"), "2.2.10")

    def test_choose(self):
        with mock.patch.object(release, "current_version", return_value="2.2.0"):
            self.assertEqual(release.choose_version(None), "2.2.1")
            self.assertEqual(release.choose_version("same"), "2.2.0")
            self.assertEqual(release.choose_version("2.3.0"), "2.3.0")
            with self.assertRaises(release.ReleaseError):
                release.choose_version("2.1.9")  # older: installed copies wouldn't update
            with self.assertRaises(release.ReleaseError):
                release.choose_version("latest")


if __name__ == "__main__":
    unittest.main()
