# GoPro Agent

**GoPro Agent** is a small desktop app that lets a web app control GoPro
cameras plugged into the computer by USB. It was built for recording
sign-language sessions with several cameras at once: the website starts and
stops recording on every camera together, shows a live preview, and gets the
finished clips back. No browser can do that over USB on its own.

It runs on **Windows 10/11** and **Linux** (Ubuntu, Debian, Mint, Fedora, …),
installs with one file, and needs no Python, drivers or other software.

```
 Browser (web app)  ──HTTP / WebSocket──▶  GoPro Agent  ──USB network──▶  GoPro cameras
 https://…                                 localhost:8787                 HERO8 Black or newer
```

## Features

- **Multi-camera recording:** start and stop every connected camera together, with each recording grouped into a "take".
- **Live preview:** an MJPEG stream of one camera in the browser.
- **Clip handling:** clips are copied off the cameras and checked for empty or cut-off files, and the agent makes a browser-friendly H.264 copy for instant playback.
- **Camera status:** battery, charging and free space on each camera, and photo capture.
- **Finds cameras by itself** over mDNS and a scan of the GoPro USB network. It picks the right protocol per camera (Open GoPro API or the older gpControl API).
- **Protects the disk:** warns when space runs low, refuses to start a recording that wouldn't fit, and deletes local copies only after the website confirms they were uploaded.
- **Desktop window:** Start and Stop buttons, a live log, a "Test camera" preview, and an optional "Start when I log in" setting. On servers it can run headless (`--headless`).
- **Updates itself:** checks for new versions, shows what's new, and installs signed, verified updates with one click (**Update Now**). It never interrupts a recording.
- **Safe by default:** it listens only on `localhost` and answers only the web app's own address. Every other website gets `403` (see [CORS](docs/API.md#which-websites-can-use-the-agent-cors)).

## Supported cameras

| Camera | Works? |
|---|---|
| HERO13 / HERO12 / HERO11 Black (and Mini), HERO10, HERO9 | ✅ Open GoPro API |
| HERO8 Black | ✅ gpControl API |
| HERO7 and older | ❌ these cameras can't be controlled over USB |

On the camera, set **Preferences › Connections › USB Connection** to **GoPro Connect**.

## Install

Download the file for your computer from the website's **Agents** page or
from the **[latest GitHub Release](https://github.com/pusalabhuvansaikrishna/goproagent/releases/latest)**:

| Your computer | File | How |
|---|---|---|
| Windows 10/11 (64-bit) | `GoProAgent-Setup-<version>.exe` | Double-click it. No admin rights are needed. If SmartScreen says "Windows protected your PC", click **More info › Run anyway**. |
| Ubuntu 20.04+, Debian 11+, Mint 20+ (64-bit) | `goproagent_<version>_amd64.deb` | Double-click it and click **Install** (or `sudo apt install ./goproagent_*_amd64.deb`). |
| Other Linux x86_64 | `GoProAgent-Setup-<version>-linux-x86_64` | `chmod +x` it, then run it. |

Then open **GoPro Agent** from the Start menu or the Applications menu and click
**Start**. Your recordings are kept in `~/.signlanguage-agent/` and are never
deleted by updating or uninstalling.

The full guide, including updating, uninstalling and start at login, is in [docs/INSTALL.md](docs/INSTALL.md).

## Releases and updates

Releases are built, tested, signed and published automatically by
[GitHub Actions](.github/workflows/release.yml) on **GitHub Releases**, with
tags like `gopro-agent-v2.3.0`. Betas (`gopro-agent-v2.4.0-beta.1`) are marked as
pre-releases. Each release contains:

| Asset | Purpose |
|---|---|
| `GoProAgent-Setup-<version>.exe` | Windows installer |
| `goproagent_<version>_amd64.deb` | Ubuntu/Debian package |
| `manifest.json` | Version, release notes, minimum supported version, and the download URL and **SHA-256** of every installer |
| `manifest.json.sig` | **Ed25519 signature** of the manifest |
| `SHA256SUMS.txt` | Checksums, for checking a download by hand |

The website reads these releases through its backend to show the agent
catalogue and to answer update checks. Installed agents check for updates by
themselves, and **Update Now** in the window installs them
([how updates work](docs/UPDATES.md)). Before installing, the agent checks the manifest's signature against the public key built into it
([`updater/trusted_keys.py`](updater/trusted_keys.py)), then the
installer's SHA-256, so a modified or corrupted download is never run. The
release notes come from [CHANGELOG.md](CHANGELOG.md).

To check a download by hand:

```bash
sha256sum -c SHA256SUMS.txt --ignore-missing      # Linux
certutil -hashfile GoProAgent-Setup-2.3.0.exe SHA256   # Windows, then compare
```

## For developers

```bash
# Run from source (Python 3.9+; creates .venv and installs three small packages)
run.bat                     # Windows
./run.sh [--headless]       # Linux / macOS

# Tests (no camera needed: fake HERO12 and HERO8 cameras are included)
python -m unittest discover -s tests

# Build installers
build.bat                   # Windows Setup  -> dist\GoProAgent-Setup-<version>.exe
./build-deb.sh              # Ubuntu package -> dist/goproagent_<version>_amd64.deb (needs Docker)
release.bat                 # local build of both into release\<version>\ (nothing published)

# Publish a release on GitHub (CI builds, tests, signs and publishes it)
publish.bat [2.4.0 | 2.4.0-beta.1]
```

The version is set in one place, [`version.py`](version.py). Building,
packaging are covered in [docs/DEVELOPMENT.md](docs/DEVELOPMENT.md), publishing
releases in [docs/RELEASING.md](docs/RELEASING.md).

### Project layout

| Path | What it is |
|---|---|
| `agent_server.py` | HTTP + WebSocket server (aiohttp) on port 8787: the [API](docs/API.md) |
| `camera_manager.py` | Discovery, recording, downloads, previews, disk checks |
| `gopro_drivers.py` | Camera protocols: Open GoPro API and the older gpControl API |
| `cors.py` | Which websites may call the agent; DNS-rebinding protection |
| `retention.py`, `agent_settings.py` | Disk thresholds and cleanup of uploaded clips |
| `uploader.py` | Resumable background upload of original clips to the backend |
| `media_validation.py` | Checks for empty or cut-off clips |
| `launcher.py`, `camera_test_window.py` | Desktop window (Tk) and the "Test camera" preview |
| `installer.py`, `setup_main.py`, `autostart.py` | Per-user installer, uninstaller, start at login |
| `updater/` | Self-update: checks, signed-manifest verification, resumable verified downloads, install hand-over |
| `tools/release_manifest.py` | Builds, signs and verifies the release manifest |
| `.github/workflows/release.yml`, `publish.bat`, `tools/ci_release.py`, `tools/tag_release.py` | Release pipeline: tag, build, test, sign, publish |
| `build_dist.py`, `build*.sh`, `build.bat`, `release.py`, `packaging/` | Builds, the `.deb` package, icons |
| `agent_info.py`, `release.json`, `CHANGELOG.md` | Agent identity, release settings, release notes |
| `tests/` | Unit and integration tests |

## Documentation

- [Installing, updating and uninstalling](docs/INSTALL.md)
- [Updates (Update Now, how updates are verified)](docs/UPDATES.md)
- [Agent API (HTTP and WebSocket)](docs/API.md)
- [Development and building](docs/DEVELOPMENT.md)
- [Publishing releases (CI pipeline, signing keys)](docs/RELEASING.md)
- [Troubleshooting](docs/TROUBLESHOOTING.md)
- [Changelog](CHANGELOG.md)

## Troubleshooting in short

- **Camera not found:** set USB Connection to **GoPro Connect** on the camera, then unplug and replug the cable.
- **"Could not listen on port 8787":** another copy of the agent is already running.
- **Is it running?** Open <http://localhost:8787/health>.
- **Logs:** `~/.signlanguage-agent/agent.log` (Windows: `C:\Users\<you>\.signlanguage-agent\agent.log`).

More help is in [docs/TROUBLESHOOTING.md](docs/TROUBLESHOOTING.md).

## Security

- The agent listens only on `localhost`, checks the `Origin` and `Host` headers, and never needs to be reachable from the network.
- Updates are trusted only if the manifest has a valid Ed25519 signature and every installer matches its SHA-256. The private signing key is kept in a GitHub Actions secret and is never stored in this repository.
- To report a security problem, please contact the maintainer privately instead of opening a public issue.
