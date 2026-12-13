"""Builds the ONE file you send to people:

    dist/GoProAgent-Setup-<version>.exe               (Windows 10/11, 64-bit)
    dist/GoProAgent-Setup-<version>-linux-x86_64      (Linux, glibc 2.31+ when
                                                      built with build-linux-portable.sh)

Usually run through build.bat / build.sh / build-linux-portable.sh, which
prepare the build virtualenv first. Steps:
  1. ffmpeg: use ffmpeg(.exe) placed next to this script (or in ffmpeg/ or
     ffmpeg/bin/, or the FFMPEG_BUNDLE env var); otherwise download a small
     static build and check its published checksum. --no-ffmpeg skips it.
  2. Build the agent app folder (PyInstaller --onedir: fast start, no
     unpacking on every launch) into dist/GoProAgent/.
  3. Pack that folder into the one-file Setup program (setup_main.py).

Options:  --debug      Windows: keep console windows (troubleshooting)
          --no-ffmpeg  don't bundle ffmpeg
          --app-only   only build dist/GoProAgent/ (used by build-deb.sh)
"""

from __future__ import annotations

import hashlib
import io
import os
import platform
import shutil
import subprocess
import sys
import tarfile
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DIST = ROOT / "dist"
BUILD = ROOT / "build"
CACHE = BUILD / "ffmpeg-cache"
ICON_ICO = ROOT / "packaging" / "windows" / "goproagent.ico"
ICON_PNG = ROOT / "packaging" / "goproagent.png"
IS_WINDOWS = os.name == "nt"
EXE = ".exe" if IS_WINDOWS else ""

sys.path.insert(0, str(ROOT))
from version import __version__  # noqa: E402

# Static ffmpeg builds (no system libraries needed). "essentials" keeps the
# Setup small; the agent only needs H.264/HEVC/AAC/MJPEG/MP4/MPEG-TS.
FFMPEG_DOWNLOADS = {
    "windows": ("https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip", ".sha256"),
    "linux-x86_64": ("https://johnvansickle.com/ffmpeg/releases/ffmpeg-release-amd64-static.tar.xz", ".md5"),
}

APP_HIDDEN_IMPORTS = [
    "agent_server", "camera_manager", "gopro_drivers", "cors", "agent_settings",
    "media_validation", "retention", "uploader", "installer", "version", "camera_test_window", "autostart",
    "agent_info", "updater.controller", "updater.checker", "updater.apply", "updater.net", "updater.store",
    "updater.status", "updater.manifest", "updater.ed25519", "updater.trusted_keys", "updater.versioning",
    "updater.platform_info",
    "PIL._tkinter_finder",
]


def log(msg: str) -> None:
    print(f"[build] {msg}", flush=True)


def platform_tag() -> str:
    if IS_WINDOWS:
        return "windows"
    return f"{platform.system().lower()}-{platform.machine().lower()}"


# ------------------------------------------------------------------ ffmpeg


def local_ffmpeg() -> Path | None:
    env = os.environ.get("FFMPEG_BUNDLE")
    if env:
        return Path(env)
    for c in (f"ffmpeg{EXE}", f"ffmpeg/ffmpeg{EXE}", f"ffmpeg/bin/ffmpeg{EXE}"):
        if (ROOT / c).is_file():
            return ROOT / c
    return None


def _fetch(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "goproagent-build"})
    with urllib.request.urlopen(req, timeout=300) as r:
        return r.read()


def download_ffmpeg() -> Path | None:
    tag = platform_tag()
    if tag not in FFMPEG_DOWNLOADS:
        log(f"No ffmpeg download known for {tag} -- place an ffmpeg binary next to build_dist.py")
        return None
    url, hash_ext = FFMPEG_DOWNLOADS[tag]
    out = CACHE / tag / f"ffmpeg{EXE}"
    if out.is_file():
        log(f"Using cached ffmpeg {out}")
        return out
    log(f"Downloading ffmpeg: {url}")
    try:
        data = _fetch(url)
        expected = _fetch(url + hash_ext).decode().split()[0].strip().lower()
    except Exception as exc:  # noqa: BLE001
        log(f"WARNING: ffmpeg download failed ({exc}) -- building without it")
        return None
    algo = hashlib.sha256 if hash_ext == ".sha256" else hashlib.md5
    actual = algo(data).hexdigest()
    if actual != expected:
        log(f"WARNING: ffmpeg checksum mismatch ({actual} != {expected}) -- NOT bundling it")
        return None
    log(f"ffmpeg checksum OK ({hash_ext[1:]})")
    out.parent.mkdir(parents=True, exist_ok=True)
    want = f"ffmpeg{EXE}"
    if url.endswith(".zip"):
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            name = next(n for n in z.namelist() if n.endswith(f"/bin/{want}"))
            out.write_bytes(z.read(name))
    else:
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:xz") as t:
            member = next(m for m in t.getmembers() if m.isfile() and m.name.endswith(f"/{want}"))
            out.write_bytes(t.extractfile(member).read())
        out.chmod(0o755)
    return out


def get_ffmpeg() -> Path | None:
    p = local_ffmpeg()
    if p:
        size = p.stat().st_size / 2 ** 20
        log(f"Using ffmpeg next to the build script: {p} ({size:.0f} MB)")
        if size > 150:
            log("NOTE: that's a large 'full' ffmpeg build; an 'essentials'/static build keeps Setup much smaller")
        return p
    return download_ffmpeg()


# ----------------------------------------------------------------- builds


def pyinstaller(args: list[str]) -> None:
    cmd = [sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean",
           "--distpath", str(DIST), "--workpath", str(BUILD / "pyinstaller"), "--specpath", str(BUILD), *args]
    log(" ".join(cmd[:6]) + " ...")
    subprocess.run(cmd, check=True, cwd=ROOT)


def build_app(debug: bool) -> Path:
    app = DIST / "GoProAgent"
    shutil.rmtree(app, ignore_errors=True)
    args = ["--name", "GoProAgent", "--onedir", "--paths", str(ROOT), "--collect-submodules", "zeroconf"]
    for mod in APP_HIDDEN_IMPORTS:
        args += ["--hidden-import", mod]
    # Window icon files (launcher.py loads them from the bundle).
    for icon in (ICON_PNG, ICON_ICO):
        if icon.is_file():
            args += ["--add-data", f"{icon}{os.pathsep}."]
    if IS_WINDOWS:
        args.append("--console" if debug else "--windowed")
        if ICON_ICO.is_file():
            args += ["--icon", str(ICON_ICO)]  # exe, shortcuts, Apps list, taskbar
    pyinstaller([*args, str(ROOT / "launcher.py")])
    return app


def make_payload(app: Path) -> Path:
    payload = BUILD / "payload.tar.gz"
    payload.parent.mkdir(parents=True, exist_ok=True)
    with tarfile.open(payload, "w:gz", compresslevel=6) as tar:
        for p in sorted(app.rglob("*")):
            if p.is_file():
                tar.add(p, arcname=p.relative_to(app).as_posix(), recursive=False)
    log(f"Payload {payload.stat().st_size / 2 ** 20:.0f} MB")
    return payload


def build_setup(payload: Path, debug: bool) -> Path:
    name = f"GoProAgent-Setup-{__version__}" + ("" if IS_WINDOWS else f"-{platform_tag()}")
    args = ["--name", name, "--onefile", "--paths", str(ROOT),
            "--hidden-import", "installer", "--hidden-import", "version", "--hidden-import", "autostart",
            "--hidden-import", "updater.versioning",
            "--add-data", f"{payload}{os.pathsep}."]
    if IS_WINDOWS:
        args.append("--console" if debug else "--windowed")
        if ICON_ICO.is_file():
            args += ["--icon", str(ICON_ICO)]
    pyinstaller([*args, str(ROOT / "setup_main.py")])
    out = DIST / (name + EXE)
    if not IS_WINDOWS:
        out.chmod(0o755)
    return out


def main() -> int:
    debug = "--debug" in sys.argv
    ffmpeg = None if "--no-ffmpeg" in sys.argv else get_ffmpeg()

    app = build_app(debug)
    if ffmpeg:
        shutil.copy2(ffmpeg, app / f"ffmpeg{EXE}")
        log("Bundled ffmpeg")
    else:
        log("NOTE: no ffmpeg bundled -- live preview and browser-friendly copies need ffmpeg on the target PC")
    (app / "version.txt").write_text(__version__, encoding="utf-8")
    if "--app-only" in sys.argv:  # build-deb.sh packs the folder itself
        log(f"App folder ready: {app}")
        return 0

    setup = build_setup(make_payload(app), debug)
    log("")
    log(f"SEND THIS ONE FILE:  {setup}  ({setup.stat().st_size / 2 ** 20:.0f} MB)")
    log("The person double-clicks it (Linux: chmod +x first); it installs for that user,")
    log("adds Start menu / desktop shortcuts and opens the agent window (click Start). No autostart.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
