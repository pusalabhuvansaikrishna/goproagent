# Changelog

Release notes for GoPro Agent. The release pipeline copies the section for
the version being released into the GitHub Release, the signed manifest, the
website catalogue and the agent's update screen.

Add a `## <version>` section **before** tagging a stable release; the
pipeline refuses stable releases without one. Beta releases
(`2.3.0-beta.1`) may have their own section, but don't need one.

## 2.4.0

- **Original videos are uploaded in the background.** After you confirm a
  recording on the website, GoPro Agent sends the original, untouched camera
  file to the server in small pieces. You can keep recording, refresh or
  close the browser tab; the upload carries on.
- **Uploads survive interruptions.** If the internet drops, the PC sleeps or
  GoPro Agent is restarted, the upload continues from where it stopped: only
  the missing pieces are sent again. It keeps retrying by itself and waits
  longer between attempts while the connection is down.
- The server checks every finished file against a SHA-256 fingerprint of the
  original. The local copy counts as uploaded only after that check passed,
  so a clip is never deleted because an upload merely "looked" finished.
- The small 1080p copy used for playback on the website is uploaded together
  with the original, so recordings play on any computer.
- **Faster review after recording.** The review window now opens with the
  camera's own small preview file (or a quick low-resolution conversion when
  the camera has none) instead of waiting for the full-quality conversion.
- New optional settings: `upload_concurrent_videos`, `upload_parallel_chunks`,
  `upload_chunk_mb`, `upload_chunk_timeout_s`, `upload_max_backoff_s`.
- Needs the matching website version. With an older website, or an older
  agent, uploads work the way they did before.

## 2.3.1

- The website moved to <https://drishti.iiit.ac.in/isl/>. Update checks now
  use the new address (`https://drishti.iiit.ac.in/isl/api`). Agents that
  saved the old address switch to the new one automatically.

## 2.3.0

- **Automatic updates.** The new Updates section shows the installed and
  latest version, what's new and when it last checked; **Update Now**
  downloads, verifies (signature and SHA-256) and installs the update, then
  reopens GoPro Agent. It checks at startup and every 6 hours, never updates
  during a recording, and warns when an update is required. Beta versions
  are opt-in.
- Updates are safe: a new version must pass a self-test before it replaces
  the installed one, and a failed or cancelled update keeps the old version.
- `/health` now reports the agent ID, version and update status, so the
  website can tell when an agent is out of date.
- Releases are built, tested on clean Windows and Ubuntu machines, signed and
  published automatically by GitHub Actions (`publish.bat`).
- Ubuntu packages of beta versions now sort before the final release.
- Windows: uninstalling now removes the app folder (earlier versions left
  it behind). Recordings are still kept.
