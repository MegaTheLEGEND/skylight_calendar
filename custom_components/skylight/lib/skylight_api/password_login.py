"""Sign in to Skylight with an email and password, without a browser.

Skylight has no password grant: its only sign-in is the hosted page that the
OAuth authorize URL sends a browser to. This module does what the browser does,
with plain HTTP requests (over HTTPS, to Skylight's own host only):

1. GET the authorize URL. Skylight redirects to its sign-in form
   (``/auth/session/new``), a server-rendered Rails form with a CSRF token.
2. POST the email, password and token to the form's action (``/auth/session``).
3. Follow redirects back through ``/oauth/authorize`` until Skylight redirects
   to the registered redirect URI, and read ``code`` from that URL. The redirect
   URI itself is never fetched.

An account with email verification on gets a step between 2 and 3: Skylight
redirects to a challenge page (``/auth/mfa_challenge/new``) that asks for the
code it just emailed. ``async_fetch_authorization_code`` raises
``SkylightMfaRequired`` there, carrying the challenge form as it was shown;
the caller asks the user for the code and answers THAT form with
``async_answer_mfa_challenge`` on the same session. It must not call the
authorize URL again for the code: a new authorize request restarts the
sign-in and the pending challenge is gone (wire-proven 2026-12-15). The
challenge form is found by its shape — a POST form with no password field
on an mfa page — so the exact field names don't have to be known, and it is
pinned to Skylight's own host exactly like the sign-in form.

The caller exchanges the code exactly as for a code the user pasted (see
``skylight_api.exchange_authorization_code``), so PKCE, token storage and
refresh are unchanged.

The password is only sent to Skylight's own sign-in form, over HTTPS, and is
never stored or logged.

Kept free of Home Assistant imports so it can be used from any aiohttp client.
"""

from __future__ import annotations

import logging
import re as _re
import urllib.parse as _up
from html.parser import HTMLParser
from typing import Any

import aiohttp

_LOGGER = logging.getLogger(__name__)
_HOST_RE = _re.compile(r"[a-z0-9]([a-z0-9.-]*[a-z0-9])?")

_MAX_REDIRECTS = 10
# The only hosts the sign-in form may be posted to. Skylight hosts its own
# sign-in; a page that names any other action (a compromised page, a captive
# portal, a MITM) must never be handed the user's password.
_SIGNIN_HOSTS = ("ourskylight.com",)
_SIGNIN_SCHEMES = ("https",)
_TIMEOUT = aiohttp.ClientTimeout(total=20)
_SESSION_PATH = "/auth/session"
_HEADERS = {
    "Accept": "text/html,application/xhtml+xml",
    # What the captured sign-in flow sent; kept identical for wire parity.
    "User-Agent": "HomeAssistant-Skylight",
}


class SkylightLoginError(Exception):
    """Sign-in didn't go the way Skylight's page normally does.

    The page may have changed, or asked for something we can't answer (a
    captcha, a consent screen). Callers fall back to signing in in a browser.
    """


class SkylightInvalidCredentials(SkylightLoginError):
    """Skylight showed its sign-in form again: wrong email or password."""


class SkylightMfaRequired(SkylightLoginError):
    """Skylight wants the emailed verification code before it signs anyone in.

    Not a failure: the caller asks the user for the code and answers the
    challenge THIS exception carries — ``challenge`` (the form, with its
    hidden token) and ``page_url`` — with ``async_answer_mfa_challenge`` on
    the same session. Wire-proven 2026-12-15: a new authorize request never
    brings the pending challenge back (``prompt=login`` restarts the
    sign-in), so the code step must not re-fetch the authorize URL.
    """

    def __init__(self, challenge: _Form, page_url: str) -> None:
        super().__init__("Skylight asked for the emailed verification code")
        self.challenge = challenge
        self.page_url = page_url


class SkylightInvalidMfaCode(SkylightLoginError):
    """Skylight showed the challenge form again: wrong or expired code."""


class _Form:
    def __init__(self, action: str, method: str) -> None:
        self.action = action
        self.method = method
        self.inputs: dict[str, str] = {}
        self.types: set[str] = set()
        # (name, type) in document order, to pick the code field by kind
        self.typed: list[tuple[str, str]] = []


class _FormParser(HTMLParser):
    """Collect every <form> with its action, method and named inputs."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.forms: list[_Form] = []
        self._current: _Form | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr = {k: (v or "") for k, v in attrs}
        if tag == "form":
            self._current = _Form(attr.get("action", ""), attr.get("method", "get").lower())
            self.forms.append(self._current)
        elif tag == "input" and self._current is not None:
            kind = attr.get("type", "text").lower()
            self._current.types.add(kind)
            if attr.get("name"):
                self._current.inputs[attr["name"]] = attr.get("value", "")
                self._current.typed.append((attr["name"], kind))

    def handle_endtag(self, tag: str) -> None:
        if tag == "form":
            self._current = None


def _sign_in_form(html: str) -> _Form | None:
    """The form that posts to /auth/session with a password field, if any."""
    parser = _FormParser()
    parser.feed(html)
    for form in parser.forms:
        try:
            path = _up.urlparse(form.action).path
        except ValueError:
            # A bracketed or otherwise unparseable action is not Skylight's
            # sign-in form; a bare ValueError here would escape as a traceback
            # instead of the documented browser fallback.
            continue
        if path.rstrip("/") == _SESSION_PATH and "password" in form.types:
            return form
    return None


def _mfa_form(html: str, page_url: str) -> _Form | None:
    """The verification-code form, if the page is Skylight's challenge.

    Found by shape, not by field names we have not observed: a POST form with
    no password field, on a page or posting to a path that says ``mfa``.
    """
    parser = _FormParser()
    parser.feed(html)
    try:
        page_path = _up.urlparse(page_url).path.lower()
    except ValueError:
        return None
    for form in parser.forms:
        # It must have somewhere to type the code: a "resend code" form on the
        # same page is not the challenge.
        if form.method != "post" or "password" in form.types or _code_field(form) is None:
            continue
        try:
            path = _up.urlparse(form.action).path.lower()
        except ValueError:
            continue
        if "mfa" in path or "mfa" in page_path:
            return form
    return None


def _code_field(form: _Form) -> str | None:
    """The input the user types the code into: the one that is not hidden or a button."""
    preferred = {"text", "tel", "number", "otp", "one-time-code", "search"}
    for name, kind in form.typed:
        if kind in preferred:
            return name
    for name, kind in form.typed:
        if kind not in ("hidden", "submit", "button", "reset", "checkbox", "radio", "password"):
            return name
    return None


def _code_from(location: str, redirect_uri: str) -> str | None:
    """The code from a redirect to ``redirect_uri``, or None if it isn't one."""
    target = _up.urlparse(location)
    expected = _up.urlparse(redirect_uri)
    if (target.scheme, target.netloc, target.path) != (
        expected.scheme,
        expected.netloc,
        expected.path,
    ):
        return None
    query = _up.parse_qs(target.query)
    if "error" in query:
        raise SkylightLoginError(f"Skylight refused the sign-in: {query['error'][0]}")
    code = query.get("code", [None])[0]
    if not code:
        raise SkylightLoginError("Skylight redirected back without a code")
    return code


def _signin_refusal(url: str, hosts: tuple[str, ...], schemes: tuple[str, ...]) -> str | None:
    """Why ``url`` may not receive the sign-in, or ``None`` if it may.

    Total: every parse failure is a refusal. The host must be plain ASCII
    letters, digits, dots and hyphens — a NUL byte in the authority would pass
    a textual suffix check while the resolver truncates at the NUL and dials
    the attacker's host.
    """
    if any(ch in url for ch in "\x00\t\r\n"):
        # urllib strips tab/CR/LF from the authority before we look at it; a
        # NUL it keeps, but a resolver truncates at it. Any of these in the
        # URL means the name we check is not the name that gets dialled.
        return "a URL with control characters"
    try:
        parts = _up.urlparse(url)
        host = (parts.hostname or "").lower()
        _ = parts.port  # raises on a bad port: refuse here, not inside aiohttp
    except ValueError:
        return "an unparseable URL"
    if parts.scheme not in schemes:
        return f"scheme {parts.scheme or '(none)'}"
    if parts.username is not None or parts.password is not None:
        return "a URL with credentials in it"
    if not _HOST_RE.fullmatch(host):
        return "a host name with unexpected characters"
    if not any(host == allowed or host.endswith("." + allowed) for allowed in hosts):
        return "an unexpected host"
    return None


def _is_allowed_signin_target(
    url: str, hosts: tuple[str, ...] | None = None, schemes: tuple[str, ...] | None = None
) -> bool:
    """Whether ``url`` is Skylight's own hosted sign-in.

    HTTPS on Skylight's domain or a subdomain — nothing over plain HTTP, no
    other host, no userinfo in the URL, and nothing a resolver would read
    differently than we do. The offline tests pass their own host and scheme.
    """
    return _signin_refusal(
        url,
        _SIGNIN_HOSTS if hosts is None else hosts,
        _SIGNIN_SCHEMES if schemes is None else schemes,
    ) is None


def _same_origin(a: str, b: str) -> bool:
    pa, pb = _up.urlparse(a), _up.urlparse(b)
    return (pa.scheme, pa.netloc) == (pb.scheme, pb.netloc)


async def _follow(
    session: aiohttp.ClientSession,
    method: str,
    url: str,
    redirect_uri: str,
    **kwargs: Any,
) -> tuple[str | None, str, str]:
    """Request ``url`` and follow redirects by hand.

    Returns ``(code, final_url, body)``. ``code`` is set as soon as a redirect
    points at ``redirect_uri``, which is never requested. Otherwise the final
    page's URL and HTML are returned.

    A 307/308 re-sends the body, so it is only followed when it stays on the
    same origin (scheme, host and port): the sign-in POST carries the user's
    password and must never be forwarded elsewhere — not even to another
    Skylight subdomain, which the real flow never does; if it ever did, the
    browser fallback covers it. 301/302/303 drop the body (as browsers do
    after a POST).
    """
    headers: dict[str, str] = dict(_HEADERS)
    headers.update(kwargs.pop("headers", {}) or {})
    for _ in range(_MAX_REDIRECTS):
        async with session.request(
            method,
            url,
            allow_redirects=False,
            timeout=_TIMEOUT,
            headers=headers,
            **kwargs,
        ) as resp:
            if resp.status in (301, 302, 303, 307, 308):
                location = resp.headers.get("Location")
                if not location:
                    raise SkylightLoginError(f"HTTP {resp.status} without a Location")
                try:
                    location = _up.urljoin(str(resp.url), location)
                    code = _code_from(location, redirect_uri)
                except ValueError as err:
                    # A bracketed or otherwise unparseable Location. Say so as
                    # a sign-in error so the browser fallback still triggers.
                    raise SkylightLoginError(
                        f"HTTP {resp.status} redirect to an unparseable location"
                    ) from err
                if code:
                    return code, location, ""
                carries_body = "data" in kwargs
                if (
                    resp.status in (307, 308)
                    and carries_body
                    and not _same_origin(location, str(resp.url))
                ):
                    raise SkylightLoginError(
                        "Refusing to forward the sign-in to another host "
                        f"on a {resp.status} redirect"
                    )
                # As a browser does, a 301/302/303 after a POST becomes a GET.
                if resp.status in (301, 302, 303):
                    method = "GET"
                    kwargs.pop("data", None)
                    headers = dict(_HEADERS)
                url = location
                continue
            body = await resp.text(errors="replace")
            return None, str(resp.url), body
    raise SkylightLoginError("Too many redirects during sign-in")


def _refusal_for(action: str) -> SkylightLoginError | None:
    """Why ``action`` may not receive a sign-in form, as the error to raise."""
    reason = _signin_refusal(action, _SIGNIN_HOSTS, _SIGNIN_SCHEMES)
    if reason is None:
        return None
    # Never hand a sign-in form to a host Skylight didn't name. Name the host
    # and the reason, never what would have been sent.
    try:
        host = _up.urlparse(action).hostname or "an unnamed host"
        host = host if _HOST_RE.fullmatch(host.lower()) else "an unparseable host"
    except ValueError:
        host = "an unparseable URL"
    return SkylightLoginError(
        f"Refusing to post the sign-in to {host} ({reason}): only Skylight's own sign-in is allowed"
    )


async def _post_form(
    session: aiohttp.ClientSession,
    form: _Form,
    page_url: str,
    fields: dict[str, str],
    redirect_uri: str,
) -> tuple[str | None, str, str]:
    """Post a Skylight sign-in form (password or code) from ``page_url`` and follow.

    The form's action is pinned to Skylight's own host before anything is
    sent, control characters on the raw attribute included, and the POST
    carries the page's origin and referer as a browser would.
    """
    if any(ch in form.action for ch in "\x00\t\r\n"):
        # Checked on the raw attribute: urljoin strips TAB/CR/LF before a
        # URL check could see them.
        raise SkylightLoginError("Refusing to post the sign-in to a URL with control characters")
    try:
        action = _up.urljoin(page_url, form.action)
    except ValueError as err:
        raise SkylightLoginError("Refusing to post the sign-in to an unparseable URL") from err
    refusal = _refusal_for(action)
    if refusal is not None:
        raise refusal
    origin = "{0.scheme}://{0.netloc}".format(_up.urlparse(action))
    return await _follow(
        session,
        "POST",
        action,
        redirect_uri,
        data=fields,
        headers={"Origin": origin, "Referer": page_url},
    )


async def async_fetch_authorization_code(
    session: aiohttp.ClientSession,
    *,
    email: str,
    password: str,
    authorize_url: str,
    redirect_uri: str,
    mfa_code: str | None = None,
) -> str:
    """Sign in on Skylight's hosted page and return the authorization code.

    ``session`` must keep cookies (an ``aiohttp.CookieJar``): Skylight links the
    sign-in to the pending authorization through its session cookie, and an
    email-verification challenge to the same session.

    Raises SkylightMfaRequired when Skylight asks for the emailed code — the
    exception carries the challenge form and its page; answer it with
    ``async_answer_mfa_challenge`` on this session (a code-only call here
    ends in a login error: Skylight restarts the sign-in on a new authorize
    request). SkylightInvalidMfaCode when a code passed in the same call was
    not accepted, SkylightInvalidCredentials when Skylight shows the sign-in
    form again, SkylightLoginError for anything unexpected, and aiohttp's
    connection errors through. A caller holding both the password and the
    code may pass both and sign in in one call. The password is only ever
    sent to the sign-in form; a code-only call never posts credentials.
    """
    try:
        code, page_url, html = await _follow(session, "GET", authorize_url, redirect_uri)
        if code:
            # Already signed in (shouldn't happen with prompt=login).
            return code

        form = _sign_in_form(html)
        if form is not None and form.method != "post":
            raise SkylightLoginError(f"No sign-in form at {_up.urlparse(page_url).path}")

        if form is None:
            # No sign-in form: the page may be the verification challenge,
            # which only makes sense when the caller has a code to send.
            challenge = _mfa_form(html, page_url)
            if challenge is not None:
                if mfa_code is None:
                    raise SkylightMfaRequired(challenge, page_url)
                code, page_url, html = await _post_form(
                    session,
                    challenge,
                    page_url,
                    {**challenge.inputs, _code_field(challenge) or "code": mfa_code},
                    redirect_uri,
                )
                return _finish(code, page_url, html, mfa=True)
            raise SkylightLoginError(f"No sign-in form at {_up.urlparse(page_url).path}")

        if mfa_code is not None and not password:
            # The caller is answering a challenge (the caller's code step
            # passes no password), but Skylight is asking for the password
            # again: the pending challenge is gone. Never post credentials the
            # code step does not have.
            raise SkylightLoginError(
                "Skylight asked for the password again before the verification code; sign in again"
            )

        code, page_url, html = await _post_form(
            session,
            form,
            page_url,
            {**form.inputs, "email": email, "password": password},
            redirect_uri,
        )
    except aiohttp.ClientResponseError as err:
        raise SkylightLoginError(f"HTTP {err.status} during sign-in") from err

    if code:
        return code
    if _sign_in_form(html) is not None:
        raise SkylightInvalidCredentials("Skylight showed the sign-in form again")
    challenge = _mfa_form(html, page_url)
    if challenge is not None:
        if mfa_code is None:
            raise SkylightMfaRequired(challenge, page_url)
        code, page_url, html = await _post_form(
            session,
            challenge,
            page_url,
            {**challenge.inputs, _code_field(challenge) or "code": mfa_code},
            redirect_uri,
        )
        return _finish(code, page_url, html, mfa=True)
    raise SkylightLoginError(
        f"Sign-in ended on an unexpected page: {_up.urlparse(page_url).path}"
    )


async def async_answer_mfa_challenge(
    session: aiohttp.ClientSession,
    challenge: _Form,
    mfa_code: str,
    *,
    redirect_uri: str,
    page_url: str,
) -> str:
    """Answer the challenge held from ``SkylightMfaRequired`` and return the code.

    The code goes to the challenge form's own action with its hidden token on
    the session that was shown the challenge — nothing else. Wire-proven
    2026-12-15: ``POST /auth/mfa_challenge`` with ``authenticity_token`` and
    ``code`` redirects back with the authorization code; re-fetching the
    authorize URL instead restarts the sign-in and loses the challenge.

    Raises ``SkylightInvalidMfaCode`` when the form comes back, and
    ``SkylightLoginError`` when Skylight answers anything else (the session
    that held the challenge is gone, its page changed): the caller's
    fallback route handles those. Never posts credentials.
    """
    try:
        code, page_url, html = await _post_form(
            session,
            challenge,
            page_url,
            {**challenge.inputs, _code_field(challenge) or "code": mfa_code},
            redirect_uri,
        )
    except aiohttp.ClientResponseError as err:
        raise SkylightLoginError(
            f"HTTP {err.status} during the verification step"
        ) from err
    return _finish(code, page_url, html, mfa=True)


def _finish(code: str | None, page_url: str, html: str, *, mfa: bool) -> str:
    """The outcome of the last POST: a code, the same form again, or an unknown page."""
    if code:
        return code
    if mfa and _mfa_form(html, page_url) is not None:
        raise SkylightInvalidMfaCode("Skylight showed the verification form again")
    if _sign_in_form(html) is not None:
        raise SkylightInvalidCredentials("Skylight showed the sign-in form again")
    raise SkylightLoginError(
        f"Sign-in ended on an unexpected page: {_up.urlparse(page_url).path}"
    )
