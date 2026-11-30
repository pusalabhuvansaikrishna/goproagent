"""Self-update support for the agent: release manifests, signature and
checksum verification, version comparison, and platform detection.

Deliberately independent of agent_server/camera_manager so the update logic
can be reused by other agents and tested on its own.
"""
