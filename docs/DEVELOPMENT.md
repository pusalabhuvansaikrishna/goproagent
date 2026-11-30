# Development, building and releasing

Running from source, and building the Windows Setup and the Linux `.deb`. Publishing releases is in [RELEASING.md](RELEASING.md). Back to the [README](../README.md).

## Running from source (developers)

- Windows: `run.bat`
- Linux / macOS: `./run.sh` (or `./run.sh --headless`)

Any Python 3.9+ works. The first run creates `.venv` and installs the three
small dependencies.

## Tests

`python -m unittest discover -s tests` (no camera needed; fake HERO12 and
HERO8 servers are included).

## Building the Setup files

- **Windows:** `build.bat` → `dist\GoProAgent-Setup-<version>.exe`
- **Linux:** `./build-linux-portable.sh` → `dist/GoProAgent-Setup-<version>-linux-x86_64`.
  It needs Docker and runs from Linux, macOS or Windows Git Bash. It builds
  inside Debian 11, so the result runs on every distro in the table above.
  Plain `./build.sh` only runs on systems at least as new as the build
  machine.

Both download a small static ffmpeg and verify its published checksum. To use
your own instead, put `ffmpeg` / `ffmpeg.exe` next to the script, or set
`FFMPEG_BUNDLE=/path/to/ffmpeg`. Use `--no-ffmpeg` to leave it out.
Remember to raise `__version__` in `version.py` before building an update.

## Windows: the Setup program

`build.bat` builds `dist\GoProAgent-Setup-<version>.exe`, one file with
ffmpeg built in. It installs **for the current user only**, so no
administrator rights or UAC prompt are needed.

| Installed to | What |
|---|---|
| `%LOCALAPPDATA%\Programs\GoProAgent\` | the app (PyInstaller folder, ffmpeg included) |
| Start menu > **GoPro Agent**, and a desktop icon | the only shortcuts; the desktop one goes on the *real* Desktop, including OneDrive Desktops |
| Settings > Apps > **GoPro Agent** | version, size, icon, Uninstall |

- **Icon:** `packaging/windows/goproagent.ico` is used for the exe, the
  Setup, the shortcuts, the Apps list and the window. It's a placeholder:
  replace it (and `packaging/goproagent.png`, the Linux window icon) with
  your own.
- **Updates:** raise `__version__` in `version.py` and rebuild. Running a
  newer Setup closes the running agent and replaces it in place. The
  shortcuts and the Apps entry keep the same names, so nothing is
  duplicated. Running the same version again just opens the window.
- **Old versions:** installing 2.1.0 or newer removes the always-on sign-in
  entry from 2.0.0 and a stray desktop shortcut from the first 2.1.0 build.
- **USB access:** no driver is needed. In "GoPro Connect" mode the camera is
  a USB network adapter, and Windows 10/11 have the driver built in. The
  agent listens only on `localhost`, so there's no firewall prompt.
- **Start at login (optional, off by default):** the **Start when I log in**
  checkbox, or `GoProAgent.exe --enable-autostart` /
  `--disable-autostart`. It's listed in **Task Manager > Startup apps**, and
  switching it off there also unticks the checkbox. Updates keep the
  setting; uninstalling removes it.
- **SmartScreen:** unsigned downloads show "Windows protected your PC". Only
  signing the Setup with a code-signing certificate removes that.

## Linux: the .deb package

`./build-deb.sh` needs Docker and runs from Linux, macOS or Windows Git Bash.
It builds `dist/goproagent_<version>_amd64.deb` inside Debian 11 (glibc 2.31).
Set `DEB_MAINTAINER="Name <email>"` and `DEB_HOMEPAGE=https://...` to fill in
the package details. The packaging files are in `packaging/linux/`.

| Installed to | What |
|---|---|
| `/opt/goproagent/` | the app (PyInstaller folder, ffmpeg included) |
| `/usr/share/applications/goproagent.desktop` | the one Applications menu entry; no "Allow Launching" needed |
| `/usr/share/icons/hicolor/scalable/apps/goproagent.svg` | icon (`packaging/linux/goproagent.svg` is a placeholder: replace it) |
| `/usr/bin/goproagent` | terminal command, for example `goproagent --headless` |

- **Updates:** raise `__version__` in `version.py` and rebuild. Installing the
  newer `.deb` replaces the old one in place. Running copies are closed first
  so the new version gets port 8787.
- **Old per-user installs** (from the Setup file, version 2.1.0 or earlier)
  are removed automatically on install. Their menu entry had the same ID and
  would otherwise override the new one.
- **USB access:** no udev rules or extra groups are needed. In "GoPro
  Connect" mode the camera is a USB *network* adapter, which Ubuntu sets up
  by itself; the agent only talks HTTP to it.
- **Start at login (optional, off by default):** the **Start when I log in**
  checkbox in the window, or `goproagent --enable-autostart` /
  `goproagent --disable-autostart`. It writes
  `~/.config/autostart/goproagent.desktop`, which Ubuntu's **Startup
  Applications** app also lists and can switch off. It opens the window
  minimized and starts the agent. Updates keep the setting; uninstalling
  removes it.
- **Over SSH** there is no screen to show a window on. Use
  `goproagent --headless` (Ctrl+C stops it), or open the app on the machine
  itself.

## Local release build (release.bat)

> To **publish** a release on GitHub (what users and the website download),
> use `publish.bat` and the CI pipeline instead: see [RELEASING.md](RELEASING.md).
> `release.bat` builds the same files on this PC without publishing them.

Double-click **`release.bat`**. It does everything and opens the folder with
the files to share:

```
release\<version>\GoProAgent-Setup-<version>.exe   -> Windows users
release\<version>\goproagent_<version>_amd64.deb   -> Ubuntu users
release\<version>\INSTALL.txt                      -> instructions to send along
release\<version>\SHA256SUMS.txt
```

It raises the version (2.2.0 → 2.2.1), runs the tests, builds the Windows
Setup, starts Docker Desktop if needed, builds the `.deb`, and test-installs
it on a clean Ubuntu 22.04. If anything fails, nothing is collected and
`version.py` is put back. Expect about 10 minutes. It closes GoPro Agent if
it's running on this PC.

Variants (from a terminal in this folder):
- `release.bat 2.3.0`: use this exact version.
- `release.bat same`: rebuild the current version, only for files nobody
  has been given yet.
- Options: `--windows-only`, `--linux-only`, `--skip-tests`, `--no-open`.
