# Changelog

Release notes for GoPro Agent. The release pipeline copies the section for
the version being released into the GitHub Release, the signed manifest, the
website catalogue and the agent's update screen.

Add a `## <version>` section **before** tagging a stable release; the
pipeline refuses stable releases without one. Beta releases
(`2.3.0-beta.1`) may have their own section, but don't need one.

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
