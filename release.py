"""Makes the files you share, in one go:

    release\\<version>\\GoProAgent-Setup-<version>.exe     (Windows 10/11)
    release\\<version>\\goproagent_<version>_amd64.deb     (Ubuntu 20.04+, Debian 11+, Mint 20+)
    release\\<version>\\INSTALL.txt                         (instructions to send along)
    release\\<version>\\SHA256SUMS.txt

Usually started by double-clicking release.bat. Run it on Windows: the .exe
can only be built on Windows, and the .deb is built in Docker (Docker Desktop
is started automatically if it isn't running).

Version: every release needs a NEW version number, or people who already have
the agent won't get the update. By default the last number goes up by one
(2.2.0 -> 2.2.1).

    release.bat               next patch version (2.2.0 -> 2.2.1)
    release.bat 2.3.0         this exact version
    release.bat same          rebuild the current version (only for files nobody has yet)
Options:
    --windows-only / --linux-only    build just one of them
    --skip-tests                     don't run the unit tests / the Ubuntu install test
    --no-open                        don't open the folder at the end
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DIST = ROOT / "dist"
RELEASES = ROOT / "release"
VERSION_FILE = ROOT / "version.py"
GIT_BASH_CANDIDATES = [
    Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Git" / "bin" / "bash.exe",
    Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "Git" / "bin" / "bash.exe",
    Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "Git" / "bin" / "bash.exe",
]
DOCKER_DESKTOP = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Docker" / "Docker" / "Docker Desktop.exe"


class ReleaseError(Exception):
    pass


def step(msg: str) -> None:
    print(f"\n=== {msg}", flush=True)


def run(cmd: list[str], **kw) -> None:
    print("   >", " ".join(str(c) for c in cmd), flush=True)
    if subprocess.run(cmd, cwd=ROOT, **kw).returncode != 0:
        raise ReleaseError(f"failed: {' '.join(str(c) for c in cmd)}")


# ------------------------------------------------------------------ version


def current_version() -> str:
    m = re.search(r'__version__\s*=\s*"([^"]+)"', VERSION_FILE.read_text(encoding="utf-8"))
    if not m:
        raise ReleaseError("could not read __version__ from version.py")
    return m.group(1)


def next_version(v: str) -> str:
    parts = v.split(".")
    if not parts[-1].isdigit():
        raise ReleaseError(f"can't count up from version {v!r}; give one, e.g. release.bat 2.3.0")
    parts[-1] = str(int(parts[-1]) + 1)
    return ".".join(parts)


def key(v: str) -> tuple:
    return tuple(int(p) if p.isdigit() else 0 for p in v.split("."))


def choose_version(arg: str | None) -> str:
    cur = current_version()
    if arg in (None, ""):
        return next_version(cur)
    if arg == "same":
        return cur
    if not re.fullmatch(r"\d+(\.\d+){1,3}", arg):
        raise ReleaseError(f"{arg!r} is not a version number like 2.3.0")
    if key(arg) < key(cur):
        raise ReleaseError(f"{arg} is OLDER than the current {cur}; installed copies would not update")
    return arg


def write_version(v: str) -> None:
    text = VERSION_FILE.read_text(encoding="utf-8")
    VERSION_FILE.write_text(re.sub(r'__version__\s*=\s*"[^"]+"', f'__version__ = "{v}"', text), encoding="utf-8")


# -------------------------------------------------------------------- tools


def python_for_tests() -> str | None:
    for venv in (".venv-build", ".venv"):
        exe = ROOT / venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        if exe.is_file():
            return str(exe)
    return None


def git_bash() -> str:
    for c in GIT_BASH_CANDIDATES:
        if c.is_file():
            return str(c)
    found = shutil.which("bash")
    if found and "system32" not in found.lower():  # not WSL's bash.exe
        return found
    raise ReleaseError("Git Bash not found (needed for the Linux build). Install Git for Windows.")


def docker_ok() -> bool:
    try:
        r = subprocess.run(["docker", "info", "--format", "{{.ServerVersion}}"],
                           capture_output=True, text=True, timeout=30)
        return r.returncode == 0 and bool(r.stdout.strip())
    except (OSError, subprocess.SubprocessError):
        return False


def ensure_docker() -> None:
    if docker_ok():
        return
    if shutil.which("docker") is None:
        raise ReleaseError("Docker is not installed (needed for the .deb). Install Docker Desktop, "
                           "or use --windows-only.")
    if DOCKER_DESKTOP.is_file():
        print("   Starting Docker Desktop ...", flush=True)
        subprocess.Popen([str(DOCKER_DESKTOP)])
    for _ in range(60):  # up to ~5 minutes
        time.sleep(5)
        if docker_ok():
            return
    raise ReleaseError("Docker did not start. Open Docker Desktop, wait until it says 'running', try again.")


# ------------------------------------------------------------------- builds


def build_windows(version: str) -> Path:
    step("Building the Windows Setup (.exe)")
    print("   Note: this closes GoPro Agent if it's running on this PC.")
    run(["cmd", "/c", str(ROOT / "build.bat"), "x", "nopause"])
    out = DIST / f"GoProAgent-Setup-{version}.exe"
    if not out.is_file():
        raise ReleaseError(f"build finished but {out.name} is missing")
    return out


def build_linux(version: str, test: bool) -> Path:
    step("Building the Ubuntu package (.deb) in Docker")
    ensure_docker()
    bash = git_bash()
    run([bash, str(ROOT / "build-deb.sh")])
    out = DIST / f"goproagent_{version}_amd64.deb"
    if not out.is_file():
        raise ReleaseError(f"build finished but {out.name} is missing")
    if test:
        step("Testing the .deb on a clean Ubuntu 22.04 (install, open, upgrade, uninstall)")
        env = dict(os.environ, MSYS_NO_PATHCONV="1")
        r = subprocess.run(
            ["docker", "run", "--rm", "-v", f"{DIST}:/dist:ro", "-v", f"{ROOT / 'packaging' / 'linux'}:/t:ro",
             "ubuntu:22.04", "bash", "-c", f"sed 's/\\r$//' /t/test-deb.sh > /e2e.sh && bash /e2e.sh /dist/{out.name}"],
            cwd=ROOT, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace")
        lines = [l for l in r.stdout.splitlines() if l.startswith(("PASS", "FAIL"))]
        fails = [l for l in lines if l.startswith("FAIL")]
        print(f"   {len(lines) - len(fails)} passed, {len(fails)} failed")
        for l in fails:
            print("   " + l)
        if fails or not lines:
            if not lines:
                print(r.stdout[-2000:], r.stderr[-2000:])
            raise ReleaseError("the Ubuntu install test failed (see above)")
    return out


# ------------------------------------------------------------------ package


INSTALL_TXT = """GoPro Agent {v}
====================

WINDOWS 10 / 11  ->  GoProAgent-Setup-{v}.exe
  1. Double-click the file.
     If Windows says "Windows protected your PC": click "More info", then "Run anyway".
  2. The GoPro Agent window opens. Click Start.
     Next time: open "GoPro Agent" from the Start menu or the desktop.
  Update: run the newer Setup file the same way.
  Uninstall: Settings > Apps > Installed apps > GoPro Agent > Uninstall.

UBUNTU 20.04 or newer (also Debian, Linux Mint)  ->  goproagent_{v}_amd64.deb
  1. Double-click the file in your Downloads folder.
     The Software app opens: click Install and type your password.
  2. Open the Applications menu, search for "GoPro Agent", open it and click Start.
  If double-clicking opens a different program: right-click the file >
  Open With Other Application > Software Install.
  Update: install the newer .deb the same way.
  Uninstall: Software app > Installed > GoPro Agent > Remove.

Both: tick "Start when I log in" in the window if you want it to start by
itself. Recordings are kept when you update or uninstall.

Camera: on the GoPro (HERO8 Black or newer) set Preferences > Connections >
USB Connection to "GoPro Connect", then plug it in with a USB cable.
"""


def collect(version: str, files: list[Path]) -> Path:
    step("Collecting the files to share")
    folder = RELEASES / version
    folder.mkdir(parents=True, exist_ok=True)
    sums = []
    for f in files:
        shutil.copy2(f, folder / f.name)
        sums.append(f"{hashlib.sha256(f.read_bytes()).hexdigest()}  {f.name}")
    (folder / "SHA256SUMS.txt").write_text("\n".join(sums) + "\n", encoding="utf-8")
    (folder / "INSTALL.txt").write_text(INSTALL_TXT.format(v=version), encoding="utf-8")
    # dist\ keeps only this version's files, so an old one can't be sent by mistake.
    for old in list(DIST.glob("GoProAgent-Setup-*")) + list(DIST.glob("goproagent_*_amd64.deb")):
        if version not in old.name:
            old.unlink(missing_ok=True)
    return folder


def main(argv: list[str]) -> int:
    opts = {a for a in argv if a.startswith("--")}
    args = [a for a in argv if not a.startswith("--")]
    unknown = opts - {"--windows-only", "--linux-only", "--skip-tests", "--no-open"}
    if unknown or len(args) > 1:
        print(__doc__)
        return 2
    want_win = "--linux-only" not in opts
    want_linux = "--windows-only" not in opts
    test = "--skip-tests" not in opts
    if want_win and os.name != "nt":
        print("The Windows .exe can only be built on Windows; building the .deb only.")
        want_win = False

    old = current_version()
    try:
        version = choose_version(args[0] if args else None)
        step(f"GoPro Agent release {version}" + (f"  (was {old})" if version != old else "  (same version)"))
        write_version(version)

        if test:
            py = python_for_tests()
            if py:
                step("Running the unit tests")
                run([py, "-m", "unittest", "discover", "-s", "tests"])
            else:
                print("   (no virtualenv yet: unit tests skipped this time)")

        files = []
        if want_win:
            files.append(build_windows(version))
        if want_linux:
            files.append(build_linux(version, test))
        folder = collect(version, files)
    except (ReleaseError, KeyboardInterrupt) as exc:
        if current_version() != old:
            write_version(old)  # don't leave a version number that was never released
        print(f"\nRELEASE FAILED: {exc or 'stopped'}\nversion.py is back at {old}.")
        return 1

    step("Done")
    print(f"   Share the files in:  {folder}")
    for f in sorted(folder.iterdir()):
        print(f"     {f.name:<42} {f.stat().st_size / 2 ** 20:6.1f} MB")
    if "--no-open" not in opts and os.name == "nt":
        os.startfile(folder)  # type: ignore[attr-defined]
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
