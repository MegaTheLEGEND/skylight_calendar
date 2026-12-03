"""Concurrent 401s refresh the access token once, not once per caller.

Every 401 used to call _refresh_access_token independently: the client is one
shared instance behind five coordinators plus the on-demand calendar fetch, so
an expiring access token fired several simultaneous refresh POSTs. If Skylight
rotates refresh tokens, the losers' stale tokens get rejected and the entry is
stranded even though the credentials are fine. A lock plus a stale-token
recheck makes the refresh single-flight: the losers reuse the winner's token.

Needs aiohttp; skipped without it.
Run from the repository root: python -m unittest discover -s tests -v
"""
from __future__ import annotations

import asyncio
import unittest

try:
    from aiohttp import ClientSession, web
except ImportError:  # pragma: no cover
    web = None

from test_api_http import load_api_module


@unittest.skipIf(web is None, "aiohttp not installed")
class SingleFlightRefreshTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.mod = load_api_module()
        self.oauth_calls = 0
        self._lock = asyncio.Lock()

        async def frames(request):
            if request.headers.get("Authorization") == "Bearer access":
                return web.json_response({"error": "expired"}, status=401)
            return web.json_response({"data": []})

        async def oauth(request):
            async with self._lock:  # serialise the counter under concurrency
                await asyncio.sleep(0.15)  # hold the refresh long enough to overlap
                self.oauth_calls += 1
                token = f"tok-{self.oauth_calls}"
            return web.json_response({"access_token": token, "refresh_token": f"re-{self.oauth_calls}"})

        app = web.Application()
        app.router.add_get("/api/frames", frames)
        app.router.add_post("/oauth/token", oauth)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        self._saved = (self.mod.BASE_URL, self.mod.OAUTH_URL)
        self.mod.BASE_URL = f"http://127.0.0.1:{port}"
        self.mod.OAUTH_URL = f"http://127.0.0.1:{port}/oauth/token"
        self.session = ClientSession()
        self.api = self.mod.SkylightAPI(self.session, "access", "refresh")

    async def asyncTearDown(self):
        self.mod.BASE_URL, self.mod.OAUTH_URL = self._saved
        await self.session.close()
        await self.runner.cleanup()

    async def test_concurrent_401s_refresh_once(self):
        results = await asyncio.gather(
            self.api.get_frames(), self.api.get_frames(), self.api.get_frames()
        )
        self.assertEqual(len(results), 3)
        self.assertEqual(self.oauth_calls, 1)
        self.assertEqual(self.api.access_token, "tok-1")

    async def test_a_fresh_expiry_refreshes_again(self):
        await self.api.get_frames()
        first = self.oauth_calls
        self.api._access_token = "access"  # simulate the new token expiring
        await self.api.get_frames()
        self.assertEqual(self.oauth_calls, first + 1)
        self.assertEqual(self.api.access_token, f"tok-{first + 1}")

    async def test_valid_token_triggers_no_refresh(self):
        self.api._access_token = "tok-0"
        await asyncio.gather(
            self.api.get_frames(), self.api.get_frames(), self.api.get_frames()
        )
        self.assertEqual(self.oauth_calls, 0)


if __name__ == "__main__":
    unittest.main()
