"""CORS + request-origin protection for the GoPro agent (aiohttp).

Allowed origins = PRODUCTION_ORIGINS + local dev origins
                  + anything in GOPRO_AGENT_CORS_ORIGINS (comma-separated,
                    optional; "*" allows all).
Entries may use wildcards, e.g. "http://10.2.218.*:3000".

Allowed Host headers = localhost / 127.0.0.1 / ::1 + EXTRA_HOSTS
                       + anything in GOPRO_AGENT_ALLOWED_HOSTS (comma-separated).

What this module does
  1. Answers CORS preflights (incl. Chrome's Private Network Access header).
  2. Adds CORS headers to normal AND error responses.
  3. SECURITY: rejects (403) requests whose Origin (or Referer) is not allowed.
  4. SECURITY: rejects requests whose Host header is not an allowed host
     (DNS-rebinding protection).

Requests with no Origin/Referer at all (curl, native tools) are allowed.
"""

from __future__ import annotations  # "str | None" annotations on Python 3.9

import fnmatch
import logging
import os
from urllib.parse import urlsplit

from aiohttp import web

logger = logging.getLogger("gopro-agent.cors")

# ---------------------------------------------------------------------
# The exact origin(s) your web app is served from, i.e. what the user sees
# in the browser address bar (scheme + host [+ port], no trailing slash,
# no path). Scheme, host and port must all match exactly.
# ---------------------------------------------------------------------
PRODUCTION_ORIGINS = [
    "http://10.2.218.74",        # web app served on port 80
    "http://10.2.218.74:3000",   # web app served on port 3000
    "https://drishti.iiit.ac.in",      # public site behind the reverse proxy
    "https://*.drishti.iiit.ac.in",    # any subdomain of it (exact host not fixed yet)
]

# Local development. Any port on localhost / 127.0.0.1.
DEV_ORIGINS = [
    "http://localhost:*",
    "http://127.0.0.1:*",
]

# Hostnames/IPs the agent may be reached by (Host header, port ignored),
# in addition to localhost. The agent runs on the same machine as the user's
# browser and is called via localhost/127.0.0.1, so this stays EMPTY.
# Only add an entry here if the browser must reach the agent over the network.
EXTRA_HOSTS: list[str] = []


def _split_env(name: str) -> list[str]:
    return [v.strip() for v in os.environ.get(name, "").split(",") if v.strip()]


def _load_origins() -> list[str]:
    extra = [o.rstrip("/") for o in _split_env("GOPRO_AGENT_CORS_ORIGINS")]
    return [o.rstrip("/") for o in PRODUCTION_ORIGINS] + DEV_ORIGINS + extra


ALLOWED_ORIGINS = _load_origins()
ALLOW_ALL = "*" in ALLOWED_ORIGINS
ALLOWED_HOSTS = {"localhost", "127.0.0.1", "::1"} | {
    h.lower() for h in EXTRA_HOSTS + _split_env("GOPRO_AGENT_ALLOWED_HOSTS")
}
logger.info("CORS allowed origins: %s", ALLOWED_ORIGINS)
logger.info("Allowed hosts: %s", sorted(ALLOWED_HOSTS))


def is_origin_allowed(origin: str) -> bool:
    if ALLOW_ALL:
        return True
    origin = origin.rstrip("/").lower()
    return any(fnmatch.fnmatchcase(origin, pat.lower()) for pat in ALLOWED_ORIGINS)


def request_origin(request: web.Request) -> str | None:
    """The website that caused this request: the Origin header, or the
    origin part of Referer when Origin is absent (e.g. <img>/<video> GETs)."""
    origin = request.headers.get("Origin")
    if origin:
        return origin
    referer = request.headers.get("Referer")
    if referer:
        parts = urlsplit(referer)
        if parts.scheme and parts.netloc:
            return f"{parts.scheme}://{parts.netloc}"
    return None


def _host_is_allowed(request: web.Request) -> bool:
    host = request.headers.get("Host", "")
    if host.startswith("["):  # IPv6 literal, e.g. [::1]:8787
        hostname = host[1:].split("]")[0]
    else:
        hostname = host.rsplit(":", 1)[0] if host.count(":") == 1 else host
    hostname = hostname.lower()
    return hostname in ALLOWED_HOSTS or hostname.endswith(".localhost")


def apply_cors_headers(request: web.Request, response: web.StreamResponse) -> None:
    """Adds CORS headers if the request's origin is allowed. Public so
    streaming handlers can call it BEFORE resp.prepare()."""
    origin = request.headers.get("Origin")
    if not origin or not is_origin_allowed(origin):
        return
    response.headers["Access-Control-Allow-Origin"] = "*" if ALLOW_ALL else origin
    response.headers["Vary"] = "Origin"
    response.headers["Access-Control-Allow-Methods"] = "GET, POST, PUT, PATCH, DELETE, OPTIONS"
    response.headers["Access-Control-Allow-Headers"] = (
        request.headers.get("Access-Control-Request-Headers") or "Content-Type"
    )
    response.headers["Access-Control-Expose-Headers"] = "Content-Length, Content-Range, Accept-Ranges"
    response.headers["Access-Control-Max-Age"] = "600"
    if request.headers.get("Access-Control-Request-Private-Network", "").lower() == "true":
        response.headers["Access-Control-Allow-Private-Network"] = "true"


@web.middleware
async def cors_middleware(request: web.Request, handler):
    if not _host_is_allowed(request):
        logger.warning(
            "Rejected request with Host header %r. Add it to EXTRA_HOSTS in cors.py "
            "(or set GOPRO_AGENT_ALLOWED_HOSTS).", request.headers.get("Host"),
        )
        response = web.json_response({"error": "Forbidden host"}, status=403)
        # Only adds headers when the origin is allowed, so the browser shows a
        # real 403 in DevTools instead of a misleading CORS error.
        apply_cors_headers(request, response)
        return response

    origin = request_origin(request)
    if origin is not None and not is_origin_allowed(origin):
        logger.warning(
            "Rejected %s %s from disallowed origin %r. Add it to PRODUCTION_ORIGINS "
            "in cors.py (or set GOPRO_AGENT_CORS_ORIGINS).",
            request.method, request.path, origin,
        )
        return web.json_response({"error": "Origin not allowed"}, status=403)

    if request.method == "OPTIONS":
        response: web.StreamResponse = web.Response(status=204)
    else:
        try:
            response = await handler(request)
        except web.HTTPException as exc:
            response = exc
        except Exception:
            logger.exception("Unhandled error in %s %s", request.method, request.path)
            response = web.json_response({"error": "Internal agent error"}, status=500)

    if not response.prepared:  # streaming routes set their own headers
        apply_cors_headers(request, response)
    return response