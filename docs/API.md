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
| GET | `/health` | `{"status": "ok", "agentId", "version", "update", "cameras", "state", "diskFreeGB", "diskLevel", "features", "activeUploads"}`. `features` contains `"resumableUpload"` when the agent can upload originals itself (`POST /uploads`). `update` is `null` until the first update check, then `{"latestVersion", "updateAvailable", "updateRequired", "canSelfUpdate", "checkedAt"}` |
| GET | `/storage` | Recordings folder size, free disk space (`ok` / `warning` / `critical`) and retention settings |
| POST | `/takes/{takeId}/uploaded` | Only for uploads the web app did itself (manual imports, old flow): call it after the backend accepted the upload: `{"clips": [{"cameraId", "filename"}]}`. Only confirmed clips are ever deleted. Not needed for `POST /uploads`. |
| POST | `/uploads` | Queue original clips for background upload (below). Returns `{"uploads": [...]}` |
| GET | `/uploads` | `{"uploads": [...], "settings": {"concurrentVideos", "parallelChunks"}}`. Optional filters `?takeId=` and `?sessionId=` |
| POST | `/uploads/{id}/pause` \| `resume` \| `cancel` | Control one upload. `resume` also retries a failed one. 404 for an unknown id |
| GET | `/cameras` | Connected cameras |
| GET | `/cameras/status` | Battery, charging and remaining storage for every camera |
| GET | `/cameras/{camId}/status` | The same for one camera (404 unknown, 502 camera didn't answer) |
| POST | `/cameras/{camId}/photo` | Take a still photo. Optional body `{"destDir": "..."}` |
| GET | `/photos/{file}` | Photos saved in the staging folder |
| POST | `/cameras/{camId}/preview/start` | Start the live preview (409 while recording or if ffmpeg is missing) |
| POST | `/cameras/{camId}/preview/stop` | Stop it |
| GET | `/stream/{camId}` | Live MJPEG preview while a preview is running |
| GET | `/media/stream/{camId}` | Recorded clip with byte-range support (`<video>` seeking). Serves the 1080p `_web` copy; until that is converted, the quick `_lrv` preview (camera's low-resolution file or a fast 540p conversion) |
| GET | `/ws` | WebSocket control channel (below) |

## Background uploads

The agent uploads the **original** camera file (never re-encoded) to the
backend in chunks and resumes by itself after a network drop, a browser
refresh or an agent restart. Code: [`uploader.py`](../uploader.py).

```json
POST /uploads
{"backendUrl": "https://drishti.iiit.ac.in/isl/api",
 "token": "<upload grant from POST /jobs/{job}/sessions/{session}/upload-grant>",
 "sessionId": "...", "transcriptionId": "...", "takeId": "...", "isValid": true,
 "clips": [{"cameraId": "C344...", "filename": "GX010012.MP4", "angle": "FRONT",
            "camera": {"make": "GoPro", "model": "HERO12 Black", "serialNumber": "C344..."}}]}
```

- `backendUrl` must belong to an allowed website address (same list as CORS).
- Clips sent in one request become one take on the backend.
- Queuing the same clip for the same sentence twice returns the existing upload.
- Each upload: `{"id", "uploadId", "sessionId", "transcriptionId", "takeId",
  "cameraId", "filename", "angle", "isValid", "status", "error", "totalBytes",
  "sentBytes", "retries", "totalRetries", "createdAt", "updatedAt"}`.
- `status`: `queued`, `waiting` (clip still being copied off the camera),
  `hashing`, `uploading`, `retrying` (connection problem, will continue by
  itself), `paused`, `verifying`, `completed` (backend verified the SHA-256),
  `failed` (needs **resume**), `cancelled`.
- Upload state is kept in `~/.signlanguage-agent/uploads/` (one small JSON
  file per upload) so it survives a restart. The backend is the authority on
  which chunks it already has; the agent asks it before sending anything.
- The local original is marked as uploaded (and so becomes eligible for the
  normal cleanup) **only** after the backend reports `COMPLETED`.

Settings (`~/.signlanguage-agent/agent-config.json` or `GOPRO_AGENT_<NAME>` environment variable, see `agent_settings.py`):

| Setting | Default | Meaning |
|---|---|---|
| `upload_concurrent_videos` | 1 | Videos uploaded at the same time |
| `upload_parallel_chunks` | 2 | Chunks of one video sent at the same time (drops to 1 after an error, climbs back after successes) |
| `upload_chunk_mb` | 0 | Chunk size to ask for; 0 = use the backend's (`UPLOAD_CHUNK_BYTES`, 8 MB) |
| `upload_chunk_timeout_s` | 900 | Time limit for one chunk |
| `upload_max_backoff_s` | 60 | Longest wait between retries |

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
| `uploadProgress` | One background upload changed (`upload` = same object as in `GET /uploads`) |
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
