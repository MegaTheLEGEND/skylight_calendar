"""Transport failures surface as SkylightAPIError from the client boundary.

The old api.py used to let aiohttp ``ClientError``/``TimeoutError`` escape raw: no
caller's mapped catch knew those types, the calendar read path's degrade
clause never saw them, and every write surface leaked a traceback instead of
its HomeAssistantError translation. The wrap lives once in ``_request`` (and
on the OAuth refresh and S3 PUT) so every caller is covered.

Needs aiohttp; skipped without it.
Run from the repository root: python -m unittest discover -s tests -v
"""
from __future__ import annotations

import asyncio
import socket
import unittest

try:
    from aiohttp import ClientSession, ClientTimeout, web
except ImportError:  # pragma: no cover
    web = None

from test_api_http import load_api_module


def _dead_port() -> int:
    """A bound-but-not-listening port: connecting fails fast, every machine."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@unittest.skipIf(web is None, "aiohttp not installed")
class TransportWrapTests(unittest.IsolatedAsyncioTestCase):
    """Connection failures come back as SkylightAPIError, not aiohttp types."""

    async def asyncSetUp(self):
        self.mod = load_api_module()
        self.session = ClientSession()
        self._saved_base = self.mod.BASE_URL
        self.mod.BASE_URL = f"http://127.0.0.1:{_dead_port()}"
        self.api = self.mod.SkylightAPI(self.session, "access", "refresh")

    async def asyncTearDown(self):
        self.mod.BASE_URL = self._saved_base
        await self.session.close()

    async def test_connection_refused_is_skylight_api_error(self):
        with self.assertRaises(self.mod.SkylightAPIError):
            await self.api.get_frames()

    async def test_exception_is_not_a_raw_aiohttp_type(self):
        try:
            await self.api.get_frames()
        except self.mod.SkylightAPIError:
            pass
        else:
            self.fail("expected SkylightAPIError")


@unittest.skipIf(web is None, "aiohttp not installed")
class TimeoutWrapTests(unittest.IsolatedAsyncioTestCase):
    """A stalled server is wrapped once the request timeout fires."""

    async def asyncSetUp(self):
        self.mod = load_api_module()
        self.log = []
        self._saved_timeout = self.mod._REQUEST_TIMEOUT
        self.mod._REQUEST_TIMEOUT = ClientTimeout(total=0.2)

        async def stall(request):
            await asyncio.sleep(5)
            return web.json_response({"data": []})

        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", stall)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        self._saved_base = self.mod.BASE_URL
        self.mod.BASE_URL = f"http://127.0.0.1:{port}"
        self.session = ClientSession()
        self.api = self.mod.SkylightAPI(self.session, "access", "refresh")

    async def asyncTearDown(self):
        self.mod._REQUEST_TIMEOUT = self._saved_timeout
        self.mod.BASE_URL = self._saved_base
        await self.session.close()
        await self.runner.cleanup()

    async def test_timeout_is_skylight_api_error(self):
        with self.assertRaises(self.mod.SkylightAPIError) as ctx:
            await self.api.get_frames()
        self.assertNotIsInstance(ctx.exception, asyncio.TimeoutError)


@unittest.skipIf(web is None, "aiohttp not installed")
class RefreshTransportTests(unittest.IsolatedAsyncioTestCase):
    """A network failure while refreshing is an API error, not an auth error."""

    async def asyncSetUp(self):
        self.mod = load_api_module()
        self.session = ClientSession()
        dead = f"http://127.0.0.1:{_dead_port()}"
        self._saved = (self.mod.BASE_URL, self.mod.OAUTH_URL)
        self.mod.BASE_URL = dead
        self.mod.OAUTH_URL = f"{dead}/oauth/token"
        self.api = self.mod.SkylightAPI(self.session, "access", "refresh")

    async def asyncTearDown(self):
        self.mod.BASE_URL, self.mod.OAUTH_URL = self._saved
        await self.session.close()

    async def test_refresh_network_failure_raises_api_error(self):
        with self.assertRaises(self.mod.SkylightAPIError):
            await self.api._request("GET", "/api/frames/f1/events")

    async def test_refresh_network_failure_is_not_auth_error(self):
        try:
            await self.api._request("GET", "/api/frames/f1/events")
        except self.mod.SkylightAuthError:
            self.fail("a transport failure during refresh must not read as auth failure")
        except self.mod.SkylightAPIError:
            pass


if __name__ == "__main__":
    unittest.main()
