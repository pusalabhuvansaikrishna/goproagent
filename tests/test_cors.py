"""Which websites may use the agent.  Run:  python -m unittest discover -s tests -v

The web app is served from https://drishti.iiit.ac.in (behind the reverse
proxy). If these origins stop matching, recording and photo capture break on
every recording PC, so they are pinned here."""

from __future__ import annotations

import asyncio
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

try:
    from aiohttp import web
    from aiohttp.test_utils import TestClient, TestServer

    import cors
except ImportError:  # agent dependencies not installed
    cors = None


@unittest.skipIf(cors is None, "agent dependencies not installed")
class AllowedOrigins(unittest.TestCase):
    def test_public_site_and_its_subdomains_are_allowed(self):
        for origin in (
            "https://drishti.iiit.ac.in",
            "https://drishti.iiit.ac.in/",
            "https://islr.drishti.iiit.ac.in",
            "HTTPS://Drishti.IIIT.ac.in",
        ):
            self.assertTrue(cors.is_origin_allowed(origin), origin)

    def test_local_development_is_allowed(self):
        for origin in ("http://localhost:3000", "http://127.0.0.1:3000"):
            self.assertTrue(cors.is_origin_allowed(origin), origin)

    def test_other_sites_are_rejected(self):
        for origin in (
            "https://evil.example",
            "http://drishti.iiit.ac.in",               # plain HTTP is not the real site
            "https://drishti.iiit.ac.in.evil.example",  # look-alike suffix
            "https://xdrishti.iiit.ac.in",              # not a subdomain
            "null",
        ):
            self.assertFalse(cors.is_origin_allowed(origin), origin)


@unittest.skipIf(cors is None, "agent dependencies not installed")
class MiddlewareFromHttpsSite(unittest.TestCase):
    """What the browser actually sends from the HTTPS site."""

    def request(self, method, path, headers):
        async def go():
            app = web.Application(middlewares=[cors.cors_middleware])
            app.router.add_get("/health", lambda r: web.json_response({"ok": True}))
            async with TestClient(TestServer(app)) as client:
                r = await client.request(method, path, headers={"Host": "localhost:8787", **headers})
                return r.status, dict(r.headers)

        return asyncio.run(go())

    def test_fetch_from_public_site_gets_cors_headers(self):
        status, headers = self.request("GET", "/health", {"Origin": "https://drishti.iiit.ac.in"})
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("Access-Control-Allow-Origin"), "https://drishti.iiit.ac.in")

    def test_local_network_preflight_is_answered(self):
        status, headers = self.request("OPTIONS", "/health", {
            "Origin": "https://drishti.iiit.ac.in",
            "Access-Control-Request-Method": "GET",
            "Access-Control-Request-Private-Network": "true",
        })
        self.assertEqual(status, 204)
        self.assertEqual(headers.get("Access-Control-Allow-Private-Network"), "true")

    def test_image_stream_with_only_referer_is_allowed(self):
        # <img src=".../stream/..."> sends no Origin, only the page's Referer.
        status, _ = self.request("GET", "/health", {"Referer": "https://drishti.iiit.ac.in/dashboard/jobs/1"})
        self.assertEqual(status, 200)

    def test_other_site_is_refused(self):
        status, _ = self.request("GET", "/health", {"Origin": "https://evil.example"})
        self.assertEqual(status, 403)


if __name__ == "__main__":
    unittest.main()
