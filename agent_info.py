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

# The website's backend API (agent catalogue + update checks). Installed
# agents ask it whether an update exists; if it's unreachable they read
# GitHub Releases directly. Either way they install only releases whose
# signed manifest verifies (updater/trusted_keys.py).
# The site is served under the /isl sub-path, so the API is at /isl/api.
UPDATE_API_URL = "https://drishti.iiit.ac.in/isl/api"

# Former defaults that older versions wrote into updater.json. A saved value
# matching one of these is treated as "use the current default" so agents
# don't stay pinned to a dead URL after updating.
LEGACY_UPDATE_API_URLS = frozenset({"https://drishti.iiit.ac.in/api"})

VERSION = __version__
