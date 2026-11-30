"""Public keys whose signatures this agent accepts on release manifests.

key id (first 16 hex chars of SHA-256 of the key) -> base64 Ed25519 public key.

To rotate keys, add the new key here and ship a release that's still
signed with the OLD key. Once installed agents have that release, sign with
the new key and remove the old one. See docs/DISTRIBUTION.md.
"""

from __future__ import annotations

import base64

_KEYS_B64: dict[str, str] = {
    # Release signing key created 2026-11-30 (private half: GitHub secret AGENT_SIGNING_KEY).
    "b1bd64c7aec832ae": "rIkWB5EJkR51b3+5A+/RHaQ5tYRYtal7/nJGHZMT3Gk=",
}

TRUSTED_KEYS: dict[str, bytes] = {kid: base64.b64decode(k) for kid, k in _KEYS_B64.items()}
