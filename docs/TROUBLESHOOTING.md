# Troubleshooting

Back to the [README](../README.md).

## If a camera doesn't show up

- **On the camera:** Preferences > Connections > USB Connection = **GoPro
  Connect**, then unplug and replug the cable. The web app and the log both
  say so when a camera refuses control.
- The agent finds cameras by mDNS *and* by scanning for the GoPro USB network
  (`172.2X.1YZ.x`). The scan keeps working when Windows marks that network
  "Public" and its firewall blocks mDNS.
- Log: `~/.signlanguage-agent/agent.log` (Windows:
  `C:\Users\<you>\.signlanguage-agent\agent.log`).
- "Could not listen on port 8787": another copy is already running.
- Quick check: open `http://localhost:8787/health`.

## Storage

Recordings: `~/.signlanguage-agent/recordings`. Retention, disk-space limits
and cleanup are explained in `agent_settings.py` and `retention.py`. Try
`python retention.py --status` or `python retention.py --dry-run`.
