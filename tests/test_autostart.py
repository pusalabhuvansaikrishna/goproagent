"""Optional start-at-login.  Run:  python -m unittest discover -s tests -v

The Windows tests use a scratch key (HKCU\\Software\\GoProAgentTest\\...), never
the real Run key, and delete it afterwards."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import autostart  # noqa: E402


class Common(unittest.TestCase):
    def test_legacy_detection(self):
        self.assertTrue(autostart.is_legacy_entry('"C:\\x\\GoProAgent.exe" --minimized'))
        self.assertFalse(autostart.is_legacy_entry('"C:\\x\\GoProAgent.exe" --autostart --minimized'))

    def test_cli_flags(self):
        with mock.patch.object(autostart, "set_enabled") as s:
            self.assertTrue(autostart.handle_cli(["--enable-autostart"]))
            s.assert_called_with(True)
            self.assertTrue(autostart.handle_cli(["--disable-autostart"]))
            s.assert_called_with(False)
            self.assertFalse(autostart.handle_cli(["--headless"]))


@unittest.skipIf(os.name == "nt", "Linux-specific")
class Linux(unittest.TestCase):
    def test_on_off_and_startup_applications_switch(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": d}):
            self.assertFalse(autostart.is_enabled())
            autostart.set_enabled(True)
            text = autostart.linux_entry_path().read_text()
            self.assertIn("--autostart --minimized", text)
            self.assertTrue(autostart.is_enabled())
            # Ubuntu "Startup Applications" switches it off like this:
            autostart.linux_entry_path().write_text(text.replace("enabled=true", "enabled=false"))
            self.assertFalse(autostart.is_enabled())
            autostart.set_enabled(False)
            self.assertFalse(autostart.linux_entry_path().exists())


@unittest.skipUnless(os.name == "nt", "Windows-specific")
class Windows(unittest.TestCase):
    BASE = r"Software\GoProAgentTest"

    def setUp(self):
        self.patches = [
            mock.patch.object(autostart, "RUN_KEY", self.BASE + r"\Run"),
            mock.patch.object(autostart, "APPROVED_KEY", self.BASE + r"\StartupApproved"),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        import winreg

        for p in self.patches:
            p.stop()
        for sub in (r"\Run", r"\StartupApproved", ""):
            try:
                winreg.DeleteKey(winreg.HKEY_CURRENT_USER, self.BASE + sub)
            except OSError:
                pass

    def _task_manager_disable(self):
        import winreg

        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, autostart.APPROVED_KEY) as k:
            winreg.SetValueEx(k, autostart.RUN_VALUE, 0, winreg.REG_BINARY, bytes([3]) + bytes(11))

    def test_on_off(self):
        import winreg

        self.assertFalse(autostart.is_enabled())
        autostart.set_enabled(True)
        self.assertTrue(autostart.is_enabled())
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, autostart.RUN_KEY) as k:
            self.assertIn("--autostart --minimized", winreg.QueryValueEx(k, autostart.RUN_VALUE)[0])
        autostart.set_enabled(False)
        self.assertFalse(autostart.is_enabled())

    def test_task_manager_disable_is_respected_and_checkbox_overrides_it(self):
        autostart.set_enabled(True)
        self._task_manager_disable()
        self.assertFalse(autostart.is_enabled())  # checkbox shows "off", like Task Manager
        autostart.set_enabled(True)               # user ticks the box again
        self.assertTrue(autostart.is_enabled())


if __name__ == "__main__":
    unittest.main()
