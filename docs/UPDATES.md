# Updates

GoPro Agent keeps itself up to date. Each release is published by the
[release pipeline](RELEASING.md), and installed agents find it, check that
it's genuine, and install it when you click **Update Now**. Back to the
[README](../README.md).

## For users

The **Updates** section of the GoPro Agent window shows:

- **Installed version**, and whether an update is available, required, or you're up to date.
- **Check now:** checks immediately. The agent also checks by itself 15 seconds after it opens, then every 6 hours.
- **Update Now:** downloads, verifies and installs the update.
- **What's new:** the release notes.
- **Include beta versions:** also offers test versions (off by default).
- **Last checked:** the date and time of the last check.

**Update Now** asks for confirmation and shows what's new. Then it downloads
the update (with a progress bar), verifies it, closes the window, installs
the update and opens GoPro Agent again. If the agent was running, it's
started again automatically. Your recordings, settings and logs in
`~/.signlanguage-agent` are kept.

- **Windows:** no administrator password is needed.
- **Ubuntu:** the system asks for your password, the same as when installing the `.deb`.

Updating is refused while a recording is in progress or clips are still
being copied off the cameras. Finish first, then click **Update Now** again.
The download is kept, so it doesn't start over.

**Required updates.** If your version is older than the release's minimum
supported version, or the release is marked mandatory, the Updates section
turns red and GoPro Agent asks whether to update when you click **Start**.
You can still choose **No** and start the old version, so a recording
session is never blocked. The website can see this too: the agent's
`/health` reports `update.updateRequired`.

**Offline?** A failed check just shows "Could not check for updates", and the
agent works as usual. It tries again 30 minutes later.

## How it works

```
check:     POST {website}/api/agents/gopro-agent/update-check   (fallback: GitHub Releases API)
               │  only a hint: which release is newest
               ▼
verify:    manifest.json + manifest.json.sig from the GitHub Release
           Ed25519 signature checked against updater/trusted_keys.py
           newer than the installed version? (never a downgrade)
               ▼
download:  installer from the signed URL, https only, resumable,
           size and SHA-256 must match the signed manifest (otherwise deleted)
               ▼
install:   SHA-256 checked again, then the app hands over and closes
             Windows: GoProAgent-Setup-<v>.exe --update   (unpack beside the old one,
                      run "--self-test", atomic swap, old version restored on failure)
             Ubuntu:  pkexec apt-get install <file>.deb
               ▼
confirm:   the new app starts with --after-update <v> and checks it IS <v>;
           only then is the update logged as successful
```

| Situation | What happens |
|---|---|
| The website's backend is down | The agent asks GitHub directly |
| GitHub is down or rate-limited, or the PC is offline | Check fails quietly and is retried in 30 minutes |
| No release yet, or none for this OS/CPU | "No releases have been published yet" / "no installer for this computer" |
| Download interrupted | Resumes where it stopped the next time |
| Download corrupted or altered | SHA-256 mismatch: the file is deleted and never run |
| Manifest altered, or signed with an unknown key | Rejected; nothing is downloaded |
| Server offers an older version | Ignored |
| New version is broken | Its `--self-test` fails before the swap, and the old version stays installed and reopens |
| Installation fails or the password prompt is cancelled | The old version reopens and shows why |
| Newer release published during a download | The verified download is installed, then the next check offers the newer one |
| Copy runs from source or a portable folder | It can't replace itself, so it offers the download page instead |

## Files

| Path (in `~/.signlanguage-agent/`) | Content |
|---|---|
| `update.log` | Every check, download, verification and install step |
| `updater.json` | Settings: channel, check interval, update server (changed from the window; never needs editing) |
| `updater-state.json` | Last check, and the update in progress |
| `updates/<version>/` | The downloaded installer (deleted after a successful update) |
| `self-test.log` | Why a new version failed its self-test, if it did |

On Ubuntu, `update.log` also has the `apt-get` output.

**Settings for IT or testing** (environment variables):
`GOPRO_AGENT_UPDATE_CHANNEL=beta`, `GOPRO_AGENT_UPDATE_INTERVAL_HOURS=24`,
`GOPRO_AGENT_UPDATE_URL=https://other-server/api`.

## Troubleshooting

| Symptom | Check |
|---|---|
| "Could not check for updates" | Internet access to `drishti.iiit.ac.in` or `github.com`; see `update.log` |
| "failed verification" | The release wasn't signed with the key this agent trusts. Report it; don't install it by hand |
| "This copy ... can't update itself" | It isn't an installed copy. Install it with the Setup or `.deb` once; updates work from then on |
| "pkexec is not installed" / "No graphical session" (Ubuntu) | Run the `sudo apt install ./goproagent_<v>_amd64.deb` command shown, from a terminal |
| Update reopens with "did not complete" | `update.log` and (Windows) `setup.log` have the details; the old version still works |

Versions before 2.3.0 have no updater. Install 2.3.0 once from the website,
and later versions arrive through **Update Now**.
