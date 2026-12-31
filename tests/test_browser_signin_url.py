"""The browser sign-in fallback must not force a fresh login (#38).

The direct (email/password) sign-in sends ``prompt=login`` so it is always shown
the sign-in form. The browser fallback shows the same authorize link to a
browser that may already be signed in. With email verification, ``prompt=login``
made Skylight sign the user in again inside the OAuth redirect flow, and the
verification step ended on the dashboard without ever redirecting back with a
code. Without ``prompt=login``, a signed-in browser gets the code immediately.

Runs the real ``config_flow._authorize_url`` against fake_skylight_auth, which
models exactly that rule: a signed-in session is sent to the sign-in form only
when ``prompt=login`` is present.
Run: python -m unittest discover -s tests -v
"""
from __future__ import annotations

import ast
import importlib.util
import types
import sys
import unittest
import urllib.parse as _up
from pathlib import Path

try:
    import aiohttp
    import fake_skylight_auth as fake_mod
    from test_password_login import allow_fake_origin, load_password_login
except ImportError:  # pragma: no cover
    aiohttp = None

PKG = Path(__file__).resolve().parents[1] / "custom_components/skylight"


def _load_const():
    pkg = types.ModuleType("skylight_const_pkg_for_test")
    pkg.__path__ = [str(PKG)]  # const.py re-exports the wire constants from the skylight_api package
    sys.modules[pkg.__name__] = pkg
    spec = importlib.util.spec_from_file_location(f"{pkg.__name__}.const", PKG / "const.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def load_authorize_url(base: str):
    """The real ``config_flow._authorize_url``, pointed at ``base``."""
    const = _load_const()
    tree = ast.parse((PKG / "config_flow.py").read_text(encoding="utf-8"))
    scope = {
        "_up": _up,
        "OAUTH_AUTHORIZE_URL": f"{base}/oauth/authorize",
        "OAUTH_CLIENT_ID": const.OAUTH_CLIENT_ID,
        "OAUTH_SCOPE": const.OAUTH_SCOPE,
        "OAUTH_REDIRECT_URI": const.OAUTH_REDIRECT_URI,
    }
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == "_authorize_url":
            code = compile(ast.Module(body=[node], type_ignores=[]), "config_flow.py", "exec")
            exec(code, scope)
    assert "_authorize_url" in scope, "_authorize_url missing from config_flow.py"
    return scope["_authorize_url"]


def query(url: str) -> dict[str, list[str]]:
    return _up.parse_qs(_up.urlparse(url).query)


class AuthorizeUrlTests(unittest.TestCase):
    """Pure URL construction: what each sign-in path must send."""

    def test_direct_url_forces_a_fresh_login(self):
        authorize = load_authorize_url("https://example.invalid")
        q = query(authorize("challenge-1"))
        self.assertEqual(q["prompt"], ["login"])
        self.assertEqual(q["code_challenge"], ["challenge-1"])

    def test_browser_url_omits_prompt_login(self):
        authorize = load_authorize_url("https://example.invalid")
        direct = query(authorize("challenge-1"))
        browser = query(authorize("challenge-1", prompt_login=False))
        self.assertNotIn("prompt", browser)
        # Everything else — the PKCE challenge included — is identical, so the
        # code the browser obtains still matches the flow's verifier.
        direct.pop("prompt")
        self.assertEqual(browser, direct)


@unittest.skipIf(aiohttp is None, "aiohttp not installed")
class BrowserStepAgainstFakeSkylight(unittest.IsolatedAsyncioTestCase):
    """End to end against the fake: the exact behaviour the issue reported."""

    async def asyncSetUp(self):
        self.fake = fake_mod.FakeSkylight()
        self.runner, self.base = await fake_mod.start(self.fake)
        self.authorize = load_authorize_url(self.base)
        self.pl = load_password_login()
        allow_fake_origin(self.pl)

    async def asyncTearDown(self):
        await self.runner.cleanup()

    async def test_signed_in_browser_gets_the_code_without_a_new_sign_in(self):
        verifier = "v" * 43
        challenge = fake_mod.challenge_for(verifier)
        # unsafe=True: the fake listens on 127.0.0.1 and aiohttp's jar refuses
        # cookies for IP-literal hosts otherwise (same as test_password_login).
        async with aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as session:
            # A browser that has already signed in (verification completed).
            await self.pl.async_fetch_authorization_code(
                session,
                email=fake_mod.EMAIL,
                password=fake_mod.PASSWORD,
                authorize_url=self.authorize(challenge),
                redirect_uri=fake_mod.REDIRECT_URI,
            )
            before = len(self.fake.log)

            # The browser-step link must return the code straight away.
            async with session.get(
                self.authorize(challenge, prompt_login=False), allow_redirects=False
            ) as resp:
                self.assertEqual(resp.status, 302)
                self.assertTrue(
                    resp.headers["Location"].startswith(f"{fake_mod.REDIRECT_URI}?code="),
                    resp.headers["Location"],
                )
            self.assertEqual(
                [m + " " + p.split("?")[0] for m, p in self.fake.log[before:]],
                ["GET /oauth/authorize"],
            )

            # The direct link (prompt=login) would send that same browser back
            # to the sign-in form — the loop the issue reported.
            async with session.get(
                self.authorize(challenge), allow_redirects=False
            ) as resp:
                self.assertEqual(resp.status, 302)
                self.assertEqual(resp.headers["Location"], "/auth/session/new")


if __name__ == "__main__":
    unittest.main()
