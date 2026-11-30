"""Installer decision logic.  Run:  python -m unittest discover -s tests -v"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path, PurePosixPath
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import installer  # noqa: E402


class Decide(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.inst = self.tmp / "installed"
        self.download = self.tmp / "Downloads" / installer.EXE_NAME
        self.download.parent.mkdir()
        self.download.write_bytes(b"exe")
        self.patches = [
            mock.patch.object(installer, "install_dir", return_value=self.inst),
            mock.patch.object(installer, "running_exe", return_value=self.download),
            mock.patch.object(installer, "__version__", "2.0.0"),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self._tmp.cleanup()

    def put_installed(self, version: str):
        self.inst.mkdir(exist_ok=True)
        (self.inst / installer.EXE_NAME).write_bytes(b"old")
        (self.inst / "version.txt").write_text(version)

    def test_fresh_machine_installs(self):
        self.assertEqual(installer.decide([]), "install")

    def test_newer_file_updates(self):
        self.put_installed("1.9.3")
        self.assertEqual(installer.decide([]), "install")

    def test_same_version_just_starts(self):
        self.put_installed("2.0.0")
        self.assertEqual(installer.decide([]), "start-installed")

    def test_older_file_does_not_downgrade(self):
        self.put_installed("2.1.0")
        self.assertEqual(installer.decide([]), "start-installed")

    def test_flags(self):
        self.put_installed("2.0.0")
        self.assertEqual(installer.decide(["--install"]), "install")
        self.assertEqual(installer.decide(["--service"]), "install")
        self.assertEqual(installer.decide(["--uninstall"]), "uninstall")


class PayloadExtraction(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.inst = self.tmp / "Programs" / "GoProAgent"
        self.patch = mock.patch.object(installer, "install_dir", return_value=self.inst)
        self.patch.start()

    def tearDown(self):
        self.patch.stop()
        self._tmp.cleanup()

    def make_payload(self, files: dict[str, bytes], name="payload.tar.gz", links=None) -> Path:
        import io
        import tarfile

        path = self.tmp / name
        with tarfile.open(path, "w:gz") as tar:
            for arcname, data in files.items():
                info = tarfile.TarInfo(arcname)
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
            for arcname, target in (links or {}).items():
                info = tarfile.TarInfo(arcname)
                info.type = tarfile.SYMTYPE
                info.linkname = target
                tar.addfile(info)
        return path

    @unittest.skipIf(os.name == "nt", "creating symlinks needs extra rights on Windows")
    def test_library_symlinks_inside_are_kept(self):
        installer._extract_payload(self.make_payload(
            {installer.EXE_NAME: b"x", "_internal/libXau.so.6.0.0": b"lib"},
            links={"_internal/libXau.so.6": "libXau.so.6.0.0"}))
        self.assertEqual((self.inst / "_internal" / "libXau.so.6").read_bytes(), b"lib")

    def test_rejects_symlink_escaping_install_dir(self):
        bad = self.make_payload({installer.EXE_NAME: b"x"}, links={"_internal/evil": "../../../etc/passwd"})
        with self.assertRaises(ValueError):
            installer._extract_payload(bad)

    def test_fresh_extract_then_update_replaces_old_files(self):
        installer._extract_payload(self.make_payload({installer.EXE_NAME: b"v1", "_internal/old.dll": b"x"}))
        self.assertEqual((self.inst / installer.EXE_NAME).read_bytes(), b"v1")
        installer._extract_payload(self.make_payload({installer.EXE_NAME: b"v2", "_internal/new.dll": b"y"}, "p2.tar.gz"))
        self.assertEqual((self.inst / installer.EXE_NAME).read_bytes(), b"v2")
        self.assertFalse((self.inst / "_internal" / "old.dll").exists())
        self.assertEqual(sorted(p.name for p in self.inst.parent.iterdir()), ["GoProAgent"])

    def test_rejects_path_traversal(self):
        bad = self.make_payload({"../evil.txt": b"x"})
        with self.assertRaises(ValueError):
            installer._extract_payload(bad)
        self.assertFalse((self.inst.parent / "evil.txt").exists())
        self.assertFalse(self.inst.exists())


class GeneratedFiles(unittest.TestCase):
    def test_desktop_entries(self):
        exe = PurePosixPath("/home/u/.local/share/goproagent/GoProAgent")
        entry = installer.desktop_entry(exe)
        self.assertIn(f'Exec="{exe}"\n', entry)
        self.assertNotIn("Autostart", entry)

    @unittest.skipIf(os.name == "nt", "Linux-specific")
    def test_linux_install_removes_old_autostart_and_service(self):
        with tempfile.TemporaryDirectory() as d:
            home = Path(d)
            (home / "Desktop").mkdir()
            env = {"HOME": str(home), "XDG_CONFIG_HOME": str(home / ".config"),
                   "XDG_DATA_HOME": str(home / ".local" / "share")}
            with mock.patch.dict(os.environ, env), mock.patch.object(Path, "home", return_value=home), \
                    mock.patch.object(installer, "_run") as run:
                paths = installer.linux_paths()
                for key in ("autostart", "service"):
                    paths[key].parent.mkdir(parents=True, exist_ok=True)
                    paths[key].write_text("old")
                exe = home / ".local" / "share" / "goproagent" / "GoProAgent"
                exe.parent.mkdir(parents=True)
                exe.write_text("x")
                msg = installer._register_linux(exe, service=False)
                self.assertFalse(paths["autostart"].exists())
                self.assertFalse(paths["service"].exists())
                self.assertTrue(paths["menu"].exists())
                self.assertTrue(paths["desktop"].exists())
                self.assertIn("click Start", msg)
                self.assertIn(["systemctl", "--user", "disable", "--now", installer.SERVICE_NAME],
                              [c.args[0] for c in run.call_args_list])

    def test_systemd_unit_runs_headless(self):
        unit = installer.systemd_unit(PurePosixPath("/opt/GoProAgent"))
        self.assertIn('ExecStart="/opt/GoProAgent" --headless', unit)
        self.assertIn("WantedBy=default.target", unit)

    def test_version_compare(self):
        self.assertGreater(installer._version_tuple("2.0.10"), installer._version_tuple("2.0.9"))
        self.assertGreater(installer._version_tuple("2.0.0"), installer._version_tuple(None))

    def test_sanitize_keeps_display_path_home(self):
        keep = {"DISPLAY": ":99", "PATH": "/usr/bin", "HOME": "/home/x"}
        with mock.patch.dict(os.environ, keep):
            installer.sanitize_process_env()
            for k, v in keep.items():
                self.assertEqual(os.environ.get(k), v)

    @unittest.skipIf(os.name == "nt", "Linux-specific")
    def test_child_env_restores_library_path(self):
        with mock.patch.dict(os.environ, {"LD_LIBRARY_PATH": "/tmp/_MEI123", "LD_LIBRARY_PATH_ORIG": "/usr/lib"}):
            env = installer.child_env()
        self.assertEqual(env["LD_LIBRARY_PATH"], "/usr/lib")
        self.assertEqual(env["PYINSTALLER_RESET_ENVIRONMENT"], "1")


if __name__ == "__main__":
    unittest.main()
