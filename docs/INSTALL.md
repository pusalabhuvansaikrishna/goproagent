# Installing GoPro Agent

How to install, update and uninstall GoPro Agent on Windows and Linux, and which cameras it supports. Back to the [README](../README.md).

Download the installers from the website's **Agents** page or from [GitHub Releases](https://github.com/pusalabhuvansaikrishna/goproagent/releases/latest).

## Give it to someone: send ONE file

| Their computer | Send them | They do |
|---|---|---|
| Windows 10/11 (64-bit) | `GoProAgent-Setup-<version>.exe` | double-click it |
| **Ubuntu 20.04+ / Debian 11+ / Mint 20+** (64-bit) | `goproagent_<version>_amd64.deb` | double-click it, click **Install** (see [installing on Ubuntu](#for-users-installing-on-ubuntu)) |
| Other Linux x86_64 (Fedora 32+, RHEL/Rocky 9+) | `GoProAgent-Setup-<version>-linux-x86_64` | `chmod +x GoProAgent-Setup-*` then `./GoProAgent-Setup-*` |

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
