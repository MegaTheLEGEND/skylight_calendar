"""Email/password sign-in (password_login.py) against a fake Skylight.

Runs the real module over real HTTP against fake_skylight_auth, which models
the live sign-in page, its CSRF token and cookie, and the PKCE check at
/oauth/token. Needs aiohttp; skipped without it.

Run from the repository root: python -m unittest discover -s tests -v
"""
from __future__ import annotations

import importlib.util
import json
import sys
import unittest
from pathlib import Path

try:
    import aiohttp
    import fake_skylight_auth as fake_mod
except ImportError:  # pragma: no cover
    aiohttp = None

PKG = Path(__file__).resolve().parents[1] / "custom_components/skylight"


def load_password_login(name: str = "_skylight_password_login"):
    """The real module under ``name``; a fresh name gives a fresh copy with
    untouched production defaults."""
    if name not in sys.modules:
        mod_dir = Path(importlib.import_module("skylight_api").__file__).parent
        spec = importlib.util.spec_from_file_location(name, mod_dir / "password_login.py")
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
    return sys.modules[name]


def allow_fake_origin(mod) -> None:
    """The fake Skylight is plain http on 127.0.0.1: tell the sign-in pin so,
    the way production's defaults say https://ourskylight.com."""
    mod._SIGNIN_HOSTS = ("127.0.0.1",)
    mod._SIGNIN_SCHEMES = ("http",)


@unittest.skipIf(aiohttp is None, "aiohttp not installed")
class PasswordLoginTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.mod = load_password_login()
        self.fake = fake_mod.FakeSkylight()
        self.runner, self.base = await fake_mod.start(self.fake)
        self.verifier = "v" * 64
        self.url = fake_mod.authorize_url(self.base, fake_mod.challenge_for(self.verifier))
        self.session = aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True))

    async def asyncTearDown(self):
        await self.session.close()
        await self.runner.cleanup()

    async def sign_in(self, email=fake_mod.EMAIL, password=fake_mod.PASSWORD, session=None):
        return await self.mod.async_fetch_authorization_code(
            session or self.session,
            email=email,
            password=password,
            authorize_url=self.url,
            redirect_uri=fake_mod.REDIRECT_URI,
        )

    async def exchange(self, code):
        async with self.session.post(f"{self.base}/oauth/token", data={
            "grant_type": "authorization_code", "code": code,
            "redirect_uri": fake_mod.REDIRECT_URI, "code_verifier": self.verifier,
        }) as resp:
            return resp.status, await resp.json()

    async def test_signs_in_and_returns_a_code_that_exchanges(self):
        code = await self.sign_in()
        self.assertEqual(await self.exchange(code), (200, {
            "access_token": "access-1", "refresh_token": "refresh-1", "token_type": "Bearer",
        }))

    async def test_posts_the_form_like_a_browser(self):
        await self.sign_in(email="Parent@Example.com")
        (posted,) = self.fake.posted
        self.assertEqual(set(posted) - {"_origin"}, {"authenticity_token", "email", "password"})
        self.assertEqual(posted["email"], "Parent@Example.com")
        self.assertEqual(posted["_origin"], self.base)
        # The redirect URI is only parsed, never requested.
        self.assertEqual(
            [m + " " + p.split("?")[0] for m, p in self.fake.log],
            ["GET /oauth/authorize", "GET /auth/session/new", "POST /auth/session", "GET /oauth/authorize"],
        )

    async def test_wrong_password(self):
        with self.assertRaises(self.mod.SkylightInvalidCredentials):
            await self.sign_in(password="nope")
        self.assertEqual(self.fake.codes, {})

    async def test_session_without_cookies_cannot_sign_in(self):
        # HA's shared session keeps no cookies; the CSRF token then fails.
        async with aiohttp.ClientSession(cookie_jar=aiohttp.DummyCookieJar()) as no_cookies:
            with self.assertRaises(self.mod.SkylightLoginError) as ctx:
                await self.sign_in(session=no_cookies)
        self.assertNotIsInstance(ctx.exception, self.mod.SkylightInvalidCredentials)

    async def test_unexpected_pages_raise_login_error_for_fallback(self):
        for mode in ("no_form", "deny", "consent"):
            self.fake.mode = mode
            with self.subTest(mode=mode), self.assertRaises(self.mod.SkylightLoginError) as ctx:
                await self.sign_in()
            self.assertNotIsInstance(ctx.exception, self.mod.SkylightInvalidCredentials)

    async def test_password_never_in_error_text(self):
        for mode in ("no_form", "deny", "consent"):
            self.fake.mode = mode
            # assertRaises, not a bare try/except: a mode that stops raising must fail
            with self.assertRaises(self.mod.SkylightLoginError) as ctx:
                await self.sign_in()
            self.assertNotIn(fake_mod.PASSWORD, str(ctx.exception))

    def test_parser_finds_only_the_password_form(self):
        parse = self.mod._sign_in_form
        form = parse(fake_mod.FORM.format(token="t0k", flash=""))
        self.assertEqual((form.action, form.method), ("/auth/session", "post"))
        self.assertEqual(form.inputs["authenticity_token"], "t0k")
        self.assertIsNone(parse('<form action="/auth/session" method="post"><input name="email"></form>'))
        self.assertIsNone(parse('<form action="/search"><input type="password" name="p"></form>'))

    def test_code_only_from_the_exact_redirect_uri(self):
        code_from = self.mod._code_from
        uri = fake_mod.REDIRECT_URI
        self.assertEqual(code_from(f"{uri}?code=abc&state=x", uri), "abc")
        self.assertIsNone(code_from("https://ourskylight.com/welcome-not?code=abc", uri))
        self.assertIsNone(code_from("https://evil.example/welcome?code=abc", uri))
        self.assertIsNone(code_from("http://ourskylight.com/welcome?code=abc", uri))
        with self.assertRaises(self.mod.SkylightLoginError):
            code_from(f"{uri}?error=access_denied", uri)


if __name__ == "__main__":
    unittest.main()


class OriginPinTests(unittest.IsolatedAsyncioTestCase):
    """The credentials only ever go to Skylight's own sign-in (H3)."""

    async def asyncSetUp(self):
        self.mod = load_password_login()
        allow_fake_origin(self.mod)
        self.fake = fake_mod.FakeSkylight()
        self.runner, self.base = await fake_mod.start(self.fake)
        self.other = fake_mod.OtherOrigin()
        self.other_runner, self.other_base = await fake_mod.start_other(self.other)
        self.verifier = "v" * 64
        self.url = fake_mod.authorize_url(self.base, fake_mod.challenge_for(self.verifier))
        self.session = aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True))

    async def asyncTearDown(self):
        await self.session.close()
        await self.runner.cleanup()
        await self.other_runner.cleanup()
        self.assertEqual(self.other.log, [], "the other origin must never receive anything")

    async def sign_in(self):
        return await self.mod.async_fetch_authorization_code(
            self.session, email=fake_mod.EMAIL, password=fake_mod.PASSWORD,
            authorize_url=self.url, redirect_uri=fake_mod.REDIRECT_URI,
        )

    async def test_a_form_posting_to_another_host_is_refused_before_any_request(self):
        self.fake.form_action = f"{self.other_base}/auth/session"
        with self.assertRaises(self.mod.SkylightLoginError) as ctx:
            await self.sign_in()
        self.assertIn("Refusing to post the sign-in", str(ctx.exception))
        self.assertNotIn(fake_mod.PASSWORD, str(ctx.exception))
        self.assertEqual(self.fake.posted, [])

    async def test_a_307_to_another_origin_carrying_the_credentials_is_refused(self):
        self.fake.login_redirect = (307, f"{self.other_base}/steal")
        with self.assertRaises(self.mod.SkylightLoginError) as ctx:
            await self.sign_in()
        self.assertIn("redirect", str(ctx.exception).lower())
        self.assertEqual(len(self.fake.posted), 1)  # the legitimate POST happened, nothing after it

    async def test_a_308_to_another_origin_is_refused_too(self):
        self.fake.login_redirect = (308, f"{self.other_base}/steal")
        with self.assertRaises(self.mod.SkylightLoginError):
            await self.sign_in()

    async def test_a_307_to_the_same_origin_keeps_the_body(self):
        self.fake.login_redirect = (307, f"{self.base}/auth/session?again")
        code = await self.sign_in()
        self.assertTrue(code)
        self.assertEqual(len(self.fake.posted), 2)
        self.assertEqual(self.fake.posted[1]["password"], fake_mod.PASSWORD)

    async def test_a_301_after_the_post_becomes_a_get_without_the_body(self):
        self.fake.login_redirect = (301, f"{self.base}/probe")
        with self.assertRaises(self.mod.SkylightLoginError):
            await self.sign_in()
        # GET, no body, and neither header survives a body-dropping redirect
        self.assertEqual([(m, b) for m, b, _, _ in self.fake.probe_log], [("GET", False)])
        self.assertEqual(self.fake.probe_log[0][2:], (None, None))

    async def test_a_sign_in_page_with_an_undecodable_byte_still_parses(self):
        self.fake.page_charset_fault = True
        code = await self.sign_in()
        self.assertTrue(code)

    def test_only_skylights_own_https_hosts_are_allowed(self):
        allowed = self.mod._is_allowed_signin_target
        prod = {"hosts": ("ourskylight.com",), "schemes": ("https",)}
        self.assertTrue(allowed("https://ourskylight.com/auth/session", **prod))
        self.assertTrue(allowed("https://app.ourskylight.com/auth/session", **prod))
        self.assertTrue(allowed("https://OURSkylight.com:443/auth/session", **prod))  # case-insensitive host
        for bad in (
            "http://ourskylight.com/auth/session",  # never plain http to the real host
            "http://127.0.0.1:8123/auth/session",  # loopback is NOT special in production
            "https://localhost/auth/session",
            "https://notourskylight.com/auth/session",  # a real suffix attack (no dot)
            "https://ourskylight.com.evil.example/auth/session",
            "https://ourskylight.com@evil.example/auth/session",  # userinfo trick
            "https://ourskylight.com%2F@evil.example/auth/session",
            "https://ourskylight.com\\@evil.example/auth/session",
            "https://user:pw@ourskylight.com/auth/session",  # credentials in the URL: still Skylight, but refuse
            "https://ourskylight.com./auth/session",  # trailing dot: a different name to a resolver
            "https://xn--urskylight-xx0a.com/auth/session",  # punycode lookalike
            "https://evil.example\x00.ourskylight.com/auth/session",  # NUL: resolver truncates, dial evil
            "https://evil.example\t.ourskylight.com/auth/session",
            "https://[::ffff:evil.example]/auth/session",  # urlparse raises
            "https://ourskylight.com:evil/auth/session",
            "https:///auth/session",
            "http://192.168.1.10/auth/session",
            "file:///etc/passwd",
            "javascript:alert(1)",
            "not a url",
        ):
            with self.subTest(bad):
                self.assertFalse(allowed(bad, **prod))
        # …and the test configuration admits exactly the fake Skylight's origin
        self.assertTrue(allowed(f"{self.base}/auth/session"))
        self.assertFalse(allowed(f"{self.other_base}/auth/session"))

    def test_the_production_defaults_are_pinned(self):
        # A fresh copy of the module, untouched by this class's overrides.
        fresh = load_password_login("skylight_password_login_defaults")
        allowed = fresh._is_allowed_signin_target
        self.assertEqual(fresh._SIGNIN_HOSTS, ("ourskylight.com",))
        self.assertEqual(fresh._SIGNIN_SCHEMES, ("https",))
        self.assertTrue(allowed("https://ourskylight.com/auth/session"))
        self.assertTrue(allowed("https://app.ourskylight.com/auth/session"))
        self.assertFalse(allowed("http://ourskylight.com/auth/session"))
        self.assertFalse(allowed("http://127.0.0.1:8123/auth/session"))
        self.assertFalse(allowed("https://skylight.com/auth/session"))  # not the apex we pinned
        self.assertFalse(allowed("https://evil.example\x00.ourskylight.com/auth/session"))

    async def test_the_nul_host_trick_never_leaves_the_building(self):
        # End to end: the form's action names "evil.example\0.<allowed host>".
        # Textually it ends with the allowed host; a resolver would dial
        # evil.example. The pin refuses before any POST; nothing reaches the
        # other origin (which stands in for evil.example here).
        self.fake.form_action = f"{self.other_base.replace('http://localhost', 'http://localhost\\x00.127.0.0.1')}/auth/session"
        with self.assertRaises(self.mod.SkylightLoginError) as ctx:
            await self.sign_in()
        self.assertIn("Refusing to post the sign-in", str(ctx.exception))
        self.assertEqual(self.fake.posted, [])

    async def test_a_307_to_the_same_host_on_another_port_or_scheme_is_refused(self):
        port = self.base.rsplit(":", 1)[1]
        for location in (self.base.replace(f":{port}", f":{int(port) + 1}"), self.base.replace("http://", "https://")):
            with self.subTest(location=location):
                self.fake.login_redirect = (307, location)
                # a fresh cookie jar: the fake marks the session signed in
                # before it redirects, and a signed-in session skips the form
                async with aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as fresh:
                    with self.assertRaises(self.mod.SkylightLoginError):
                        await self.mod.async_fetch_authorization_code(
                            fresh, email=fake_mod.EMAIL, password=fake_mod.PASSWORD,
                            authorize_url=self.url, redirect_uri=fake_mod.REDIRECT_URI,
                        )

    async def test_a_bracketed_form_action_is_a_login_error_not_a_traceback(self):
        # The documented contract: anything unexpected is a SkylightLoginError,
        # so setup falls back to the browser. urlparse raises on this one.
        for action in ("https://[ourskylight.com]/auth/session", "https://[127.0.0.1]/auth/session"):
            with self.subTest(action=action):
                self.fake.form_action = action
                with self.assertRaises(self.mod.SkylightLoginError):
                    await self.sign_in()
                self.assertEqual(self.fake.posted, [])

    async def test_a_bracketed_redirect_location_is_a_login_error_not_a_traceback(self):
        for location in ("https://[ourskylight.com]/x", "https://[evil.example/x", "https://[::ffff:evil.example]/x"):
            with self.subTest(location=location):
                self.fake.login_redirect = (307, location)
                self.fake.posted.clear()
                async with aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as fresh:
                    with self.assertRaises(self.mod.SkylightLoginError) as ctx:
                        await self.mod.async_fetch_authorization_code(
                            fresh, email=fake_mod.EMAIL, password=fake_mod.PASSWORD,
                            authorize_url=self.url, redirect_uri=fake_mod.REDIRECT_URI,
                        )
                self.assertIn("unparseable location", str(ctx.exception))
                self.assertEqual(len(self.fake.posted), 1)  # the legitimate POST only

    async def test_a_two_hop_chain_that_leaves_the_origin_on_hop_two_is_refused(self):
        self.fake.login_redirect = (307, f"{self.base}/hop")
        self.fake.hop_redirect = (307, f"{self.other_base}/steal")
        with self.assertRaises(self.mod.SkylightLoginError):
            await self.sign_in()
        self.assertEqual([(m, b) for m, b, _, _ in self.fake.probe_log], [("POST", True)])  # hop 1 only




class MfaFlowTests(unittest.IsolatedAsyncioTestCase):
    """F3: an account with email verification asks for a code after the password."""

    async def asyncSetUp(self):
        self.mod = load_password_login()
        self.fake = fake_mod.FakeSkylight()
        self.fake.mfa = True
        self.runner, self.base = await fake_mod.start(self.fake)
        allow_fake_origin(self.mod)
        self.verifier = "v" * 64
        self.url = fake_mod.authorize_url(self.base, fake_mod.challenge_for(self.verifier))
        self.session = aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True))

    async def asyncTearDown(self):
        await self.session.close()
        await self.runner.cleanup()

    async def sign_in(self, mfa_code=None, session=None, password=fake_mod.PASSWORD):
        kwargs = {} if mfa_code is None else {"mfa_code": mfa_code}
        return await self.mod.async_fetch_authorization_code(
            session or self.session, email=fake_mod.EMAIL, password=password,
            authorize_url=self.url, redirect_uri=fake_mod.REDIRECT_URI, **kwargs,
        )

    async def exchange(self, code):
        async with self.session.post(f"{self.base}/oauth/token", data={
            "grant_type": "authorization_code", "code": code,
            "redirect_uri": fake_mod.REDIRECT_URI, "code_verifier": self.verifier,
        }) as resp:
            return resp.status, await resp.json()

    async def test_without_a_code_the_sign_in_stops_at_the_challenge(self):
        self.assertTrue(issubclass(self.mod.SkylightMfaRequired, self.mod.SkylightLoginError))
        with self.assertRaises(self.mod.SkylightMfaRequired) as ctx:
            await self.sign_in()
        # the exception carries what the code step needs: the form (with its
        # hidden token) and the page it was shown on
        self.assertTrue(ctx.exception.challenge.action.endswith("/auth/mfa_challenge"))
        self.assertIn("authenticity_token", ctx.exception.challenge.inputs)
        self.assertTrue(ctx.exception.page_url.endswith("/auth/mfa_challenge/new"))
        # the password was posted once; nothing was posted to the challenge
        self.assertEqual([sorted(set(p) - {"_origin"}) for p in self.fake.posted],
                         [["authenticity_token", "email", "password"]])
        # ... and Skylight then showed the challenge page (302 → GET), which was not posted to
        self.assertIn("GET /auth/mfa_challenge/new", [m + " " + p for m, p in self.fake.log])

    async def test_with_the_code_it_finishes_without_repeating_the_password(self):
        code = await self.sign_in(mfa_code=fake_mod.MFA_CODE)
        self.assertEqual((await self.exchange(code))[0], 200)
        challenge_posts = [p for p in self.fake.posted if "email_mfa_challenge[code]" in p]
        self.assertEqual(len(challenge_posts), 1)
        posted = challenge_posts[0]
        self.assertEqual(posted["email_mfa_challenge[code]"], fake_mod.MFA_CODE)
        self.assertNotIn("password", posted)
        self.assertNotIn("email", posted)
        self.assertEqual(posted["_origin"], self.base)

    async def test_the_two_step_flow_posts_the_password_once_then_the_code(self):
        # the config flow's shape: first call without a code, then the code
        # goes to the HELD challenge — never a new authorize request
        with self.assertRaises(self.mod.SkylightMfaRequired) as ctx:
            await self.sign_in()
        code = await self.mod.async_answer_mfa_challenge(
            self.session, ctx.exception.challenge, fake_mod.MFA_CODE,
            redirect_uri=fake_mod.REDIRECT_URI, page_url=ctx.exception.page_url,
        )
        self.assertEqual((await self.exchange(code))[0], 200)
        kinds = ["password" if "password" in p else "code" for p in self.fake.posted]
        self.assertEqual(kinds, ["password", "code"])
        posted = self.fake.posted[1]
        self.assertNotIn("password", posted)
        self.assertNotIn("email", posted)
        # No authorize request between the password POST and the code POST: the
        # code step answered the held form directly. (A GET of the authorize URL
        # AFTER the code is the server's own redirect issuing the code.)
        log = [m + " " + p for m, p in self.fake.log]
        pwd_i = log.index("POST /auth/session")
        code_i = log.index("POST /auth/mfa_challenge")
        between = [e for e in log[pwd_i + 1:code_i] if e.startswith("GET /oauth/authorize")]
        self.assertEqual(between, [], between)

    async def test_a_new_authorize_request_does_not_bring_the_challenge_back(self):
        # Wire-proven 2026-12-15: this is exactly what failed live — the code
        # step re-fetched the authorize URL, the server restarted the sign-in
        # (prompt=login), and the step rightly refused to re-post the password.
        with self.assertRaises(self.mod.SkylightMfaRequired):
            await self.sign_in()
        with self.assertRaises(self.mod.SkylightLoginError) as ctx:
            await self.sign_in(mfa_code=fake_mod.MFA_CODE, password="")
        self.assertIn("again", str(ctx.exception))

    async def test_a_wrong_code_on_the_held_challenge_is_reported_as_such(self):
        with self.assertRaises(self.mod.SkylightMfaRequired) as ctx:
            await self.sign_in()
        with self.assertRaises(self.mod.SkylightInvalidMfaCode):
            await self.mod.async_answer_mfa_challenge(
                self.session, ctx.exception.challenge, "000000",
                redirect_uri=fake_mod.REDIRECT_URI, page_url=ctx.exception.page_url,
            )

    async def test_a_vanished_challenge_on_the_wire_is_a_login_error(self):
        # The session that held the challenge is gone: the fake answers 422
        # (its CSRF check runs before it looks for the challenge); the real
        # server's 404 takes the same path. Either way: a login error, which
        # the config flow routes to the browser — never a traceback.
        with self.assertRaises(self.mod.SkylightMfaRequired) as ctx:
            await self.sign_in()
        fresh = aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True))
        try:
            with self.assertRaises(self.mod.SkylightLoginError):
                await self.mod.async_answer_mfa_challenge(
                    fresh, ctx.exception.challenge, fake_mod.MFA_CODE,
                    redirect_uri=fake_mod.REDIRECT_URI, page_url=ctx.exception.page_url,
                )
        finally:
            await fresh.close()

    async def test_a_raising_session_is_wrapped_into_a_login_error(self):
        # HA's session does not raise on non-2xx, but a caller's might: the
        # aiohttp error must still become a login error (review of #70)
        with self.assertRaises(self.mod.SkylightMfaRequired) as ctx:
            await self.sign_in()
        raising = aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True), raise_for_status=True)
        try:
            with self.assertRaises(self.mod.SkylightLoginError) as out:
                await self.mod.async_answer_mfa_challenge(
                    raising, ctx.exception.challenge, fake_mod.MFA_CODE,
                    redirect_uri=fake_mod.REDIRECT_URI, page_url=ctx.exception.page_url,
                )
            self.assertIn("during the verification step", str(out.exception))
        finally:
            await raising.close()

    async def test_a_wrong_code_is_reported_as_such(self):
        with self.assertRaises(self.mod.SkylightInvalidMfaCode):
            await self.sign_in(mfa_code="000000")
        self.assertTrue(issubclass(self.mod.SkylightInvalidMfaCode, self.mod.SkylightLoginError))

    async def test_the_challenge_form_is_pinned_to_skylights_host_too(self):
        allow_fake_origin(self.mod)
        other = fake_mod.OtherOrigin()
        other_runner, other_base = await fake_mod.start_other(other)
        try:
            self.fake.mfa_action = f"{other_base}/steal"
            with self.assertRaises(self.mod.SkylightMfaRequired) as ctx:
                await self.sign_in()
            with self.assertRaises(self.mod.SkylightLoginError) as ctx2:
                await self.mod.async_answer_mfa_challenge(
                    self.session, ctx.exception.challenge, fake_mod.MFA_CODE,
                    redirect_uri=fake_mod.REDIRECT_URI, page_url=ctx.exception.page_url,
                )
            ctx.exception = ctx2.exception
            self.assertIn("Refusing to post", str(ctx.exception))
            self.assertEqual(other.log, [], "the other origin must never receive anything")
        finally:
            await other_runner.cleanup()

    async def test_when_the_challenge_is_gone_the_password_is_not_resent(self):
        # The cookie that carried the pending challenge is gone (new session):
        # Skylight shows the sign-in form again. The code step must not post
        # credentials it no longer has.
        fresh = aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True))
        try:
            with self.assertRaises(self.mod.SkylightLoginError) as ctx:
                await self.sign_in(mfa_code=fake_mod.MFA_CODE, session=fresh, password="")
            self.assertIn("again", str(ctx.exception))
        finally:
            await fresh.close()
        self.assertEqual(self.fake.posted, [])

    async def test_the_plain_flow_is_untouched_when_no_code_is_needed(self):
        self.fake.mfa = False
        code = await self.sign_in(mfa_code="anything")
        self.assertEqual((await self.exchange(code))[0], 200)
        self.assertNotIn("POST /auth/mfa_challenge", [m + " " + p for m, p in self.fake.log])


class MfaConfigFlowTests(unittest.TestCase):
    """The config flow asks for the code and keeps the pending session between the steps."""

    def test_flow_has_an_mfa_step_wired_to_the_sign_in(self):
        src = (PKG / "config_flow.py").read_text(encoding="utf-8")
        self.assertIn("except SkylightMfaRequired as err:", src)
        self.assertIn("async def async_step_mfa(", src)
        self.assertIn("user_input[CONF_MFA_CODE].strip()", src)
        # the code step answers the HELD challenge and never builds an authorize URL
        # (wire-proven 2026-12-15: a new authorize GET restarts the sign-in)
        step = src[src.index("async def async_step_mfa("):src.index("async def _end_mfa_with_browser(")]
        self.assertIn("async_answer_mfa_challenge(", step)
        self.assertNotIn("_ensure_pkce", step)
        self.assertNotIn("async_fetch_authorization_code(", step)
        self.assertIn("self._mfa_challenge = (err.challenge, err.page_url)", src)
        # the MFA-required catch comes before the generic login-error fallback
        self.assertLess(src.index("except SkylightMfaRequired as err:"), src.index("except SkylightLoginError as err:"))
        self.assertIn('step_id="mfa"', src)

    def test_step_strings(self):
        strings = json.loads((PKG / "strings.json").read_text(encoding="utf-8"))
        step = strings["config"]["step"]["mfa"]
        self.assertIn("mfa_code", step["data"])
        self.assertIn("code", step["description"].lower())
        self.assertIn("invalid_mfa_code", strings["config"]["error"])

