"""Entry point. Run with:  python agent_server.py

Exposes, on ws://localhost:8787 / http://localhost:8787 :
  GET  /health                          -> {"status": "ok", "agentId", "version", "update", ..., "diskFreeGB", "diskLevel"}
  GET  /storage                         -> recordings folder size, free disk space
                                            (level "ok" | "warning" | "critical") and the
                                            retention settings (see agent_settings.py)
  POST /takes/<takeId>/uploaded         -> the web app MUST call this after the backend
                                            accepted an upload: {"clips": [{"cameraId",
                                            "filename"}]}. Only confirmed clips are ever
                                            deleted (see retention.py).
  GET  /cameras                         -> connected cameras (REST)
  GET  /cameras/status                  -> battery/charging/storage for EVERY connected
                                            camera: {camId: {batteryPercent, batteryBars,
                                            isCharging, storageRemainingMB, cached} |
                                            {error}}
  GET  /cameras/<camId>/status          -> same, for one camera. 404 if the camera is
                                            unknown/disconnected (or a take is running and
                                            nothing is cached yet), 502 if it didn't respond.
                                            storageRemainingMB is in MB; isCharging is null
                                            if the camera didn't report battery bars.
  POST /cameras/<camId>/photo           -> capture a single still photo on that camera.
                                            Body: {"destDir": "/path/to/dir"} (optional --
                                            omit it to save into the agent's staging folder,
                                            see PHOTOS_STAGING_DIR)
                                            Response: {"path", "filename", "url"} -- "url" is
                                            only set when the photo landed in the staging
                                            folder; fetch it from GET <url>.
  GET  /photos/<file>                   -> serves photos saved into the staging folder
  POST /cameras/<camId>/preview/start   -> start the live preview (REST twin of the WS
                                            "startPreview"); 409 if recording / another
                                            camera is previewing / ffmpeg is missing
  POST /cameras/<camId>/preview/stop    -> stop it
  GET  /ws                              -> WebSocket control channel
  GET  /media/<take>/<cam>/<file>       -> downloaded preview clips (legacy/local copies)
  GET  /media/stream/<camId>            -> serves a recorded clip with byte-range support
                                            so <video> seeking works. If a browser-friendly
                                            H.264 copy ("<clip>_web.mp4", made by
                                            camera_manager after each download) exists, it
                                            is served from disk -- waiting for it if the
                                            download/conversion is still running. Otherwise
                                            it falls back to proxying the original file off
                                            the GoPro's own local webserver.
  GET  /stream/<camId>                  -> live MJPEG preview (multipart/x-mixed-replace),
                                            only while a preview is active for that camera

WebSocket messages FROM the browser:
  {"type": "startRecording", "takeId": "abc", "cameraIds": ["cam1", "cam2"]}
                                                 (takeId and cameraIds both optional)
  {"type": "stopRecording"}
  {"type": "startPreview", "cameraId": "..."}   (only one camera's preview can run at a time)
  {"type": "stopPreview", "cameraId": "..."}

WebSocket messages TO the browser:
  {"type": "cameras", "cameras": [{"id", "name", "metadata": {make, model, serial_number, firmware_version}}]}
  {"type": "recordingState", "state": "idle"|"recording"|"finalizing"}
  {"type": "recordingComplete", "takeId", "attemptIndex",
   "previews": {camId: [{index, filename, url, error}]}}
                                                 -- "previews" always contains EVERY recording
                                                    attempt made so far in this take. "index" is
                                                    the attempt a clip belongs to (shared across
                                                    cameras). The most recent event is also
                                                    resent to any browser that connects.
  {"type": "previewState", "cameraId", "state": "starting"|"ready"|"stopped"}
  {"type": "error", "message": "..."}       -- also used for: recording refused (disk
                                                    full), clip failed, camera won't accept
                                                    USB control
  {"type": "warning", "message": "..."}     -- low disk space (still recording)
  {"type": "storageStatus", "freeBytes", "totalBytes", "freeGB", "level", "minFreeGB", "warnFreeGB"}
  {"type": "clipFailed", "takeId", "attemptIndex", "cameraId", "filename", "error"}
                                                 -- a clip turned out empty/truncated/not
                                                    copied AFTER recordingComplete was sent
  {"type": "cameraError", "cameraId", "message"}
                                                 -- camera refuses wired control (message
                                                    says how to fix it); message null = fixed

This agent is intentionally a "dumb" hardware controller with no database
of its own. Anything that needs persisting is the caller's job.

CORS / origin protection: handled by cors.py. The web app's origin(s) are
baked into cors.py (PRODUCTION_ORIGINS) so end users configure nothing.
Requests (including WebSocket handshakes) from any other website get 403.
GOPRO_AGENT_CORS_ORIGINS (comma-separated, wildcards ok) adds extra origins.
"""

from __future__ import annotations

import asyncio
import json
import logging

# Configured FIRST, before any of our own modules are imported.
# camera_manager.py logs whether ffmpeg was found at *import* time -- if
# that import happens before basicConfig() attaches a handler, those log
# calls are silently dropped. cors.py also logs its allowed origins on import.
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

from pathlib import Path

import aiohttp
from aiohttp import WSMsgType, web

import agent_info
from updater import status as update_status
from camera_manager import MJPEG_BOUNDARY, PHOTOS_STAGING_DIR, RECORDINGS_DIR, CameraManager
from cors import apply_cors_headers, cors_middleware

# Standard GoPro local webserver layout: recorded files live under
# DCIM/<folder>/<file>, and Segment.camera_path already stores the
# "<folder>/<file>" part, so this only needs the fixed prefix.
#
# ASSUMPTION: must match the URL gopro_drivers.py's download_file() builds
# for the same camera_path.
GOPRO_HTTP_PORT = 8080
GOPRO_VIDEOS_PREFIX = "videos/DCIM"

logger = logging.getLogger("gopro-agent.server")

HOST = "localhost"
PORT = 8787

# Headers safe to forward straight through from the GoPro's response to
# the browser. Anything else (connection/keep-alive/etc.) we drop.
PASSTHROUGH_RESPONSE_HEADERS = (
    "content-type",
    "content-length",
    "content-range",
    "accept-ranges",
)

# Streaming a clip straight off the GoPro's webserver can fail two ways:
# the camera is unreachable when the proxy request starts (retried below,
# safe since nothing has been sent to the browser yet), or it drops the
# connection partway through a large clip (aiohttp.ClientPayloadError /
# ContentLengthError). The latter can only be caught and logged once
# mid-stream; the browser sees a truncated body and retries on its own.
# The shared client session also has a sock_read timeout so a stalled
# upstream connection is detected instead of hanging indefinitely.
STREAM_CLIP_SOCK_READ_TIMEOUT_S = 30.0
STREAM_UPSTREAM_RETRIES = 3
STREAM_UPSTREAM_RETRY_DELAY_S = 1.0

# How long a browser request for a clip waits for its download + H.264
# conversion to finish before giving up on the local copy and falling back
# to streaming the original from the camera.
WEB_PROXY_WAIT_S = 120.0
WEB_PROXY_POLL_INTERVAL_S = 0.5

# Exceptions that mean "the upstream (GoPro) connection failed or was
# dropped" -- as opposed to the browser-side connection going away
# (ConnectionResetError / CancelledError, handled separately).
UPSTREAM_TRANSIENT_ERRORS = (aiohttp.ClientPayloadError, aiohttp.ClientConnectionError, asyncio.TimeoutError)

clients: set[web.WebSocketResponse] = set()


async def broadcast(event: dict) -> None:
    message = json.dumps(event)
    stale = set()
    for ws in clients:
        try:
            await ws.send_str(message)
        except ConnectionResetError:
            stale.add(ws)
    clients.difference_update(stale)


manager = CameraManager(on_event=broadcast)


async def ws_handler(request: web.Request) -> web.WebSocketResponse:
    ws = web.WebSocketResponse()
    await ws.prepare(request)
    clients.add(ws)
    logger.info("Browser connected (%d total)", len(clients))

    # Bring the new client up to speed immediately.
    await ws.send_str(json.dumps(manager.camera_list_event()))
    await ws.send_str(json.dumps({"type": "recordingState", "state": manager.state}))
    # ...and on every recording attempt made so far in the current take,
    # so a page refresh mid-session doesn't lose earlier attempts.
    if manager.last_recording_complete_event is not None:
        await ws.send_str(json.dumps(manager.last_recording_complete_event))

    try:
        async for msg in ws:
            if msg.type != WSMsgType.TEXT:
                continue
            await handle_message(ws, msg.data)
    finally:
        clients.discard(ws)
        logger.info("Browser disconnected (%d total)", len(clients))
    return ws


async def handle_message(ws: web.WebSocketResponse, raw: str) -> None:
    try:
        msg = json.loads(raw)
    except json.JSONDecodeError:
        logger.warning("Ignoring non-JSON message: %r", raw)
        return

    msg_type = msg.get("type")
    logger.info("WS command received: %s", msg)
    try:
        if msg_type == "startRecording":
            # cameraIds (optional): the subset of connected cameras to arm.
            # When omitted, every currently-connected camera is recorded
            # (kept for backwards compatibility).
            camera_ids = msg.get("cameraIds")
            if camera_ids is not None and not isinstance(camera_ids, list):
                await ws.send_str(
                    json.dumps({"type": "error", "message": "cameraIds must be a list of camera ids"})
                )
                return
            await manager.start_recording(take_id=msg.get("takeId"), camera_ids=camera_ids)
        elif msg_type == "stopRecording":
            # Don't block the WS read loop while stopping/finalizing.
            asyncio.create_task(manager.stop_recording())
        elif msg_type == "startPreview":
            camera_id = msg.get("cameraId")
            if not camera_id:
                await ws.send_str(json.dumps({"type": "error", "message": "startPreview requires cameraId"}))
                return
            await manager.start_preview(camera_id)
        elif msg_type == "stopPreview":
            camera_id = msg.get("cameraId")
            if not camera_id:
                await ws.send_str(json.dumps({"type": "error", "message": "stopPreview requires cameraId"}))
                return
            await manager.stop_preview(camera_id)
        else:
            logger.warning("Unknown command type: %s", msg_type)
            return
    except RuntimeError as exc:
        # Expected/user-facing errors (wrong state, no cameras, etc.)
        logger.warning("Command %s rejected: %s", msg_type, exc)
        await ws.send_str(json.dumps({"type": "error", "message": str(exc)}))
    except Exception:
        logger.exception("Unexpected error handling command %s", msg_type)
        await ws.send_str(json.dumps({"type": "error", "message": "Internal agent error -- check agent logs"}))


async def health_handler(_request: web.Request) -> web.Response:
    disk = manager.last_disk_status or {}
    return web.json_response({
        "status": "ok", "agentId": agent_info.AGENT_ID, "version": agent_info.VERSION,
        # Latest update check (None until the first check): lets the web app
        # show "please update the agent" / "update required".
        "update": update_status.snapshot(),
        "cameras": len(manager.cameras), "state": manager.state,
        "diskFreeGB": disk.get("freeGB"), "diskLevel": disk.get("level"),
    })


async def storage_handler(_request: web.Request) -> web.Response:
    """Recordings folder size, free disk space and the retention settings."""
    return web.json_response(await manager.storage_info())


async def take_uploaded_handler(request: web.Request) -> web.Response:
    """The web app calls this AFTER the backend answered its upload with HTTP
    success. Only clips confirmed here are ever deleted by retention.

    Body: {"clips": [{"cameraId": "<serial>", "filename": "GX010001.MP4"}, ...]}
      filename: the clip's filename from "recordingComplete" (the _web.mp4
      name or a "100GOPRO/GX010001.MP4" camera path are accepted too).
    Response: {"marked": [...], "missing": [...], "invalid": [...], "freedBytes": n}
    """
    take_id = request.match_info["takeId"]
    try:
        body = await request.json()
    except (json.JSONDecodeError, UnicodeDecodeError):
        body = None
    clips = body.get("clips") if isinstance(body, dict) else None
    if not isinstance(clips, list) or not clips or not all(
        isinstance(c, dict) and isinstance(c.get("cameraId"), str) and isinstance(c.get("filename"), str)
        for c in clips
    ):
        return web.json_response(
            {"error": 'Body must be {"clips": [{"cameraId": "...", "filename": "..."}]}'}, status=400
        )
    result = await manager.mark_uploaded(take_id, [(c["cameraId"], c["filename"]) for c in clips])
    status = 400 if result["invalid"] and not result["marked"] else 200
    return web.json_response(result, status=status)


async def cameras_handler(_request: web.Request) -> web.Response:
    """REST equivalent of the WebSocket 'cameras' event."""
    return web.json_response(manager.camera_list_event()["cameras"])


async def camera_status_handler(request: web.Request) -> web.Response:
    """Battery %, charging state and remaining SD space (MB) for one camera."""
    camera_id = request.match_info["camId"]
    try:
        return web.json_response(await manager.get_camera_status(camera_id))
    except RuntimeError as exc:
        # Unknown/disconnected camera, or a take is running and nothing is cached.
        return web.json_response({"error": str(exc)}, status=404)
    except Exception:
        logger.exception("Could not read status for %s", camera_id)
        return web.json_response({"error": "Camera did not respond"}, status=502)


async def all_camera_status_handler(_request: web.Request) -> web.Response:
    """Status for every connected camera at once. A camera that fails
    is reported as {"error": "..."} without failing the whole response."""
    ids = list(manager.cameras.keys())
    results = await asyncio.gather(*(manager.get_camera_status(i) for i in ids), return_exceptions=True)
    return web.json_response(
        {i: (r if isinstance(r, dict) else {"error": str(r) or type(r).__name__}) for i, r in zip(ids, results)}
    )


async def capture_photo_handler(request: web.Request) -> web.Response:
    """Captures a single still photo on the given camera.

    Body: {"destDir": "/absolute/path/to/save/into"} -- OPTIONAL. If
    omitted (or the body is empty), the photo is saved into
    PHOTOS_STAGING_DIR and the response's "url" tells the caller where to
    GET the image bytes back (only the staging folder is served over HTTP).

    Response: {"path": "<saved file's full path>", "filename": "<name only>",
               "url": "/photos/<filename>" | null}
    """
    camera_id = request.match_info["camId"]
    logger.info("POST /cameras/%s/photo received", camera_id)
    try:
        body = await request.json()
    except json.JSONDecodeError:
        body = {}
    if not isinstance(body, dict):
        body = {}

    dest_dir_str = body.get("destDir")
    dest_dir = Path(dest_dir_str) if dest_dir_str else None

    try:
        local_path = await manager.capture_photo(camera_id, dest_dir)
    except RuntimeError as exc:
        # Expected/user-facing: unknown camera, camera busy recording,
        # capture failed on the camera side, etc.
        logger.warning("capture_photo rejected for %s: %s", camera_id, exc)
        return web.json_response({"error": str(exc)}, status=409)
    except Exception:
        logger.exception("Unexpected error capturing photo on %s", camera_id)
        return web.json_response({"error": "Internal agent error -- check agent logs"}, status=500)

    logger.info("Captured photo from %s -> %s", camera_id, local_path)
    # Only the staging folder is served over HTTP -- a caller-supplied
    # destDir could be anywhere on disk.
    served_back = dest_dir is None or local_path.parent == PHOTOS_STAGING_DIR
    url = f"/photos/{local_path.name}" if served_back else None
    return web.json_response({"path": str(local_path), "filename": local_path.name, "url": url})


async def preview_start_handler(request: web.Request) -> web.Response:
    """REST equivalent of the WebSocket 'startPreview' command (used by the
    desktop agent's "Test camera" window). After it returns 200, the MJPEG
    feed is available at GET /stream/<camId>."""
    camera_id = request.match_info["camId"]
    if manager.state != "idle":
        return web.json_response({"error": "Cannot preview while a recording is in progress"}, status=409)
    try:
        await manager.start_preview(camera_id)
    except RuntimeError as exc:  # also covers NotImplementedError
        logger.warning("preview start rejected for %s: %s", camera_id, exc)
        return web.json_response({"error": str(exc)}, status=409)
    except Exception:
        logger.exception("Unexpected error starting preview on %s", camera_id)
        return web.json_response({"error": "Internal agent error -- check agent logs"}, status=500)
    return web.json_response({"ok": True})


async def preview_stop_handler(request: web.Request) -> web.Response:
    """REST equivalent of the WebSocket 'stopPreview' command."""
    camera_id = request.match_info["camId"]
    try:
        await manager.stop_preview(camera_id)
    except Exception:
        logger.exception("Unexpected error stopping preview on %s", camera_id)
        return web.json_response({"error": "Internal agent error -- check agent logs"}, status=500)
    return web.json_response({"ok": True})


async def stream_handler(request: web.Request) -> web.StreamResponse:
    camera_id = request.match_info["camId"]
    queue = manager.subscribe_preview(camera_id)
    if queue is None:
        logger.warning("GET /stream/%s rejected: no active preview for that camera", camera_id)
        return web.json_response({"error": "No active preview for this camera"}, status=409)

    logger.info("Browser subscribed to /stream/%s", camera_id)
    resp = web.StreamResponse(
        status=200,
        headers={"Content-Type": f"multipart/x-mixed-replace; boundary={MJPEG_BOUNDARY}"},
    )
    # IMPORTANT: set BEFORE resp.prepare(), which flushes headers to the
    # socket immediately. cors_middleware skips already-prepared
    # responses, so streaming routes set their own CORS headers up-front.
    apply_cors_headers(request, resp)
    await resp.prepare(request)
    try:
        while True:
            chunk = await queue.get()
            if not chunk:
                break  # empty-bytes sentinel: preview stopped or errored out
            await resp.write(chunk)
    except (ConnectionResetError, asyncio.CancelledError):
        pass
    finally:
        manager.unsubscribe_preview(camera_id, queue)
        logger.info("Browser unsubscribed from /stream/%s", camera_id)
    return resp


async def stream_clip_handler(request: web.Request) -> web.StreamResponse:
    """Serves a recorded clip to the browser.

    1. If a browser-friendly H.264 copy ("<clip>_web.mp4") has been made on
       disk, it is served from there (FileResponse handles byte ranges, so
       <video> seeking works). GoPro originals are usually HEVC 4K, which
       browsers often show as a black screen.
    2. If that copy is still being downloaded/converted, the request waits
       for it (up to WEB_PROXY_WAIT_S) instead of hitting the camera, which
       is busy being downloaded from and cannot serve both at once.
    3. Otherwise (unknown clip, conversion failed, wait timed out) it falls
       back to proxying the original off the GoPro's own local webserver.

    Expects the camera's own relative path (folder + filename, e.g.
    "100GOPRO/GX010001.MP4" -- exactly what Segment.camera_path stores)
    as the `path` query param, NOT just a bare filename -- the folder
    rolls over (101GOPRO, 102GOPRO, ...) once one fills up.

    Failures before streaming starts are retried from scratch (nothing has
    reached the browser yet). A mid-stream drop can only be logged: the
    browser was already promised the full Content-Length, so it sees a
    truncated body and retries on its own.
    """
    camera_id = request.match_info["camId"]
    camera_path = request.query.get("path")
    if not camera_path:
        return web.json_response({"error": "Missing 'path' query param"}, status=400)

    # Prefer the browser-friendly local H.264 copy over streaming the HEVC
    # original from the camera.
    proxy_file = manager.find_web_proxy(camera_id, camera_path)
    if proxy_file is None and manager.proxy_pending(camera_id, camera_path):
        logger.info("Clip %s from %s is still being prepared -- waiting for local copy", camera_path, camera_id)
        waited = 0.0
        while waited < WEB_PROXY_WAIT_S and manager.proxy_pending(camera_id, camera_path):
            await asyncio.sleep(WEB_PROXY_POLL_INTERVAL_S)
            waited += WEB_PROXY_POLL_INTERVAL_S
        proxy_file = manager.find_web_proxy(camera_id, camera_path)
    if proxy_file is not None:
        logger.info("Serving local web copy %s", proxy_file)
        resp = web.FileResponse(proxy_file)
        apply_cors_headers(request, resp)
        return resp

    camera = manager.cameras.get(camera_id)
    if camera is None:
        logger.warning("GET /media/stream/%s rejected: unknown camera", camera_id)
        return web.json_response({"error": "Unknown camera"}, status=404)

    camera_ip = getattr(camera, "ip", None)
    if not camera_ip:
        logger.error(
            "Camera %s has no .ip recorded -- cannot proxy-stream from it. "
            "(ManagedCamera.ip should be set in camera_manager.py's _connect_camera.)",
            camera_id,
        )
        return web.json_response({"error": "Camera has no known IP for streaming"}, status=500)

    gopro_url = f"http://{camera_ip}:{GOPRO_HTTP_PORT}/{GOPRO_VIDEOS_PREFIX}/{camera_path}"

    forward_headers = {}
    if "Range" in request.headers:
        forward_headers["Range"] = request.headers["Range"]

    session: aiohttp.ClientSession = request.app["http_client"]
    request_timeout = aiohttp.ClientTimeout(sock_read=STREAM_CLIP_SOCK_READ_TIMEOUT_S)

    last_error: Exception | None = None
    for attempt in range(1, STREAM_UPSTREAM_RETRIES + 1):
        logger.info(
            "Proxying clip %s from camera %s (%s) (attempt %d/%d)",
            camera_path, camera_id, gopro_url, attempt, STREAM_UPSTREAM_RETRIES,
        )
        try:
            async with session.get(gopro_url, headers=forward_headers, timeout=request_timeout) as upstream:
                resp = web.StreamResponse(
                    status=upstream.status,
                    headers={
                        k: v for k, v in upstream.headers.items() if k.lower() in PASSTHROUGH_RESPONSE_HEADERS
                    },
                )
                # Everything above can still be retried safely. Once
                # resp.prepare() runs, a mid-stream failure can no longer
                # be retried transparently.
                apply_cors_headers(request, resp)
                await resp.prepare(request)
                try:
                    async for chunk in upstream.content.iter_chunked(65536):
                        await resp.write(chunk)
                except (ConnectionResetError, asyncio.CancelledError):
                    pass
                except UPSTREAM_TRANSIENT_ERRORS as exc:
                    logger.warning(
                        "Camera %s dropped connection while streaming clip %s "
                        "(expected %s bytes): %s -- client should retry the request",
                        camera_id, camera_path, upstream.headers.get("content-length", "?"), exc,
                    )
                return resp
        except UPSTREAM_TRANSIENT_ERRORS as exc:
            # Failed before (or while establishing) the connection --
            # nothing has reached the browser yet, so retrying is safe.
            last_error = exc
            logger.warning(
                "Upstream connection to camera %s failed before streaming clip %s "
                "started (attempt %d/%d): %s",
                camera_id, camera_path, attempt, STREAM_UPSTREAM_RETRIES, exc,
            )
            if attempt < STREAM_UPSTREAM_RETRIES:
                await asyncio.sleep(STREAM_UPSTREAM_RETRY_DELAY_S)

    logger.warning(
        "Could not reach camera %s at %s for clip %s after %d attempts (last error: %s) -- "
        "is the agent currently associated with its WiFi?",
        camera_id, camera_ip, camera_path, STREAM_UPSTREAM_RETRIES, last_error,
    )
    return web.json_response({"error": "Camera unreachable"}, status=502)


def build_app() -> web.Application:
    # cors_middleware (cors.py) answers OPTIONS preflights and adds CORS
    # headers to normal and error responses.
    app = web.Application(middlewares=[cors_middleware])
    app.router.add_get("/health", health_handler)
    app.router.add_get("/storage", storage_handler)
    app.router.add_post("/takes/{takeId}/uploaded", take_uploaded_handler)
    app.router.add_get("/cameras", cameras_handler)
    app.router.add_get("/cameras/status", all_camera_status_handler)
    app.router.add_get("/cameras/{camId}/status", camera_status_handler)
    app.router.add_post("/cameras/{camId}/photo", capture_photo_handler)
    app.router.add_post("/cameras/{camId}/preview/start", preview_start_handler)
    app.router.add_post("/cameras/{camId}/preview/stop", preview_stop_handler)
    app.router.add_get("/ws", ws_handler)
    app.router.add_get("/stream/{camId}", stream_handler)
    app.router.add_get("/media/stream/{camId}", stream_clip_handler)
    # Serves RECORDINGS_DIR/<take>/<cam>/<file> at /media/<take>/<cam>/<file>
    app.router.add_static("/media", path=str(RECORDINGS_DIR), show_index=False)
    # Serves photos captured without an explicit destDir.
    app.router.add_static("/photos", path=str(PHOTOS_STAGING_DIR), show_index=False)
    return app


async def on_startup(app: web.Application) -> None:
    # total=None removes the overall cap (a long clip being watched can
    # legitimately take a while); sock_read catches a real stall quickly.
    # Per-request timeouts still override this where passed explicitly.
    app["http_client"] = aiohttp.ClientSession(
        timeout=aiohttp.ClientTimeout(total=None, sock_read=STREAM_CLIP_SOCK_READ_TIMEOUT_S)
    )
    await manager.start_discovery()


async def on_cleanup(app: web.Application) -> None:
    await app["http_client"].close()
    await manager.stop_discovery()


def main() -> None:
    app = build_app()
    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)
    logger.info(
        "GoPro agent starting on http://%s:%d (health, cameras, status, photo, media, stream, /ws)", HOST, PORT
    )
    try:
        web.run_app(app, host=HOST, port=PORT, print=None)
    except OSError as exc:
        # Most common on end-user machines: another copy of the agent (or
        # some other program) already holds the port.
        logger.error(
            "Could not listen on %s:%d (%s). Is the GoPro agent already running, "
            "or is another program using port %d? Close it and start the agent again.",
            HOST, PORT, exc, PORT,
        )
        raise SystemExit(1)


if __name__ == "__main__":
    main()