"""In-process stand-in for Skylight's hosted sign-in and token endpoint.

Modelled on the live pages (Nov 2026): /oauth/authorize redirects a signed-out
browser to /auth/session/new, a server-rendered Rails form with a hidden
authenticity_token tied to the session cookie, email and password inputs, a
password-toggle button and a submit button named "button". A correct POST to
/auth/session redirects back to /oauth/authorize, which redirects to the
registered redirect URI with ?code=. A wrong password re-renders the form
(422). /oauth/token checks the PKCE verifier against the challenge.

Used by test_password_login.py; needs aiohttp.
"""
from __future__ import annotations

import base64
import hashlib
import secrets
import urllib.parse as up

from aiohttp import web

REDIRECT_URI = "https://ourskylight.com/welcome"
EMAIL = "parent@example.com"
PASSWORD = "correct horse battery staple"

FORM = """<!DOCTYPE html><html><head>
<meta name="csrf-param" content="authenticity_token" />
<meta name="csrf-token" content="{token}" /></head><body>
<h1>Log In</h1>{flash}
<form action="/auth/session" accept-charset="UTF-8" method="post">
<input type="hidden" name="authenticity_token" value="{token}" autocomplete="off" />
<label for="email">Email address</label><input type="email" name="email" id="email" />
<label for="password">Password</label><input type="password" name="password" id="password" />
<button type="button" class="goat-form-field__password-toggle" aria-label="Show password"></button>
<button name="button" type="submit">Log In</button>
</form><a href="/auth/passwords/new">Forgot password?</a></body></html>"""


MFA_CODE = "123456"

MFA_FORM = """<!DOCTYPE html><html><head>
<meta name="csrf-param" content="authenticity_token" />
<meta name="csrf-token" content="{token}" /></head><body>
<h1>Two-factor authentication</h1>{flash}
<p>We sent a verification code to your email. Enter it to continue.</p>
<form action="{action}" accept-charset="UTF-8" method="post">
<input type="hidden" name="authenticity_token" value="{token}" autocomplete="off" />
<label for="email_mfa_challenge_code">Verification code</label><input type="text" name="email_mfa_challenge[code]" id="email_mfa_challenge_code" autocomplete="one-time-code" />
<button name="button" type="submit">Verify</button>
</form></body></html>"""


def challenge_for(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


class FakeSkylight:
    """State and routes. ``mode`` switches in behaviour for edge-case tests."""

    def __init__(self) -> None:
        self.sessions: dict[str, dict] = {}
        self.codes: dict[str, dict] = {}
        self.log: list[tuple[str, str]] = []
        # knobs for the origin-pin tests
        self.form_action: str | None = None  # overrides the form's action attribute
        self.login_redirect: tuple[int, str] | None = None  # (status, location) after a POST
        self.page_charset_fault = False  # one Windows-1252 byte in the sign-in page
        self.probe_log: list[tuple[str, bool, str | None, str | None]] = []
        self.hop_redirect: tuple[int, str] | None = None  # (status, location) served by /hop
        self.posted: list[dict] = []
        self.mode = "normal"  # or: "no_form", "deny", "consent"
        # F3: email verification after the password
        self.mfa = False  # the password step is followed by a code step
        self.mfa_action: str | None = None  # overrides the challenge form's action

    def _session(self, request: web.Request) -> tuple[str, dict]:
        sid = request.cookies.get("_skylight_session")
        if sid not in self.sessions:
            sid = secrets.token_hex(8)
            self.sessions[sid] = {"token": secrets.token_urlsafe(16)}
        return sid, self.sessions[sid]

    @staticmethod
    def _with_cookie(resp: web.StreamResponse, sid: str) -> web.StreamResponse:
        resp.set_cookie("_skylight_session", sid, httponly=True, path="/")
        return resp

    async def authorize(self, request: web.Request) -> web.StreamResponse:
        self.log.append(("GET", request.path_qs))
        sid, sess = self._session(request)
        q = request.query
        if q.get("client_id") != "skylight-mobile" or q.get("redirect_uri") != REDIRECT_URI:
            return web.Response(status=400, text="The redirect uri included is not valid.")
        # Wire-proven 2026-12-15: a NEW authorize request while a challenge is
        # pending does NOT bring the challenge back — prompt=login restarts the
        # sign-in. The pending challenge stays answerable only by POSTing the
        # code to /auth/mfa_challenge on the same session.
        if not sess.get("user") or (q.get("prompt") == "login" and not sess.get("fresh")):
            sess["return_to"] = request.path_qs
            sess.pop("user", None)
            raise self._with_cookie(web.HTTPFound("/auth/session/new"), sid)
        sess.pop("fresh", None)
        if self.mode == "deny":
            raise web.HTTPFound(f"{REDIRECT_URI}?error=access_denied")
        if self.mode == "consent":
            return web.Response(content_type="text/html", text=(
                '<form action="/oauth/authorize" method="post">'
                '<input type="hidden" name="client_id" value="skylight-mobile">'
                '<button>Authorize</button></form>'))
        code = secrets.token_urlsafe(12)
        self.codes[code] = {"challenge": q.get("code_challenge"), "user": sess["user"]}
        raise web.HTTPFound(f"{REDIRECT_URI}?code={code}")

    async def login_form(self, request: web.Request) -> web.StreamResponse:
        self.log.append(("GET", request.path_qs))
        sid, sess = self._session(request)
        if self.mode == "no_form":
            return self._with_cookie(web.Response(content_type="text/html", text="<p>Down for maintenance</p>"), sid)
        html = FORM.format(token=sess["token"], flash="")
        if self.form_action is not None:
            html = html.replace('action="/auth/session"', f'action="{self.form_action}"')
        if self.page_charset_fault:
            # a LONE 0x92 byte (Windows-1252 smart quote) inside a page declared
            # utf-8: valid for the parser to see, invalid for strict decoding
            body = html.replace("<body>", "<body><!-- \u2019 -->").encode("utf-8").replace("\u2019".encode("utf-8"), b"\x92")
            return self._with_cookie(
                web.Response(body=body, content_type="text/html", charset="utf-8"), sid
            )
        return self._with_cookie(web.Response(content_type="text/html", text=html), sid)

    async def login(self, request: web.Request) -> web.StreamResponse:
        self.log.append(("POST", request.path_qs))
        sid, sess = self._session(request)
        form = await request.post()
        self.posted.append({**form, "_origin": request.headers.get("Origin")})
        if form.get("authenticity_token") != sess["token"]:
            # Rails: InvalidAuthenticityToken.
            return web.Response(status=422, text="The change you wanted was rejected.")
        if form.get("email", "").lower() != EMAIL or form.get("password") != PASSWORD:
            return web.Response(
                status=422,
                content_type="text/html",
                text=FORM.format(token=sess["token"], flash="<p>Invalid email or password.</p>"),
            )
        if self.mfa:
            # the account has email verification on: the password is right,
            # but Skylight wants the emailed code before it signs anyone in
            sess["awaiting_mfa"] = True
            raise self._with_cookie(web.HTTPFound("/auth/mfa_challenge/new"), sid)
        sess["user"] = EMAIL
        sess["fresh"] = True
        if self.login_redirect is not None:
            status, location = self.login_redirect
            self.login_redirect = None  # redirect only once, like a real login would
            # a raw header, not an HTTPException: aiohttp validates a redirect
            # exception's Location, and the tests need to send malformed ones
            return web.Response(status=status, headers={"Location": location})
        raise web.HTTPFound(sess.pop("return_to", "/"))

    def _mfa_page(self, sess: dict, flash: str = "") -> str:
        action = self.mfa_action if self.mfa_action is not None else "/auth/mfa_challenge"
        return MFA_FORM.format(token=sess["token"], flash=flash, action=action)

    async def mfa_form(self, request: web.Request) -> web.StreamResponse:
        self.log.append(("GET", request.path_qs))
        sid, sess = self._session(request)
        return self._with_cookie(
            web.Response(content_type="text/html", text=self._mfa_page(sess)), sid
        )

    async def mfa_verify(self, request: web.Request) -> web.StreamResponse:
        self.log.append(("POST", request.path_qs))
        sid, sess = self._session(request)
        form = await request.post()
        self.posted.append({**form, "_origin": request.headers.get("Origin")})
        if form.get("authenticity_token") != sess["token"]:
            return web.Response(status=422, text="The change you wanted was rejected.")
        if not sess.get("awaiting_mfa"):
            return web.Response(status=404, text="Not found")
        if form.get("email_mfa_challenge[code]") != MFA_CODE:
            return self._with_cookie(
                web.Response(
                    status=200,
                    content_type="text/html",
                    text=self._mfa_page(sess, flash="<p>Invalid verification code.</p>"),
                ),
                sid,
            )
        sess.pop("awaiting_mfa", None)
        sess["user"] = EMAIL
        sess["fresh"] = True
        raise self._with_cookie(web.HTTPFound(sess.pop("return_to", "/")), sid)

    async def token(self, request: web.Request) -> web.Response:
        form = await request.post()
        entry = self.codes.pop(form.get("code"), None)
        if (
            entry is None
            or form.get("grant_type") != "authorization_code"
            or form.get("redirect_uri") != REDIRECT_URI
            or challenge_for(form.get("code_verifier", "")) != entry["challenge"]
        ):
            return web.json_response({"error": "invalid_grant"}, status=400)
        return web.json_response(
            {"access_token": "access-1", "refresh_token": "refresh-1", "token_type": "Bearer"}
        )

    async def frames(self, request: web.Request) -> web.Response:
        return web.json_response(
            {"data": [{"id": "4242", "type": "frame", "attributes": {"name": "Family"}}]}
        )

    async def probe(self, request: web.Request) -> web.Response:
        self.probe_log.append(
            (request.method, bool(await request.read()), request.headers.get("Origin"), request.headers.get("Referer"))
        )
        # second hop of a redirect chain: /hop 307s wherever the test says
        if request.path == "/hop" and self.hop_redirect is not None:
            _status, location = self.hop_redirect
            self.hop_redirect = None
            raise web.HTTPTemporaryRedirect(location)
        return web.Response(text="probe")

    def app(self) -> web.Application:
        app = web.Application()
        app.router.add_route("*", "/probe", self.probe)
        app.router.add_route("*", "/hop", self.probe)
        app.router.add_get("/oauth/authorize", self.authorize)
        app.router.add_get("/auth/session/new", self.login_form)
        app.router.add_post("/auth/session", self.login)
        app.router.add_post("/oauth/token", self.token)
        app.router.add_get("/auth/mfa_challenge/new", self.mfa_form)
        app.router.add_post("/auth/mfa_challenge", self.mfa_verify)
        app.router.add_get("/api/frames", self.frames)
        return app


class OtherOrigin:
    """A second server standing in for a host that must never receive anything."""

    def __init__(self) -> None:
        self.log: list[tuple[str, str, bool]] = []

    async def catch_all(self, request: web.Request) -> web.Response:
        self.log.append((request.method, request.path_qs, bool(await request.read())))
        return web.Response(text="gotcha")

    def app(self) -> web.Application:
        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", self.catch_all)
        return app


async def start_other(other: OtherOrigin) -> tuple[web.AppRunner, str]:
    # Binds loopback but is addressed as "localhost", so its origin differs
    # from the fake Skylight's (127.0.0.1) by host name.
    runner = web.AppRunner(other.app())
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    return runner, f"http://localhost:{site._server.sockets[0].getsockname()[1]}"


async def start(fake: FakeSkylight) -> tuple[web.AppRunner, str]:
    runner = web.AppRunner(fake.app())
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    return runner, f"http://127.0.0.1:{port}"


def authorize_url(base: str, challenge: str) -> str:
    return f"{base}/oauth/authorize?" + up.urlencode({
        "client_id": "skylight-mobile",
        "response_type": "code",
        "scope": "everything",
        "redirect_uri": REDIRECT_URI,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "prompt": "login",
    })
