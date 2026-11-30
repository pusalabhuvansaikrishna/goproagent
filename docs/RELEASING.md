# Releasing GoPro Agent

Releases are built, tested, signed and published by **GitHub Actions**
([`.github/workflows/release.yml`](../.github/workflows/release.yml)).
You only set the version and the release notes. The pipeline does the rest,
and within about 5 minutes the website's download buttons and the agents'
update checks see the new version. Back to the [README](../README.md).

## One-time setup

1. **Signing key secret.** Under repository **Settings › Secrets and
   variables › Actions › New repository secret**, add:
   - Name: `AGENT_SIGNING_KEY`
   - Value: the single line in the private key file (on the maintainer's PC
     it's `%USERPROFILE%\.goproagent-signing\agent-signing-ed25519.key`).

   Keep a backup of that file somewhere safe and offline. If it's lost,
   installed agents can't accept any further release (see [Keys](#signing-keys)).
2. **Actions permissions.** Leave **Settings › Actions › General ›
   Workflow permissions** on *Read repository contents*. Only the final job
   of the workflow is given permission to create releases.

## Making a release

1. Describe the changes in [CHANGELOG.md](../CHANGELOG.md) under a new heading
   with the version, e.g. `## 2.3.1`, and commit and push it.
2. Run **`publish.bat`** (or `python tools/tag_release.py`):

   | Command | Releases |
   |---|---|
   | `publish.bat` | the next patch version (2.3.0 → 2.3.1) |
   | `publish.bat 2.4.0` | that version |
   | `publish.bat 2.4.0-beta.1` | a beta (only agents on the beta channel get it) |
   | `publish.bat --dry-run` | nothing, just runs the checks |

   It checks that you're on an up-to-date, clean `main`, that the notes
   exist and that the tests pass. Then it sets `version.py`, commits, creates
   the tag `gopro-agent-v<version>` and pushes it.
3. Watch it under **Actions › Release agent**. It takes about 15 minutes.
   When it's green, the release is at
   <https://github.com/pusalabhuvansaikrishna/goproagent/releases>.

You can also start a run without a tag: **Actions › Release agent › Run
workflow** builds the version in `version.py` of the chosen branch. Untick
**publish** to only build and test. The installers are then downloadable
from the run's *Artifacts* for 14 days, and nothing is published.

## What the pipeline does

```
check ─▶ tests (Windows + Linux) ─┬─▶ Windows Setup ── test-install on clean Windows, /health reports the version
                                  └─▶ Linux .deb (Debian 11) ── install/open/upgrade/uninstall on clean Ubuntu 22.04
                                                 │
            manifest.json (SHA-256 of each installer) + Ed25519 signature
                     ▶ verified with the public key built into the agent
                     ▶ draft release ▶ upload ▶ re-download and compare ▶ publish
```

| Guarantee | How |
|---|---|
| The tag matches the code | The tag must be exactly `gopro-agent-v<version.py>` |
| A release is never replaced | A version that already has a release, or is not newer than every published one, is refused |
| Nothing half-built goes public | The release stays a **draft** until every job has passed. A failed run deletes its draft, and the previous release stays the latest |
| Installers are what was tested | The tested build artifacts are the files uploaded |
| Agents will accept it | The signature is verified against `updater/trusted_keys.py` before publishing |
| Betas don't reach stable users | `-beta` versions are published as GitHub *pre-releases* and never marked "latest" |
| Secrets stay secret | The signing key is used only in the final job, and the workflow token is read-only everywhere else |

Each release contains `GoProAgent-Setup-<v>.exe`, `goproagent_<v>_amd64.deb`,
`manifest.json`, `manifest.json.sig` and `SHA256SUMS.txt`. The release
description comes from the CHANGELOG section.

## Release settings

[`release.json`](../release.json) holds the rules that apply to the next
release:

| Field | Meaning |
|---|---|
| `minimum_supported_version` | Installed agents older than this are told they **must** update |
| `mandatory_update` | `true` = every older install must update to this release |
| `packages` | Which installer files belong to a release, per OS/architecture |

## How the website and agents find releases

- **Website:** the backend reads this repository's releases from GitHub,
  accepts only those with a valid signature, and caches them for 5 minutes.
  The login page's Windows/Linux buttons and `GET /api/agents/gopro-agent`
  then offer the new version. See `docs/AGENT_DISTRIBUTION.md` in the
  backend repository.
- **Installed agents** (details in [UPDATES.md](UPDATES.md)): they ask the backend's
  `POST /api/agents/gopro-agent/update-check`, then download the signed
  manifest and verify it themselves before installing anything.

## Signing keys

- The public half is in [`updater/trusted_keys.py`](../updater/trusted_keys.py)
  and in the backend's `agent_registry.json`.
- Create a new key with `python tools/release_manifest.py keygen --out-dir <folder outside the repo>`.
- **Rotating a key:** add the new public key to both files and release once
  while still signing with the old key. Once agents have that version, switch
  the `AGENT_SIGNING_KEY` secret to the new key, and later remove the old
  public key.
- **If the private key leaks:** rotate it as above at once, and
  delete any release you didn't make.

## Troubleshooting a failed run

| Error | Fix |
|---|---|
| `Tag ... does not match version.py` | Tag the commit whose `version.py` has that version, or use `publish.bat` |
| `already has a GitHub Release` / `not newer` | Raise the version, or delete a leftover draft release |
| `CHANGELOG.md has no '## x.y.z' section` | Add the notes, commit, push, run again |
| `AGENT_SIGNING_KEY secret is not set` | See [One-time setup](#one-time-setup) |
| `Release signature is INVALID` / `unknown key` | The secret doesn't match `updater/trusted_keys.py`: check you pasted the right key |
| Windows test-install failed | The log shows `setup.log` / `agent.log` from the runner |
| `Ubuntu install test failed` | The `FAIL:` lines in the log say which check |

To re-run after fixing the code, delete the tag (`git push origin :refs/tags/gopro-agent-vX.Y.Z`
and `git tag -d gopro-agent-vX.Y.Z`) and publish again, or use the next patch version.

## Building locally without publishing

`release.bat` still builds everything on this PC into `release\<version>\`
(Docker Desktop is needed for the `.deb`). See [DEVELOPMENT.md](DEVELOPMENT.md).
