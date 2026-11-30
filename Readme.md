# GoPro Agent

Controls GoPro cameras over USB for the sign-language web app. It listens on
`http://localhost:8787`.

## Give it to someone: send ONE file

| Their computer | Send them | They do |
|---|---|---|
| Windows 10/11 (64-bit) | `GoProAgent-Setup-<version>.exe` | double-click it |
| **Ubuntu 20.04+ / Debian 11+ / Mint 20+** (64-bit) | `goproagent_<version>_amd64.deb` | double-click it, click **Install** (see [Linux: the .deb package](#linux-the-deb-package)) |
| Other Linux x86_64 (Fedora 32+, RHEL/Rocky 9+) | `GoProAgent-Setup-<version>-linux-x86_64` | `chmod +x GoProAgent-Setup-*` then `./GoProAgent-Setup-*` |

## Making a release (after you change something)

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

## Which websites can use the agent

The agent only answers web pages from the addresses in `PRODUCTION_ORIGINS`
in `cors.py` (plus `http://localhost:*` for development). Anything else gets
403 "Origin not allowed". The list is built into the Setup files, so after
changing it make a new release and update every recording PC.

| Web app address | Allowed |
|---|---|
| `https://drishti.iiit.ac.in` and any `https://<name>.drishti.iiit.ac.in` | yes (public site behind the reverse proxy) |
| `http://10.2.218.74`, `http://10.2.218.74:3000` | yes (old local-network address) |
| `http://localhost:<any port>`, `http://127.0.0.1:<any port>` | yes (development) |

To allow another address on one PC without a new build, set the environment
variable `GOPRO_AGENT_CORS_ORIGINS` (comma-separated, `*` wildcards allowed).
`tests/test_cors.py` checks the list.

**Browser on the recording PC (HTTPS site):** use Chrome or Edge. The site
calls the agent at `http://localhost:8787`, which browsers allow from an
HTTPS page because `localhost` counts as secure. The first time, Chrome/Edge
ask whether the site may "access other apps and services on this device":
click **Allow** (IT can pre-approve it with the `LocalNetworkAccessAllowedForUrls`
policy). If that was blocked, the recording screen shows the agent as
disconnected: allow it again from the padlock icon > Site settings.

## For users: installing on Windows

1. Download **`GoProAgent-Setup-<version>.exe`**.
2. Double-click it. If Windows says **"Windows protected your PC"**, click
   **More info**, then **Run anyway**. No administrator password is needed.
3. The GoPro Agent window opens. Click **Start**. Next time, open **GoPro
   Agent** from the Start menu or the desktop icon.

To keep it in the taskbar: while it's open, right-click its taskbar icon and
choose **Pin to taskbar**. To have it start by itself when you sign in, tick
**Start when I log in** in its window.

**Updating:** download the newer Setup and double-click it. It closes and
replaces the old version.
**Uninstalling:** **Settings > Apps > Installed apps**, find GoPro Agent,
click **...** and choose **Uninstall**. Your recordings are kept.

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

## For users: installing on Ubuntu

1. Download **`goproagent_<version>_amd64.deb`**.
2. Open your **Downloads** folder and double-click the file. The **Software**
   app opens. Click **Install** and type your password.
3. Open the **Applications** menu (the grid button at the bottom of the
   dock), search for **GoPro Agent** and click it. Click **Start** in the
   window.

To keep it in the dock: while it's open, right-click its dock icon and choose
**Add to Favorites**. To have it start by itself when you log in, tick
**Start when I log in** in its window.

**Updating:** download the newer `.deb` and install it the same way. It
replaces the old version.
**Uninstalling:** open **Software**, go to the **Installed** tab, find
GoPro Agent and click **Remove**. Your recordings are kept.

If double-clicking the file opens a different program (for example Archive
Manager), right-click the file and choose **Open With Other Application >
Software Install**. As a last resort, open a terminal in Downloads and run
`sudo apt install ./goproagent_*_amd64.deb`.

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

## Setup files (Windows, and Linux without the .deb)

Setup installs the agent **for that user**. It needs no admin rights, no
Python and no separate ffmpeg, because ffmpeg is built in. Setup then:
- adds shortcuts:
  - Windows: Start menu and desktop, plus an entry in Settings > Apps for
    uninstalling;
  - Linux: the applications menu and the desktop (`~/.local/bin/goproagent`
    also works from a terminal);
- opens the **GoPro Agent window** with the agent **stopped**.

The agent does **not** start by itself when the computer boots or the user
logs in. To use it, open "GoPro Agent" and click **Start**; click **Stop**
(or close the window) to stop it. Installing 2.1.0 or newer over an older
version removes the old start-at-login entry and the Linux background
service.

Headless Linux servers can opt in with `--service`, which installs a systemd
user service that runs without a window **and starts at boot**.

**Updating:** send a Setup with a higher version (`version.py`) and they run
it the same way. The old copy is stopped and replaced. Running a Setup of the
same version just starts the agent.

**Uninstall:**
- Windows: Settings > Apps > GoPro Agent.
- Linux: `~/.local/bin/goproagent --uninstall`.

Recordings in `~/.signlanguage-agent` are never deleted by install, update or
uninstall.

**Setup options:**
- `--quiet`: no dialogs, for silent installs; results go to
  `~/.signlanguage-agent/setup.log`.
- `--service`: Linux background service (opt-in; starts at boot, no window).
- `--install`: force a reinstall.
- `--uninstall`: remove it.

**Windows SmartScreen:** an unsigned program from the internet shows "Windows
protected your PC"; click **More info > Run anyway**. Only a code-signing
certificate removes that warning.

## Which GoPro cameras work

USB control needs the camera's **USB Connection = GoPro Connect** mode
(Preferences > Connections > USB Connection), which GoPro added with the
HERO8 Black.

| Camera | Works over USB? | How the agent talks to it |
|---|---|---|
| HERO13 / HERO12 / HERO11 Black (and Mini) | yes | Open GoPro API |
| HERO10 Black, HERO9 Black | yes | Open GoPro API on current firmware; the older gpControl API on old firmware (works, but update the firmware: the log says so) |
| HERO8 Black | yes | gpControl API (tested with HERO8 and HERO10 in this project's logs) |
| HERO7 Black and older | **no** | these cameras have no USB control at all (USB is file transfer only). Wi-Fi control is the only option, one camera per Wi-Fi adapter, and the agent does not do that. |

The agent picks the right protocol per camera automatically. The camera list
in the web app shows it as `metadata.protocol` (`open_gopro` or `legacy`).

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

## Running from source (developers)

- Windows: `run.bat`
- Linux / macOS: `./run.sh` (or `./run.sh --headless`)

Any Python 3.9+ works. The first run creates `.venv` and installs the three
small dependencies.

## If a camera doesn't show up

- **On the camera:** Preferences > Connections > USB Connection = **GoPro
  Connect**, then unplug and replug the cable. The web app and the log both
  say so when a camera refuses control.
- The agent finds cameras by mDNS *and* by scanning for the GoPro USB network
  (`172.2X.1YZ.x`). The scan keeps working when Windows marks that network
  "Public" and its firewall blocks mDNS.
- Log: `~/.signlanguage-agent/agent.log` (Windows:
  `C:\Users\<you>\.signlanguage-agent\agent.log`).
- "Could not listen on port 8787": another copy is already running.
- Quick check: open `http://localhost:8787/health`.

## Storage

Recordings: `~/.signlanguage-agent/recordings`. Retention, disk-space limits
and cleanup are explained in `agent_settings.py` and `retention.py`. Try
`python retention.py --status` or `python retention.py --dry-run`.

## Tests

`python -m unittest discover -s tests` (no camera needed; fake HERO12 and
HERO8 servers are included).
