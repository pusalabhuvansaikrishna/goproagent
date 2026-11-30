"""Identity of this agent, for the distribution and update system.

The version lives only in version.py. Everything else (release tags, the
manifest, the website catalogue) is derived from it and from this file.
"""

from __future__ import annotations

from version import __version__

AGENT_ID = "gopro-agent"
AGENT_NAME = "GoPro Agent"
AGENT_DESCRIPTION = ("Controls GoPro cameras (HERO8 Black or newer) over USB for "
                     "recording sign-language sessions in the web app.")

# Public GitHub repository whose Releases host the installers ("owner/name").
# Change it here if the repository is renamed or moved.
GITHUB_REPOSITORY = "pusalabhuvansaikrishna/goproagent"

VERSION = __version__
