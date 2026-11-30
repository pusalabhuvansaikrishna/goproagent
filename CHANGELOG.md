# Changelog

Release notes for GoPro Agent. The release pipeline copies the section for
the version being released into the GitHub Release, the signed manifest, the
website catalogue and the agent's update screen.

Add a `## <version>` section **before** tagging a stable release; the
pipeline refuses stable releases without one. Beta releases
(`2.3.0-beta.1`) may have their own section, but don't need one.

## 2.3.0

- `/health` now reports the agent ID and version, so the website can tell
  when an agent is out of date.
- Releases are built, tested on clean Windows and Ubuntu machines, signed and
  published automatically by GitHub Actions (`publish.bat`).
- Ubuntu packages of beta versions now sort before the final release.
- Groundwork for automatic updates: signed release manifests and beta
  version ordering (`2.3.0-beta.1` installs before `2.3.0`).
