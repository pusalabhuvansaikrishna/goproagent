# Agent API

GoPro Agent is a local HTTP + WebSocket server on **`http://localhost:8787`**.
The web app calls it from the browser on the same PC. The full description
of every message is at the top of [`agent_server.py`](../agent_server.py).
Back to the [README](../README.md).

The agent is deliberately a "dumb" hardware controller: it has no database.
Anything that has to be stored permanently (sessions, uploads, users) is the web app's job.

## HTTP endpoints

| Method | Path | What it does |
|---|---|---|
| GET | `/health` | `{"status": "ok", "agentId", "version", "update", "cameras", "state", "diskFreeGB", "diskLevel"}`. `update` is `null` until the first update check, then `{"latestVersion", "updateAvailable", "updateRequired", "canSelfUpdate", "checkedAt"}` |
| GET | `/storage` | Recordings folder size, free disk space (`ok` / `warning` / `critical`) and retention settings |
| POST | `/takes/{takeId}/uploaded` | The web app **must** call this after the backend accepted an upload: `{"clips": [{"cameraId", "filename"}]}`. Only confirmed clips are ever deleted. |
| GET | `/cameras` | Connected cameras |
| GET | `/cameras/status` | Battery, charging and remaining storage for every camera |
| GET | `/cameras/{camId}/status` | The same for one camera (404 unknown, 502 camera didn't answer) |
| POST | `/cameras/{camId}/photo` | Take a still photo. Optional body `{"destDir": "..."}` |
| GET | `/photos/{file}` | Photos saved in the staging folder |
| POST | `/cameras/{camId}/preview/start` | Start the live preview (409 while recording or if ffmpeg is missing) |
| POST | `/cameras/{camId}/preview/stop` | Stop it |
| GET | `/stream/{camId}` | Live MJPEG preview while a preview is running |
| GET | `/media/stream/{camId}` | Recorded clip with byte-range support (`<video>` seeking) |
| GET | `/ws` | WebSocket control channel (below) |

## WebSocket `/ws`

From the browser:

```json
{"type": "startRecording", "takeId": "abc", "cameraIds": ["cam1", "cam2"]}
{"type": "stopRecording"}
{"type": "startPreview", "cameraId": "..."}
{"type": "stopPreview", "cameraId": "..."}
```

To the browser:

| `type` | Meaning |
|---|---|
| `cameras` | Current camera list with make, model, serial number and firmware |
| `recordingState` | `idle`, `recording` or `finalizing` |
| `recordingComplete` | Clip previews of every attempt in the take, per camera |
| `previewState` | `starting`, `ready` or `stopped` |
| `storageStatus` | Free disk space and thresholds |
| `clipFailed` | A clip turned out empty or truncated after `recordingComplete` |
| `cameraError` | A camera refuses USB control (the message says how to fix it; `null` = fixed) |
| `warning` / `error` | Low disk space, recording refused, other problems |

## Which websites can use the agent (CORS)

The agent only answers web pages from the addresses in `PRODUCTION_ORIGINS`
in `cors.py` (plus `http://localhost:*` for development). Anything else gets
403 "Origin not allowed". The list is built into the Setup files, so after
changing it make a new release and update every recording PC.

| Web app address | Allowed |
|---|---|
| `https://drishti.iiit.ac.in` and any `https://<name>.drishti.iiit.ac.in` | yes (public site behind the reverse proxy) |
| `http://10.2.218.74`, `http://10.2.218.74:3000` | yes (old local-network address) |
| `http://localhost:<any port>`, `http://127.0.0.1:<any port>` | yes (development) |

To allow another address on one PC without a new build, set the environment
variable `GOPRO_AGENT_CORS_ORIGINS` (comma-separated, `*` wildcards allowed).
`tests/test_cors.py` checks the list.

**Browser on the recording PC (HTTPS site):** use Chrome or Edge. The site
calls the agent at `http://localhost:8787`, which browsers allow from an
HTTPS page because `localhost` counts as secure. The first time, Chrome/Edge
ask whether the site may "access other apps and services on this device":
click **Allow** (IT can pre-approve it with the `LocalNetworkAccessAllowedForUrls`
policy). If that was blocked, the recording screen shows the agent as
disconnected: allow it again from the padlock icon > Site settings.
