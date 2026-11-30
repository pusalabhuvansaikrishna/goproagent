"""Agent self-update: update checks, downloads, install hand-over, outcome
verification and rollback. Network and processes are faked.

Run:  python -m unittest discover -s tests -v
"""

import hashlib
import io
import json
import os
import sys
import tarfile
import tempfile
import threading
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import installer  # noqa: E402
from updater import apply, checker, ed25519, net, status, store  # noqa: E402
from updater import manifest as mf  # noqa: E402
from updater.controller import UpdateController, detach_update_log  # noqa: E402

SEED = bytes(range(32))
PUB = ed25519.public_key(SEED)
KEYS = {mf.key_id(PUB): PUB}
REPO = "pusalabhuvansaikrishna/goproagent"
API = "https://example.test/api"
INSTALLER = b"setup-binary-" * 1000


def make_manifest(version, **over):
    tag = f"gopro-agent-v{version}"
    base = f"https://github.com/{REPO}/releases/download/{tag}"
    sha = hashlib.sha256(INSTALLER).hexdigest()
    m = {"schema_version": 1, "agent_id": "gopro-agent", "name": "GoPro Agent", "repository": REPO,
         "version": version, "channel": "beta" if "-" in version else "stable", "tag": tag,
         "released_at": "2026-12-01T00:00:00Z", "release_notes": f"- what's new in {version}",
         "minimum_supported_version": "2.0.0", "mandatory_update": False,
         "platforms": {"windows": {"x64": {"package": f"GoProAgent-Setup-{version}.exe", "format": "windows-setup",
                                           "download_url": f"{base}/GoProAgent-Setup-{version}.exe",
                                           "sha256": sha, "size": len(INSTALLER)}},
                       "linux": {"x64": {"package": f"goproagent_{version}_amd64.deb", "format": "deb",
                                         "download_url": f"{base}/goproagent_{version}_amd64.deb",
                                         "sha256": sha, "size": len(INSTALLER)}}}}
    m.update(over)
    return m


class FakeResponse(io.BytesIO):
    def __init__(self, data: bytes, status: int = 200):
        super().__init__(data)
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


class FakeWeb:
    """Routes: url -> bytes | dict | callable(request) | int (HTTP error)."""

    def __init__(self):
        self.routes: dict = {}
        self.requests = []

    def publish(self, version, tamper=False, signer=SEED, **over):
        m = make_manifest(version, **over)
        data = json.dumps(m).encode()
        sig = mf.sign_manifest(data, signer)
        if tamper:
            data = data.replace(b"what's new", b"WHAT'S NEW")
        base = f"https://github.com/{REPO}/releases/download/{m['tag']}"
        self.routes[f"{base}/manifest.json"] = data
        self.routes[f"{base}/manifest.json.sig"] = sig
        for arches in m["platforms"].values():
            for pkg in arches.values():
                self.routes[pkg["download_url"]] = INSTALLER
        return m

    def backend(self, version, newer=True):
        base = f"https://github.com/{REPO}/releases/download/gopro-agent-v{version}"
        self.routes[f"{API}/agents/gopro-agent/update-check"] = {
            "latest_version": version, "update_available": newer,
            "manifest_url": f"{base}/manifest.json" if newer else None,
            "signature_url": f"{base}/manifest.json.sig" if newer else None}

    def github_list(self, versions):
        self.routes[f"https://api.github.com/repos/{REPO}/releases?per_page=30"] = [
            {"tag_name": f"gopro-agent-v{v}", "draft": False, "prerelease": "-" in v,
             "assets": [{"name": n, "browser_download_url":
                         f"https://github.com/{REPO}/releases/download/gopro-agent-v{v}/{n}"}
                        for n in ("manifest.json", "manifest.json.sig")]} for v in versions]

    def open(self, request, timeout=None):
        url = request.full_url
        self.requests.append(request)
        route = self.routes.get(url)
        if route is None:
            raise urllib.error.URLError("unreachable")
        if callable(route):
            return route(request)
        if isinstance(route, int):
            raise urllib.error.HTTPError(url, route, "error", {}, None)
        body = route if isinstance(route, bytes) else json.dumps(route).encode()
        return FakeResponse(body)


class Base(unittest.TestCase):
    def setUp(self):
        self.web = FakeWeb()
        patches = [mock.patch.object(net, "open_url", self.web.open),
                   mock.patch("updater.checker.TRUSTED_KEYS", KEYS)]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(detach_update_log)  # runs first: closes update.log so the folder can be deleted
        self.dir = Path(self.tmp.name)

    def check(self, installed="2.2.1", channel="stable", os_name="windows"):
        return checker.check(API, channel, installed, os_name, "x64")


class CheckerTests(Base):
    def test_update_available_via_backend(self):
        self.web.publish("2.3.0")
        self.web.backend("2.3.0")
        r = self.check()
        self.assertEqual((r.status, r.latest, r.source), (checker.AVAILABLE, "2.3.0", "backend"))
        self.assertEqual(r.package["format"], "windows-setup")
        self.assertFalse(r.mandatory)
        self.assertIn("what's new", r.release_notes)

    def test_linux_gets_deb(self):
        self.web.publish("2.3.0")
        self.web.backend("2.3.0")
        self.assertEqual(self.check(os_name="linux").package["format"], "deb")

    def test_up_to_date(self):
        self.web.backend("2.3.0", newer=False)
        r = self.check(installed="2.3.0")
        self.assertEqual((r.status, r.latest), (checker.UP_TO_DATE, "2.3.0"))

    def test_nothing_published(self):
        self.web.routes[f"{API}/agents/gopro-agent/update-check"] = {"latest_version": None, "update_available": False}
        self.assertEqual(self.check().status, checker.NO_RELEASE)

    def test_falls_back_to_github_when_backend_down(self):
        self.web.publish("2.3.0")
        self.web.publish("2.4.0-beta.1")
        self.web.github_list(["2.4.0-beta.1", "2.3.0", "2.2.1"])
        r = self.check()
        self.assertEqual((r.status, r.latest, r.source), (checker.AVAILABLE, "2.3.0", "github"))
        self.assertEqual(self.check(channel="beta").latest, "2.4.0-beta.1")

    def test_offline(self):
        r = self.check()
        self.assertEqual(r.status, checker.ERROR)
        self.assertIn("Could not check", r.error)

    def test_rate_limited_github(self):
        self.web.routes[f"https://api.github.com/repos/{REPO}/releases?per_page=30"] = 403
        self.assertEqual(self.check().status, checker.ERROR)

    def test_tampered_manifest_rejected(self):
        self.web.publish("2.3.0", tamper=True)
        self.web.backend("2.3.0")
        r = self.check()
        self.assertEqual(r.status, checker.ERROR)
        self.assertIn("failed verification", r.error)

    def test_unknown_signing_key_rejected(self):
        self.web.publish("2.3.0", signer=bytes(32))
        self.web.backend("2.3.0")
        self.assertEqual(self.check().status, checker.ERROR)

    def test_never_downgrades(self):
        self.web.publish("2.2.0")
        self.web.backend("2.2.0")  # a backend that wrongly offers an older version
        r = self.check(installed="2.2.1")
        self.assertEqual(r.status, checker.UP_TO_DATE)
        self.assertIsNone(r.package)

    def test_beta_offered_on_stable_channel_is_ignored(self):
        self.web.publish("2.4.0-beta.1")
        self.web.backend("2.4.0-beta.1")
        self.assertEqual(self.check().status, checker.ERROR)

    def test_no_installer_for_platform(self):
        self.web.publish("2.3.0")
        self.web.backend("2.3.0")
        r = checker.check(API, "stable", "2.2.1", "macos", "arm64")
        self.assertEqual(r.status, checker.NO_PACKAGE)

    def test_mandatory(self):
        self.web.publish("2.3.0", minimum_supported_version="2.3.0")
        self.web.backend("2.3.0")
        self.assertTrue(self.check(installed="2.2.1").mandatory)
        self.web.publish("2.3.1", mandatory_update=True)
        self.web.backend("2.3.1")
        self.assertTrue(self.check(installed="2.3.0").mandatory)


class DownloadTests(Base):
    URL = "https://github.com/x/releases/download/t/GoProAgent-Setup-2.3.0.exe"
    SHA = hashlib.sha256(INSTALLER).hexdigest()

    def test_download_and_verify(self):
        self.web.routes[self.URL] = INSTALLER
        seen = []
        path = net.download(self.URL, self.dir / "setup.exe", len(INSTALLER), self.SHA,
                            progress=lambda d, t: seen.append(d))
        self.assertEqual(path.read_bytes(), INSTALLER)
        self.assertEqual(seen[-1], len(INSTALLER))
        self.assertFalse((self.dir / "setup.exe.part").exists())

    def test_corrupted_download_is_deleted(self):
        self.web.routes[self.URL] = b"x" * len(INSTALLER)
        with self.assertRaises(net.IntegrityError):
            net.download(self.URL, self.dir / "setup.exe", len(INSTALLER), self.SHA)
        self.assertFalse((self.dir / "setup.exe").exists())
        self.assertFalse((self.dir / "setup.exe.part").exists())

    def test_oversized_download_rejected(self):
        self.web.routes[self.URL] = INSTALLER + b"extra"
        with self.assertRaises(net.IntegrityError):
            net.download(self.URL, self.dir / "setup.exe", len(INSTALLER), self.SHA)

    def test_resume_after_interruption(self):
        half = len(INSTALLER) // 2
        (self.dir / "setup.exe.part").write_bytes(INSTALLER[:half])

        def ranged(request):
            self.assertEqual(request.get_header("Range"), f"bytes={half}-")
            return FakeResponse(INSTALLER[half:], status=206)

        self.web.routes[self.URL] = ranged
        path = net.download(self.URL, self.dir / "setup.exe", len(INSTALLER), self.SHA)
        self.assertEqual(path.read_bytes(), INSTALLER)

    def test_interrupted_download_keeps_partial_file(self):
        def broken(request):
            class Broken(FakeResponse):
                def read(self, n=-1):
                    data = super().read(min(n, 5000))
                    if self.tell() >= 5000:
                        raise ConnectionResetError("connection lost")
                    return data
            return Broken(INSTALLER)

        self.web.routes[self.URL] = broken
        with self.assertRaises(net.NetworkError):
            net.download(self.URL, self.dir / "setup.exe", len(INSTALLER), self.SHA)
        self.assertTrue((self.dir / "setup.exe.part").exists())

    def test_cancel(self):
        self.web.routes[self.URL] = INSTALLER
        cancel = threading.Event()
        cancel.set()
        with self.assertRaises(net.Cancelled):
            net.download(self.URL, self.dir / "setup.exe", len(INSTALLER), self.SHA, cancel=cancel)

    def test_http_refused(self):
        with self.assertRaises(net.NetworkError):
            net.download("http://example.com/setup.exe", self.dir / "s.exe", 1, self.SHA)

    def test_redirect_to_http_refused(self):
        handler = net._SafeRedirects()
        req = net._request("https://github.com/x")
        with self.assertRaises(net.NetworkError):
            handler.redirect_request(req, None, 302, "Found", {}, "http://evil.example/setup.exe")


class OutcomeTests(unittest.TestCase):
    def test_success_only_if_running_version_matches(self):
        st = store.State(pending={"expected": "2.3.0", "previous": "2.2.1", "started_at": 1})
        r = store.resolve_pending(st, "2.3.0", after_update="2.3.0")
        self.assertTrue(r["ok"])
        self.assertIsNone(st.pending)
        self.assertIn("Updated to 2.3.0 (from 2.2.1)", r["message"])

    def test_installer_claims_success_but_old_version_runs(self):
        st = store.State(pending={"expected": "2.3.0", "previous": "2.2.1", "started_at": 1})
        r = store.resolve_pending(st, "2.2.1", after_update="2.3.0")
        self.assertFalse(r["ok"])
        self.assertIn("did not complete", r["message"])

    def test_crash_during_update_detected_on_next_start(self):
        st = store.State(pending={"expected": "2.3.0", "previous": "2.2.1", "started_at": 1})
        self.assertFalse(store.resolve_pending(st, "2.2.1")["ok"])

    def test_explicit_failure(self):
        st = store.State(pending={"expected": "2.3.0", "previous": "2.2.1", "started_at": 1})
        r = store.resolve_pending(st, "2.2.1", failed_message="the password prompt was cancelled.")
        self.assertFalse(r["ok"])
        self.assertIn("cancelled", r["message"])

    def test_nothing_pending(self):
        self.assertIsNone(store.resolve_pending(store.State(), "2.3.0"))

    def test_state_and_settings_roundtrip(self):
        with tempfile.TemporaryDirectory() as d:
            st = store.State(last_check=5.0, pending={"expected": "2.3.0"})
            st.save(Path(d))
            self.assertEqual(store.State.load(Path(d)).pending, {"expected": "2.3.0"})
            s = store.Settings(channel="beta", check_interval_hours=0.01)
            s.save(Path(d))
            loaded = store.Settings.load(Path(d))
            self.assertEqual(loaded.channel, "beta")
            self.assertEqual(loaded.check_interval_hours, store.MIN_INTERVAL_HOURS)
            Path(d, store.SETTINGS_FILE).write_text("{broken", encoding="utf-8")
            self.assertEqual(store.Settings.load(Path(d)).channel, "stable")

    def test_settings_reject_insecure_api_url(self):
        with tempfile.TemporaryDirectory() as d:
            Path(d, store.SETTINGS_FILE).write_text(json.dumps({"api_url": "http://evil.example"}), encoding="utf-8")
            self.assertTrue(store.Settings.load(Path(d)).api_url.startswith("https://"))


class ApplyTests(Base):
    def pkg(self, fmt="windows-setup"):
        return {"package": "GoProAgent-Setup-2.3.0.exe", "format": fmt,
                "sha256": hashlib.sha256(INSTALLER).hexdigest(), "size": len(INSTALLER)}

    def test_install_kind(self):
        self.assertIsNone(apply.install_kind(frozen=False))
        if os.name == "nt":
            exe = installer.install_dir() / "GoProAgent.exe"
            self.assertEqual(apply.install_kind(str(exe), frozen=True), "windows-setup")
            self.assertIsNone(apply.install_kind(r"C:\portable\GoProAgent.exe", frozen=True))
        else:
            self.assertEqual(apply.install_kind("/opt/goproagent/GoProAgent", frozen=True), "deb")
            self.assertIsNone(apply.install_kind("/home/u/GoProAgent/GoProAgent", frozen=True))

    def test_why_not(self):
        self.assertIn("can't update itself", apply.why_not_installable(None, self.pkg()))
        self.assertIn("needs deb", apply.why_not_installable("deb", self.pkg()))
        self.assertIsNone(apply.why_not_installable("windows-setup", self.pkg()))
        with mock.patch("shutil.which", return_value=None):
            self.assertIn("pkexec", apply.why_not_installable("deb", self.pkg("deb")))
        with mock.patch("shutil.which", return_value="/usr/bin/pkexec"), mock.patch.dict(os.environ, {}, clear=True):
            self.assertIn("terminal", apply.why_not_installable("deb", self.pkg("deb")))

    def test_launch_windows_setup(self):
        setup = self.dir / "GoProAgent-Setup-2.3.0.exe"
        setup.write_bytes(INSTALLER)
        st = store.State()
        with mock.patch("subprocess.Popen") as popen, \
                mock.patch.object(apply.subprocess, "DETACHED_PROCESS", 8, create=True), \
                mock.patch.object(apply.subprocess, "CREATE_NEW_PROCESS_GROUP", 512, create=True):
            apply.launch("windows-setup", setup, self.pkg(), "2.3.0", "2.2.1", True, st, self.dir)
        args = popen.call_args[0][0]
        self.assertEqual(args[1:], ["--update", "--install", "--quiet", "--resume-agent"])
        self.assertEqual(store.State.load(self.dir).pending["expected"], "2.3.0")

    def test_launch_deb_helper(self):
        deb = self.dir / "goproagent_2.3.0_amd64.deb"
        deb.write_bytes(INSTALLER)
        with mock.patch("subprocess.Popen") as popen:
            apply.launch("deb", deb, self.pkg("deb"), "2.3.0", "2.2.1", False, store.State(), self.dir)
        args = popen.call_args[0][0]
        self.assertEqual(args[:2], ["sh", "-c"])
        self.assertIn("pkexec /usr/bin/apt-get install -y", args[2])
        self.assertEqual(args[4:6], [str(deb), "2.3.0"])
        self.assertTrue(popen.call_args[1]["start_new_session"])

    def test_tampered_file_is_never_run(self):
        setup = self.dir / "GoProAgent-Setup-2.3.0.exe"
        setup.write_bytes(b"swapped after verification")
        with mock.patch("subprocess.Popen") as popen:
            with self.assertRaises(apply.InstallError):
                apply.launch("windows-setup", setup, self.pkg(), "2.3.0", "2.2.1", False, store.State(), self.dir)
        popen.assert_not_called()
        self.assertFalse(setup.exists())

    def test_failed_start_clears_pending(self):
        setup = self.dir / "s.exe"
        setup.write_bytes(INSTALLER)
        with mock.patch("subprocess.Popen", side_effect=OSError("denied")), \
                mock.patch.object(apply.subprocess, "DETACHED_PROCESS", 8, create=True), \
                mock.patch.object(apply.subprocess, "CREATE_NEW_PROCESS_GROUP", 512, create=True):
            with self.assertRaises(apply.InstallError):
                apply.launch("windows-setup", setup, self.pkg(), "2.3.0", "2.2.1", False, store.State(), self.dir)
        self.assertIsNone(store.State.load(self.dir).pending)


class ControllerTests(Base):
    def make(self):
        events = []
        done = threading.Event()

        def notify(ev, payload):
            events.append((ev, payload))
            if ev in ("checked", "downloaded", "error"):
                done.set()

        ctl = UpdateController(notify=notify, data_dir=self.dir, installed="2.2.1",
                               check_fn=lambda api, ch, inst: checker.check(api, ch, inst, "windows", "x64"))
        ctl.settings.api_url = API
        return ctl, events, done

    def test_check_download_install(self):
        self.web.publish("2.3.0")
        self.web.backend("2.3.0")
        ctl, events, done = self.make()
        self.assertTrue(ctl.check_now())
        self.assertTrue(done.wait(5))
        self.assertTrue(ctl.result.update_available)
        self.assertEqual(status.snapshot()["latestVersion"], "2.3.0")
        self.assertIsNotNone(store.State.load(self.dir).last_check)
        done.clear()
        self.assertTrue(ctl.download())
        self.assertTrue(done.wait(5))
        self.assertEqual(events[-1][0], "downloaded")
        ctl.kind = "windows-setup"
        with mock.patch("subprocess.Popen") as popen, \
                mock.patch.object(apply.subprocess, "DETACHED_PROCESS", 8, create=True), \
                mock.patch.object(apply.subprocess, "CREATE_NEW_PROCESS_GROUP", 512, create=True):
            ctl.install(resume_agent=False)
        popen.assert_called_once()

    def test_source_copy_cannot_self_update(self):
        self.web.publish("2.3.0")
        self.web.backend("2.3.0")
        ctl, _, done = self.make()
        ctl.kind = None
        ctl.check_now()
        done.wait(5)
        self.assertIn("can't update itself", ctl.why_not())

    def test_failed_check_does_not_raise(self):
        ctl, events, done = self.make()
        ctl._check_fn = mock.Mock(side_effect=RuntimeError("boom"))
        ctl.check_now()
        self.assertTrue(done.wait(5))
        self.assertEqual(ctl.result.status, checker.ERROR)

    def test_resolve_previous_update_cleans_downloads(self):
        ctl, _, _ = self.make()
        (self.dir / "updates" / "2.3.0").mkdir(parents=True)
        ctl.state.pending = {"expected": "2.2.1", "previous": "2.2.0"}
        outcome = ctl.resolve_previous_update("2.2.1", None)
        self.assertTrue(outcome["ok"])
        self.assertFalse((self.dir / "updates" / "2.3.0").exists())


class InstallerRollbackTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.target = Path(self.tmp.name) / "GoProAgent"
        p = mock.patch.object(installer, "install_dir", return_value=self.target)
        p.start()
        self.addCleanup(p.stop)

    def payload(self, content: bytes, name="p.tar.gz") -> Path:
        path = Path(self.tmp.name) / name
        with tarfile.open(path, "w:gz") as tar:
            info = tarfile.TarInfo(installer.EXE_NAME)
            info.size = len(content)
            tar.addfile(info, io.BytesIO(content))
        return path

    def test_failed_self_test_keeps_installed_version(self):
        installer._extract_payload(self.payload(b"v1"))

        def failing(staging):
            raise RuntimeError("the new version failed its self-test")

        with self.assertRaises(RuntimeError):
            installer._extract_payload(self.payload(b"v2", "p2.tar.gz"), verify=failing)
        self.assertEqual((self.target / installer.EXE_NAME).read_bytes(), b"v1")
        self.assertFalse(self.target.with_name("GoProAgent.new").exists())

    def test_failed_swap_restores_previous_version(self):
        installer._extract_payload(self.payload(b"v1"))
        real = installer._rename_with_retry
        calls = []

        def flaky(src, dst):
            calls.append((src, dst))
            if len(calls) == 2:  # staging -> target fails
                raise PermissionError("locked")
            return real(src, dst)

        with mock.patch.object(installer, "_rename_with_retry", flaky):
            with self.assertRaises(PermissionError):
                installer._extract_payload(self.payload(b"v2", "p2.tar.gz"))
        self.assertEqual((self.target / installer.EXE_NAME).read_bytes(), b"v1")

    def test_self_test_runs_new_exe(self):
        with mock.patch("subprocess.run") as run:
            run.return_value = mock.Mock(returncode=0, stdout=b"")
            installer.self_test(self.target)
            self.assertEqual(run.call_args[0][0][1], "--self-test")
            run.return_value = mock.Mock(returncode=1, stdout=b"ImportError: x")
            with self.assertRaisesRegex(RuntimeError, "self-test"):
                installer.self_test(self.target)


class SetupUpdateModeTests(unittest.TestCase):
    def test_update_mode(self):
        import setup_main

        with mock.patch.object(installer, "installed_version", return_value="2.2.1"), \
                mock.patch.object(setup_main, "__version__", "2.3.0"), \
                mock.patch.object(setup_main, "payload_path", return_value=Path("p.tar.gz")), \
                mock.patch.object(installer, "install", return_value="ok") as inst, \
                mock.patch.object(installer, "start_installed") as start:
            self.assertEqual(setup_main.run_update(["--update", "--resume-agent"]), 0)
        inst.assert_called_once()
        start.assert_called_once_with(["--after-update", "2.3.0", "--autostart"])

    def test_failure_reopens_old_version(self):
        import setup_main

        with mock.patch.object(installer, "installed_version", return_value="2.2.1"), \
                mock.patch.object(setup_main, "__version__", "2.3.0"), \
                mock.patch.object(setup_main, "payload_path", return_value=Path("p.tar.gz")), \
                mock.patch.object(installer, "install", side_effect=RuntimeError("self-test failed")), \
                mock.patch.object(installer, "installed_exe", return_value=Path(__file__)), \
                mock.patch.object(installer, "start_installed") as start:
            self.assertEqual(setup_main.run_update(["--update"]), 1)
        self.assertEqual(start.call_args[0][0][0], "--update-failed")

    def test_never_downgrades(self):
        import setup_main

        with mock.patch.object(installer, "installed_version", return_value="2.4.0"), \
                mock.patch.object(setup_main, "__version__", "2.3.0"), \
                mock.patch.object(installer, "install") as inst, \
                mock.patch.object(installer, "start_installed"):
            setup_main.run_update(["--update"])
        inst.assert_not_called()


class BusyAgentTests(unittest.TestCase):
    def test_update_blocker(self):
        from camera_manager import CameraManager

        mgr = CameraManager.__new__(CameraManager)
        mgr.state, mgr._pending_proxy = "idle", set()
        self.assertIsNone(mgr.update_blocker())
        mgr.state = "recording"
        self.assertIn("recording", mgr.update_blocker())
        mgr.state, mgr._pending_proxy = "idle", {("cam", "GX01.MP4")}
        self.assertIn("still being copied", mgr.update_blocker())


if __name__ == "__main__":
    unittest.main()
