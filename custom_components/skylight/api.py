"""Async Skylight API client with OAuth2 Bearer + refresh_token cascade."""

from __future__ import annotations

import asyncio
import json as _json
import logging
import re as _re
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC
from typing import Any

import aiohttp
from yarl import URL

from .const import (
    API_VERSION,
    BASE_URL,
    CHORE_STATUS_COMPLETE,
    CHORE_STATUS_PENDING,
    CLIENT_ID,
    OAUTH_URL,
    USER_AGENT,
)

_LOGGER = logging.getLogger(__name__)

TokenUpdateCallback = Callable[[str, str, str | None], Awaitable[None]]

# One shared timeout for API calls. Module-level so the offline HTTP tests can
# shorten it instead of waiting out the real 20 s.
_REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=20)

# Media uploads push the largest payloads through a presigned S3 PUT; give
# them their own (more generous) ceiling instead of the session default.
_UPLOAD_TIMEOUT = aiohttp.ClientTimeout(total=300)


def _sigv4_sign(
    method: str,
    url: str,
    headers: dict,
    body: bytes,
    access_key: str,
    secret_key: str,
    session_token: str,
    region: str = "us-east-1",
    service: str = "s3",
) -> dict:
    """AWS SigV4 sign an S3 upload PUT.

    Skylight's S3 bucket policy requires signing amz-sdk-invocation-id,
    amz-sdk-request, if-none-match, and x-amz-user-agent in addition to the
    standard SigV4 headers — omitting any results in 403 AccessDenied. This
    mirrors the exact header set sent by aws-sdk-js/3.928.0 in the browser.
    """
    import hashlib
    import hmac
    import uuid as _uuid
    from datetime import datetime
    from urllib.parse import quote, urlparse

    parsed = urlparse(url)
    host = parsed.netloc
    path = parsed.path or "/"
    query = parsed.query

    now = datetime.now(tz=UTC)
    amz_date = now.strftime("%Y%m%dT%H%M%SZ")
    date_stamp = now.strftime("%Y%m%d")
    payload_hash = hashlib.sha256(body).hexdigest()
    invocation_id = str(_uuid.uuid4())

    to_sign = {
        "amz-sdk-invocation-id": invocation_id,
        "amz-sdk-request": "attempt=1; max=3",
        "content-type": headers.get("Content-Type", "application/octet-stream"),
        "host": host,
        "if-none-match": "*",
        "x-amz-content-sha256": payload_hash,
        "x-amz-date": amz_date,
        "x-amz-security-token": session_token,
        "x-amz-user-agent": (
            "aws-sdk-js/3.928.0 ua/2.1 os/Windows lang/js "
            "md/browser#Firefox_unknown api/s3#3.928.0 m/a,b,E,e"
        ),
    }
    canonical_headers = "".join(f"{k}:{v}\n" for k, v in sorted(to_sign.items()))
    signed_headers_str = ";".join(sorted(to_sign.keys()))

    canonical_qs = (
        "&".join(
            f"{quote(k, safe='')}={quote(v, safe='')}"
            for k, v in sorted(p.split("=", 1) for p in query.split("&") if p)
        )
        if query
        else ""
    )

    # Kept as a join on purpose: FLY002's rewrite is an unsafe fix, and this is
    # the same SigV4 canonical request aws-sdk-js sends — wire-proven.
    canonical_request = "\n".join(  # noqa: FLY002
        [method, path, canonical_qs, canonical_headers, signed_headers_str, payload_hash]
    )
    credential_scope = f"{date_stamp}/{region}/{service}/aws4_request"
    string_to_sign = "\n".join(
        [
            "AWS4-HMAC-SHA256",
            amz_date,
            credential_scope,
            hashlib.sha256(canonical_request.encode()).hexdigest(),
        ]
    )

    def _hmac(key: bytes, msg: str) -> bytes:
        return hmac.new(key, msg.encode(), hashlib.sha256).digest()

    signing_key = _hmac(
        _hmac(
            _hmac(_hmac(f"AWS4{secret_key}".encode(), date_stamp), region),
            service,
        ),
        "aws4_request",
    )
    signature = hmac.new(
        signing_key, string_to_sign.encode(), hashlib.sha256
    ).hexdigest()

    return {
        **headers,
        "Authorization": (
            f"AWS4-HMAC-SHA256 Credential={access_key}/{credential_scope}, "
            f"SignedHeaders={signed_headers_str}, Signature={signature}"
        ),
        "amz-sdk-invocation-id": invocation_id,
        "amz-sdk-request": "attempt=1; max=3",
        "if-none-match": "*",
        "x-amz-content-sha256": payload_hash,
        "x-amz-date": amz_date,
        "x-amz-security-token": session_token,
        "x-amz-user-agent": to_sign["x-amz-user-agent"],
    }


class SkylightAuthError(Exception):
    """Raised when authentication fails and cannot be recovered."""


class SkylightAPIError(Exception):
    """Raised on non-401 HTTP failures, and before any request when a path or
    record id is refused (see ``_id`` and ``_PATH_RE``)."""


_BUCKET_RE = _re.compile(r"[a-z0-9][a-z0-9.-]*")


def _body_hint(text: str) -> str:
    """Describe an unexpected body by length and character class — never by content.

    A 200 from the OAuth endpoint or the credentials route can hold live
    tokens even when it does not parse: trailing junk, a leading PHP notice,
    a UTF-8 BOM. So no branch of this function may quote the body.
    """
    first = text.lstrip("\ufeff \t\r\n")[:1]
    size = len(text.encode("utf-8", errors="replace"))
    if first == "<":
        return f"an HTML page ({size} bytes)"
    if first in ("{", "["):
        return f"{size} bytes starting with JSON"
    return f"{size} bytes of non-JSON text"


def _attrs(obj: Any) -> dict:
    """The ``attributes`` object of a row, or ``{}`` when it is not an object."""
    attrs = obj.get("attributes") if isinstance(obj, dict) else None
    return attrs if isinstance(attrs, dict) else {}


def _parse_json(text: str, what: str) -> Any:
    """Parse a 200 body, turning a non-JSON body into ``SkylightAPIError``.

    A 200 is not proof of JSON: captive portals, maintenance pages and WAF
    interstitials answer 200 with HTML. Callers map ``SkylightAPIError`` to a
    ``HomeAssistantError``; a bare ``ValueError`` would reach the log as a
    traceback instead.
    """
    try:
        return _json.loads(text)
    except ValueError as err:
        raise SkylightAPIError(f"{what} → 200 with a non-JSON body: {_body_hint(text)}") from err


def _data_rows(resp: Any, what: str) -> list[dict]:
    """The ``data`` rows of a collection response, each an object.

    A 200 whose body is a JSON list or ``null`` would otherwise fail later with
    a bare ``AttributeError`` on ``.get``; that is an API error. Rows that are
    not objects are dropped — a partial or odd feed must not take the rest of
    the collection down with it.
    """
    if not isinstance(resp, dict):
        raise SkylightAPIError(f"{what} → 200 with an unexpected shape ({type(resp).__name__})")
    rows = resp.get("data", [])
    if not isinstance(rows, list):
        raise SkylightAPIError(f"{what} → 200 with an unexpected shape (data is {type(rows).__name__})")
    return [row for row in rows if isinstance(row, dict)]


def _frame_plus(frames: Any, frame_id: str) -> dict[str, Any] | None:
    """The frame's Calendar Plus status from the ``GET /api/frames`` payload.

    That payload carries ``plus`` / ``trialing`` / ``trial_expires_at`` /
    ``plus_trial_offers`` — what the app shows. (``GET /api/plus_access`` is
    NOT the source: it answers an empty subscriptions list to the
    integration's token even for a Plus household — live-proven 2026-12-15.)
    ``None`` when the frame is not in the list: unknown, not "off". Odd
    members are read defensively, never as a traceback.
    """
    for item in (frames if isinstance(frames, list) else []):
        if not isinstance(item, dict) or str(item.get("id")) != str(frame_id):
            continue
        offers = item.get("plus_trial_offers")
        expires = item.get("trial_expires_at")
        return {
            "active": item.get("plus") is True,
            "trialing": item.get("trialing") is True,
            "trial_expires_at": expires if isinstance(expires, str) else None,
            "trial_offers": [o for o in offers if isinstance(o, dict)] if isinstance(offers, list) else [],
        }
    return None


def _oauth_json(text: str, what: str) -> dict:
    """Parse a 200 from the OAuth endpoint; anything but a JSON object is an auth error.

    Never echoes the body (see ``_body_hint``): a 200 here can hold tokens.
    """
    try:
        data = _json.loads(text)
    except ValueError as err:
        raise SkylightAuthError(f"{what}: non-JSON response ({_body_hint(text)})") from err
    if not isinstance(data, dict):
        raise SkylightAuthError(f"{what}: unexpected response shape ({type(data).__name__})")
    return data


def auth_error_message(action: str) -> str:
    """User-facing message for an auth failure while doing ``action``."""
    return (
        f"Skylight rejected the sign-in while {action}; "
        "re-authenticate the Skylight integration."
    )


_ID_RE = _re.compile(r"[A-Za-z0-9_-]+")
# The finished path, checked at the one place every request goes through:
# /api/ followed only by segments an id could legally be. Whatever way a
# caller assembled the string — f-string, alias, concatenation, .format —
# nothing outside this shape ever becomes a URL.
_PATH_RE = _re.compile(r"/api(?:/[A-Za-z0-9_-]+)+")


def _id(value: Any) -> str:
    """A record id as one URL path segment, or a refusal before any request.

    Ids are opaque tokens of letters, digits, ``-`` and ``_``. Nothing else is
    allowed here because the path is built as a string and yarl resolves
    ``..`` in it: an id of ``../chores/1`` interpolated into
    ``/frames/{fid}/lists/{id}`` would send ``DELETE …/chores/1``, and
    enough ``../`` reaches another frame. Wrapping every id at the call site
    names the offending value in the error; ``_request_once`` separately
    refuses any finished path that is not made of such segments, so a path
    assembled some other way cannot escape either. A structural test
    (tests/test_path_id_validation.py) catches the obvious forgets.
    """
    if value is None or isinstance(value, bool):
        raise SkylightAPIError(f"refusing to use {value!r} as a record id")
    text = str(value)
    if not _ID_RE.fullmatch(text):
        raise SkylightAPIError(
            f"refusing to build a request path with id {text!r}: not an identifier"
        )
    return text


def _compact(**fields: Any) -> dict:
    """Drop ``None`` fields — used where the API rejects explicit nulls."""
    return {k: v for k, v in fields.items() if v is not None}


def _jsonapi_doc(resource_type: str, attributes: Mapping[str, Any]) -> dict:
    """Wrap attributes in a JSON:API request document.

    UNVERIFIED. The one remaining caller (create task_box item) came from the
    skylight-mcp reference, which has no fixtures for it. Three endpoints
    ported from that reference wanted flat bodies instead — chore create and
    reward create (earlier), and list create/update, wire-verified
    2026-12-15: the server reads an envelope as blank fields on create (422)
    and answers 200 while changing nothing on update. Treat this envelope as
    wrong until a capture confirms it for task_box items.

    Confirmed flat: chore create, calendar events, recipes, meal sittings,
    list items, device PATCH, list create/update. Inferred flat: reward
    create/update.
    """
    return {"data": {"type": resource_type, "attributes": dict(attributes)}}


class SkylightAPI:
    """Async Skylight API client."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        access_token: str,
        refresh_token: str,
        device_fingerprint: str | None = None,
        token_update_cb: TokenUpdateCallback | None = None,
    ) -> None:
        self._session = session
        self._access_token = access_token
        self._refresh_token = refresh_token
        self._device_fingerprint = device_fingerprint or ""
        self._token_update_cb = token_update_cb
        # Single-flight refresh: concurrent 401s must not stampede the OAuth
        # endpoint — if Skylight rotates refresh tokens, the second caller's
        # already-consumed token would be rejected and strand the entry.
        self._refresh_lock = asyncio.Lock()
        # GET url -> (etag, raw body), for the handful of getters marked
        # cacheable=True. The raw text is stored rather than the parsed object so
        # a caller can never mutate another poll's data.
        self._etags: dict[str, tuple[str, str]] = {}

    @property
    def access_token(self) -> str:
        return self._access_token

    @property
    def refresh_token(self) -> str:
        return self._refresh_token

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        json_body: Any | None = None,
        cacheable: bool = False,
        _retry: bool = True,
    ) -> Any:
        """One API call, with transport failures mapped to SkylightAPIError.

        aiohttp raises TimeoutError/ClientError subtypes that no caller's
        mapped catch — and not the calendar read path's degrade clause — knew
        about, so an outage or a stall used to surface raw tracebacks. Wrap at
        the boundary once; the 401-retry re-enters through here and is covered
        too.
        """
        try:
            return await self._request_once(
                method,
                path,
                params=params,
                json_body=json_body,
                cacheable=cacheable,
                _retry=_retry,
            )
        except (TimeoutError, aiohttp.ClientError) as err:
            raise SkylightAPIError(f"{method} {path} failed: {err}") from err

    async def _request_once(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        json_body: Any | None = None,
        cacheable: bool = False,
        _retry: bool = True,
    ) -> Any:
        if not _PATH_RE.fullmatch(path):
            raise SkylightAPIError(
                f"refusing to build a request to {path!r}: not a /api/ path "
                "made of id-safe segments"
            )
        url = URL(f"{BASE_URL}{path}")
        headers = {
            "Accept": "application/json",
            "Authorization": f"Bearer {self._access_token}",
            "User-Agent": USER_AGENT,
            "Skylight-Api-Version": API_VERSION,
        }
        # The token this request actually went out with: the 401 handler hands
        # it to the refresh so a caller that waited on the lock behind a
        # concurrent refresh can skip the second refresh entirely.
        sent_token = self._access_token
        if json_body is not None:
            headers["Content-Type"] = "application/json"

        clean_params = None
        if params:
            clean_params = {k: v for k, v in params.items() if v is not None}

        # Opt-in per endpoint, and only for GETs.
        #
        # Caching defaults OFF because a stale 304 is indistinguishable from
        # "nothing changed": if Skylight's validator doesn't move when the
        # underlying record does, the change never reaches HA. The web app draws
        # exactly this line — it sends If-None-Match on frames, categories,
        # devices, source_calendars, user and avatars, and pointedly does NOT on
        # chores or rewards. Only mark a getter cacheable with that evidence.
        cache_key: str | None = None
        if cacheable and method == "GET":
            cache_key = str(url.with_query(clean_params or {}))
            if cached := self._etags.get(cache_key):
                headers["If-None-Match"] = cached[0]

        async with self._session.request(
            method,
            url,
            headers=headers,
            params=clean_params,
            json=json_body,
            timeout=_REQUEST_TIMEOUT,
        ) as resp:
            if resp.status == 304 and cache_key is not None:
                cached = self._etags.get(cache_key)
                if cached is not None:
                    return _parse_json(cached[1], f"{method} {path} (cached body)") if cached[1] else {}
                # Server said "unchanged" but we have nothing to show for it;
                # drop the validator and let the caller retry cleanly.
                _LOGGER.debug("Skylight 304 on %s with no cached body", path)
                raise SkylightAPIError(f"GET {path} → 304 without a cached body")
            if resp.status == 401 and _retry:
                _LOGGER.debug("Skylight 401 on %s — refreshing token", path)
                await self._refresh_access_token(stale_token=sent_token)
                return await self._request(
                    method,
                    path,
                    params=params,
                    json_body=json_body,
                    cacheable=cacheable,
                    _retry=False,
                )
            if resp.status == 401:
                raise SkylightAuthError("Skylight auth failed after refresh")
            if resp.status >= 400:
                # errors="replace": a maintenance/portal page can carry bytes
                # outside its declared charset, and resp.text() would raise a
                # UnicodeDecodeError before any of the handling below runs.
                text = await resp.text(errors="replace")
                # Echo the payload back on validation failures. Skylight's 4xx
                # bodies name the offending field but never what we sent, and
                # that's the only thing separating a wrong key name from a wrong
                # envelope — without it every fix is a guess.
                _LOGGER.debug(
                    "Skylight %s %s rejected (%s): sent=%s got=%s",
                    method,
                    path,
                    resp.status,
                    _json.dumps(json_body) if json_body is not None else "<no body>",
                    text[:500],
                )
                detail = ""
                if resp.status == 422 and json_body is not None:
                    detail = f" — sent {_json.dumps(json_body)}"
                raise SkylightAPIError(
                    f"{method} {path} → {resp.status}: {text[:200]}{detail}"
                )
            text = await resp.text(errors="replace")
            if not text:
                # An empty 200 (e.g. a DELETE) is {}. It is not cached even with
                # an ETag: nothing to replay, and one refetch costs nothing.
                return {}
            # Parse BEFORE caching: a 200 with a non-JSON body (captive portal,
            # maintenance page, WAF interstitial) must not poison the ETag
            # cache for the next 304. Statuses lie; bodies tell.
            result = _parse_json(text, f"{method} {path}")
            if cache_key is not None and (etag := resp.headers.get("ETag")):
                # Bound the cache: calendar/chore windows shift daily, so keys
                # accumulate slowly. Clearing wholesale is fine — worst case is
                # one uncached poll per endpoint.
                if len(self._etags) >= 64:
                    self._etags.clear()
                self._etags[cache_key] = (etag, text)
            return result

    async def _refresh_access_token(self, stale_token: str | None = None) -> None:
        async with self._refresh_lock:
            if stale_token is not None and self._access_token != stale_token:
                # A concurrent caller refreshed while we waited on the lock;
                # the retry below sends the new token, so skip the re-refresh.
                _LOGGER.debug("Skylight token already refreshed concurrently — reusing it")
                return
            payload = {
                "grant_type": "refresh_token",
                "refresh_token": self._refresh_token,
                "client_id": CLIENT_ID,
                "scope": "everything",
                "skylight_api_client_device_fingerprint": self._device_fingerprint,
                "skylight_api_client_device_platform": "web",
                "skylight_api_client_device_name": "home-assistant",
                "skylight_api_client_device_os_version": "10",
                "skylight_api_client_device_app_version": "unknown",
                "skylight_api_client_device_hardware": "3",
                "source": "web",
            }
            headers = {
                "Content-Type": "application/x-www-form-urlencoded",
                "Accept": "application/json",
                "User-Agent": USER_AGENT,
            }
            try:
                async with self._session.post(
                    OAUTH_URL,
                    data=payload,
                    headers=headers,
                    timeout=aiohttp.ClientTimeout(total=15),
                ) as resp:
                    body = await resp.text(errors="replace")
                    if resp.status != 200:
                        raise SkylightAuthError(
                            f"OAuth refresh failed ({resp.status}): {body[:200]}"
                        )
                    # A 200 that is not a JSON object (an HTML sign-in page, a
                    # captive portal, a list) is an auth failure, not a traceback.
                    data = _oauth_json(body, "OAuth refresh")
            except (TimeoutError, aiohttp.ClientError) as err:
                # A network failure while refreshing is not an auth failure —
                # surface it as an API error so callers' mapped catches see it.
                raise SkylightAPIError(f"OAuth refresh failed: {err}") from err

            new_access = data.get("access_token")
            new_refresh = data.get("refresh_token")
            if not isinstance(new_refresh, str) or not new_refresh:
                # present-but-null must not store None as the refresh token
                new_refresh = self._refresh_token
            if not isinstance(new_access, str) or not new_access:
                raise SkylightAuthError(
                    "OAuth refresh: no access_token in response "
                    f"(keys: {sorted(data) if isinstance(data, dict) else type(data).__name__})"
                )

            self._access_token = new_access
            self._refresh_token = new_refresh
            _LOGGER.debug("Skylight tokens refreshed")

            if self._token_update_cb is not None:
                try:
                    await self._token_update_cb(
                        new_access, new_refresh, self._device_fingerprint
                    )
                except Exception:
                    _LOGGER.exception("Token persistence callback failed")

    # ── Endpoints ───────────────────────────────────────────────────────

    async def get_frames(self) -> list[dict]:
        """Frames on the account, as ``{id, name}`` for the config flow.

        ``attributes.name`` is a generated slug ("byrd-malone-7772"), so prefer
        ``household_name`` ("Byrd & Malone") — that's what the app displays and
        what a user will recognise in the frame picker.
        """
        rows = _data_rows(await self._request("GET", "/api/frames", cacheable=True), "GET /api/frames")
        out = []
        for item in rows:
            fid = item.get("id")
            attrs = _attrs(item)
            name = attrs.get("household_name") or attrs.get("name")
            if fid:
                out.append(
                    {
                        "id": str(fid),
                        "name": name or f"Skylight Frame {fid}",
                        # The frame's Calendar Plus status (what the app shows)
                        "plus": attrs.get("plus") is True,
                        "trialing": attrs.get("trialing") is True,
                        "trial_expires_at": attrs.get("trial_expires_at"),
                        "plus_trial_offers": attrs.get("plus_trial_offers")
                        if isinstance(attrs.get("plus_trial_offers"), list)
                        else [],
                    }
                )
        return out

    async def get_frame(self, frame_id: str) -> dict:
        return await self._request("GET", f"/api/frames/{_id(frame_id)}", cacheable=True)

    async def get_devices(self, frame_id: str) -> list[dict]:
        """List devices attached to a frame.

        Frame-level settings (brightness, slideshow_speed, sleep_mode_on, etc.)
        actually live on the device, not the frame — `/api/frames/{fid}` embeds
        the device attributes for convenience, but the writable resource is
        `/api/frames/{fid}/devices/{did}`. Returns each device as a dict with
        {id, attributes}.
        """
        path = f"/api/frames/{_id(frame_id)}/devices"
        rows = _data_rows(await self._request("GET", path, cacheable=True), f"GET {path}")
        return [
            {"id": str(d.get("id")), "attributes": _attrs(d)}
            for d in rows
            if d.get("id") is not None
        ]

    async def patch_device(
        self, frame_id: str, device_id: str, attributes: dict
    ) -> dict:
        """PATCH device settings (brightness 0-255, slideshow_speed, sleep_mode_on, …).

        Verified request shape: plain-JSON body, keys sent flat (no JSON:API
        envelope, no ``device`` wrapper). Returns the fresh device resource so
        callers can update local state without a re-fetch.
        """
        return await self._request(
            "PATCH",
            f"/api/frames/{_id(frame_id)}/devices/{_id(device_id)}",
            json_body=attributes,
        )

    async def set_device_sleeping(
        self, frame_id: str, device_id: str, sleeping: bool
    ) -> dict:
        """Sleep the screen now (``start_sleep``) or wake it (``end_sleep``).

        This is the app's "Sleep now" — the website has no such control. The
        route was read out of the Android app's bundle (2.36.0,
        ``updateDeviceSleep``): a POST with no body onto one of two action
        paths. Nothing here touches the sleep schedule; the resulting state
        is the device's ``currently_sleeping``.
        """
        action = "start_sleep" if sleeping else "end_sleep"
        return await self._request(
            "POST",
            f"/api/frames/{_id(frame_id)}/devices/{_id(device_id)}/{action}",
        )

    async def get_alarms(self, frame_id: str, device_id: str) -> list[dict]:
        """Alarms on a Buddy, as ``{id, attributes}``.

        Only the collection route exists — ``GET .../alarms/{id}`` is a 404.
        """
        path = f"/api/frames/{_id(frame_id)}/devices/{_id(device_id)}/alarms"
        rows = _data_rows(await self._request("GET", path), f"GET {path}")
        return [
            {"id": str(a.get("id")), "attributes": _attrs(a)}
            for a in rows
            if a.get("id") is not None
        ]

    async def patch_alarm(
        self, frame_id: str, device_id: str, alarm_id: str, attributes: dict
    ) -> dict:
        """PATCH an alarm (enabled, time "HH:MM", label, volume, rrule, …).

        Flat body like ``patch_device``; an ``{"alarm": {...}}`` wrapper is a 500.
        """
        return await self._request(
            "PATCH",
            f"/api/frames/{_id(frame_id)}/devices/{_id(device_id)}/alarms/{_id(alarm_id)}",
            json_body=attributes,
        )

    async def get_calendar_events(
        self, frame_id: str, date_min: str, date_max: str, timezone: str = "UTC"
    ) -> dict:
        return await self._request(
            "GET",
            f"/api/frames/{_id(frame_id)}/calendar_events",
            params={"date_min": date_min, "date_max": date_max, "timezone": timezone},
        )

    async def create_calendar_event(
        self,
        frame_id: str,
        summary: str,
        starts_at: str,
        ends_at: str,
        *,
        all_day: bool = False,
        description: str | None = None,
        location: str | None = None,
        category_ids: list[str] | None = None,
        calendar_account_id: str | None = None,
        calendar_id: str | None = None,
        rrule: list[str] | None = None,
        timezone: str = "UTC",
        kind: str = "standard",
    ) -> dict:
        """Create a calendar event (plain-JSON body, no JSON:API envelope).

        ``calendar_account_id`` / ``calendar_id`` target a specific connected
        source calendar; omit both to land the event on the frame's own Skylight
        calendar. ``category_ids`` assigns the event to family members.
        """
        body: dict[str, Any] = {
            "summary": summary,
            "starts_at": starts_at,
            "ends_at": ends_at,
            "all_day": all_day,
            "timezone": timezone,
            "kind": kind,
            **_compact(
                description=description,
                location=location,
                category_ids=category_ids,
                calendar_account_id=calendar_account_id,
                calendar_id=calendar_id,
                rrule=rrule,
            ),
        }
        return await self._request(
            "POST", f"/api/frames/{_id(frame_id)}/calendar_events", json_body=body
        )

    async def update_calendar_event(
        self, frame_id: str, event_id: str, attributes: dict
    ) -> dict:
        """Partial update of a calendar event (plain-JSON PUT body).

        Only the keys present in ``attributes`` change. Use wire names:
        ``summary``, ``starts_at``, ``ends_at``, ``all_day``, ``description``,
        ``location``, ``category_ids``, ``rrule``, ``timezone``.
        """
        return await self._request(
            "PUT",
            f"/api/frames/{_id(frame_id)}/calendar_events/{_id(event_id)}",
            json_body=attributes,
        )

    async def delete_calendar_event(self, frame_id: str, event_id: str) -> None:
        await self._request(
            "DELETE", f"/api/frames/{_id(frame_id)}/calendar_events/{_id(event_id)}"
        )

    async def get_source_calendars(self, frame_id: str) -> dict:
        return await self._request(
            "GET", f"/api/frames/{_id(frame_id)}/source_calendars", cacheable=True
        )

    async def get_categories(self, frame_id: str, include_profiles: bool = True) -> dict:
        return await self._request(
            "GET",
            f"/api/frames/{_id(frame_id)}/categories",
            params={"include_profiles": "true" if include_profiles else None},
            cacheable=True,
        )

    async def get_lists(self, frame_id: str) -> dict:
        return await self._request("GET", f"/api/frames/{_id(frame_id)}/lists")

    async def create_list(
        self, frame_id: str, label: str, kind: str, color: str
    ) -> dict:
        """Create a list with a FLAT body.

        Wire-verified 2026-12-15: ``label``, ``kind`` and ``color`` are all
        required at the top level (a JSON:API envelope reads as blank fields,
        422). ``kind`` is ``shopping`` or ``to_do``; the colour is a palette
        hex from ``get_colors()`` — resolve it with the integration's
        ``_list_color`` before calling. The return is the raw JSON:API
        document: ``{"data": {"id", "type", "attributes"}}``.
        """
        return await self._request(
            "POST",
            f"/api/frames/{_id(frame_id)}/lists",
            json_body={"label": label, "kind": kind, "color": color},
        )

    async def update_list(self, frame_id: str, list_id: str, attributes: dict) -> dict:
        """Partial update of a list with a FLAT body — ``label``, ``kind``, ``color``.

        With a JSON:API envelope the server answers 200 and changes nothing,
        so a rename would silently fail (wire-verified 2026-12-15).
        """
        return await self._request(
            "PUT",
            f"/api/frames/{_id(frame_id)}/lists/{_id(list_id)}",
            json_body=dict(attributes),
        )

    async def delete_list(self, frame_id: str, list_id: str) -> None:
        await self._request("DELETE", f"/api/frames/{_id(frame_id)}/lists/{_id(list_id)}")

    async def get_list_items(self, frame_id: str, list_id: str) -> dict:
        return await self._request(
            "GET",
            f"/api/frames/{_id(frame_id)}/lists/{_id(list_id)}",
            params={"include": "list_items"},
        )

    async def add_list_item(self, frame_id: str, list_id: str, label: str) -> dict:
        return await self._request(
            "POST",
            f"/api/frames/{_id(frame_id)}/lists/{_id(list_id)}/list_items",
            json_body={"label": label},
        )

    async def update_list_item(
        self, frame_id: str, list_id: str, item_id: str, attrs: dict
    ) -> dict:
        return await self._request(
            "PUT",
            f"/api/frames/{_id(frame_id)}/lists/{_id(list_id)}/list_items/{_id(item_id)}",
            json_body=attrs,
        )

    async def delete_list_item(self, frame_id: str, list_id: str, item_id: str) -> None:
        await self._request(
            "DELETE", f"/api/frames/{_id(frame_id)}/lists/{_id(list_id)}/list_items/{_id(item_id)}"
        )

    async def get_chores(
        self,
        frame_id: str,
        after: str,
        before: str,
        *,
        filter_linked_to_profile: bool = False,
    ) -> dict:
        """Chores in a date range. Set ``filter_linked_to_profile`` to drop chores
        that aren't assigned to a real family member profile.

        ``include_up_for_grabs`` mirrors the web app, which always asks for
        unclaimed chores; without it they're missing from the feed entirely.
        """
        return await self._request(
            "GET",
            f"/api/frames/{_id(frame_id)}/chores",
            params={
                "after": after,
                "before": before,
                "include_late": "true",
                "include_up_for_grabs": "true",
                "filter": "linked_to_profile" if filter_linked_to_profile else None,
            },
        )

    async def create_chores(
        self,
        frame_id: str,
        summary: str,
        start: str | None,
        category_ids: list[str],
        *,
        description: str | None = None,
        start_time: str | None = None,
        routine: bool = False,
        up_for_grabs: bool = False,
        recurrence_set: str | None = None,
        recurring_until: str | None = None,
        renewal_interval: int | None = None,
        renewal_unit: str | None = None,
    ) -> dict:
        """Create a chore for each of ``category_ids``.

        Skylight has no singular chore-create route: the only one is
        ``chores/create_multiple``, which fans out one chore per assigned family
        member. ``POST /chores`` exists but answers ``422 Category is required``
        no matter how the category is passed.

        Wire shape captured from the Skylight web app. It is a flat body — *not*
        the JSON:API envelope the rest of the chore routes use — and every key is
        sent, nulls included. Don't add unobserved keys here: ``status``,
        ``reward_points`` and ``emoji_icon`` are deliberately absent because the
        app never sends them on create, and this payload is known-good as-is.

        ``start=None`` creates an undated chore: verified on the wire 2026-12-22 —
        the route answers 200 and the dated chores feed returns the row with
        ``start: null``, with or without a renewal schedule.
        """
        body = {
            "start": start,
            "up_for_grabs": up_for_grabs,
            "routine": routine,
            "start_time": start_time,
            "recurrence_set": recurrence_set,
            "renewal_interval": renewal_interval,
            "renewal_unit": renewal_unit,
            "recurring_until": recurring_until,
            "summary": summary,
            "description": description,
            "category_ids": [str(c) for c in category_ids],
        }
        return await self._request(
            "POST", f"/api/frames/{_id(frame_id)}/chores/create_multiple", json_body=body
        )

    async def update_chore(
        self,
        frame_id: str,
        chore_id: str,
        attributes: dict,
    ) -> dict:
        """Partial edit of a chore's own fields (``summary``, ``start``, …).

        Cannot change completion — that's a separate sub-resource, see
        :meth:`complete_chore`.

        INFERRED body: flat, matching the confirmed shapes of both
        :meth:`create_chores` and :meth:`complete_chore`. The route itself hasn't
        been captured; a 4xx here echoes the payload so it can be corrected.
        """
        return await self._request(
            "PUT",
            f"/api/frames/{_id(frame_id)}/chores/{_id(chore_id)}",
            json_body=dict(attributes),
        )

    async def complete_chore(
        self,
        frame_id: str,
        chore_id: str,
        completed_on: str,
        instance_date: str | None = None,
        *,
        instance_time: str | None = None,
        category_id: str | None = None,
    ) -> dict:
        """Tick a chore off, crediting its reward points.

        Confirmed against the web app. Three things here are not what you'd
        guess: it's a dedicated ``completions`` sub-resource rather than a field
        on the chore, the body is flat, and the status literal is ``complete``
        rather than ``completed``.

        ``chore_id`` is the *series* id — the bare number, never the composite
        ``<series>-<date>[-<HHMM>]`` id a recurring occurrence is listed under.

        The two dates (``YYYY-MM-DD``) are separate values and routinely differ:
        ``instance_date`` picks *which occurrence* is being ticked, while
        ``completed_on`` records *when* it was ticked. Neither is defaulted from
        the clock here — only the caller knows the right local date, and
        deriving one from UTC would file a late-evening completion under
        tomorrow.

        Only a composite occurrence ID supplies ``instance_date``. Bare chore
        IDs must omit it, even if the chore has a ``start`` date.

        ``instance_time`` (``HH:MM``) goes with ``instance_date`` for a chore
        scheduled at a time of day, whose occurrence id carries a ``-HHMM``
        suffix. Without it Skylight answers ``422 instance_time can't be blank``
        (#18). Leave it ``None`` for all-day and bare-id chores. ``category_id``
        optionally credits an explicitly selected family member, including an
        up-for-grabs completion; omitted, existing caller behavior is preserved.

        The response's ``meta.reward_points`` and ``meta.milestones_achieved``
        report what the completion earned.
        """
        return await self._request(
            "PUT",
            f"/api/frames/{_id(frame_id)}/chores/{_id(chore_id)}/completions",
            json_body=_compact(
                status=CHORE_STATUS_COMPLETE,
                instance_date=instance_date,
                instance_time=instance_time,
                completed_on=completed_on,
                category_id=category_id,
            ),
        )

    async def uncomplete_chore(
        self,
        frame_id: str,
        chore_id: str,
        instance_date: str | None = None,
        *,
        instance_time: str | None = None,
    ) -> dict:
        """Un-tick a chore.

        The *same* PUT on the same sub-resource as :meth:`complete_chore`, just
        ``pending`` and with no ``completed_on`` — there is nothing to record a
        date for. Not a DELETE: the collection name reads like one, but the
        endpoint sets a state rather than removing a record. The response clears
        ``completed_on``, ``completed_at`` and ``completed_category``.

        ``instance_date`` and ``instance_time`` follow the same rules as
        completing, and
        an on-demand chore acquires one *by being completed* — so un-ticking it
        does pass the date that completing it created.
        """
        return await self._request(
            "PUT",
            f"/api/frames/{_id(frame_id)}/chores/{_id(chore_id)}/completions",
            json_body=_compact(
                status=CHORE_STATUS_PENDING,
                instance_date=instance_date,
                instance_time=instance_time,
            ),
        )

    async def delete_chore(self, frame_id: str, chore_id: str) -> None:
        await self._request("DELETE", f"/api/frames/{_id(frame_id)}/chores/{_id(chore_id)}")

    async def get_meals(self, frame_id: str, date_min: str, date_max: str) -> dict:
        return await self._request(
            "GET",
            f"/api/frames/{_id(frame_id)}/meals/sittings",
            params={
                "date_min": date_min,
                "date_max": date_max,
                "include": "meal_category,meal_recipe",
            },
        )

    async def get_meal_categories(self, frame_id: str) -> dict:
        """Meal slots for the frame (Breakfast, Lunch, Dinner, Snack)."""
        return await self._request("GET", f"/api/frames/{_id(frame_id)}/meals/categories")

    async def create_meal_sitting(
        self,
        frame_id: str,
        date: str,
        meal_category_id: str,
        recipe_id: str | None = None,
    ) -> dict:
        """Schedule a meal into a slot on a date (plain-JSON body).

        Omit ``recipe_id`` to block out the slot without picking a recipe.
        """
        body = {
            "date": date,
            "meal_category_id": meal_category_id,
            **_compact(meal_recipe_id=recipe_id),
        }
        return await self._request(
            "POST", f"/api/frames/{_id(frame_id)}/meals/sittings", json_body=body
        )

    async def get_reward_points(self, frame_id: str) -> dict:
        return await self._request("GET", f"/api/frames/{_id(frame_id)}/reward_points")

    async def adjust_reward_points(
        self, frame_id: str, category_ids: list[str], points: int
    ) -> dict:
        """Give (positive ``points``) or take away (negative) stars directly.

        The same call the Skylight app's "Give stars" sheet makes: a flat body
        with the members' ``category_ids`` and a signed ``points`` delta, applied
        to each member. Taking stars away needs a Calendar Plus subscription on
        Skylight's side; without it the request is rejected.
        """
        return await self._request(
            "POST",
            f"/api/frames/{_id(frame_id)}/reward_points",
            json_body={
                "category_ids": [str(c) for c in category_ids],
                "points": int(points),
            },
        )

    async def get_rewards(
        self,
        frame_id: str,
        redeemed_at_min: str | None = None,
        redeemed_at_max: str | None = None,
    ) -> dict:
        """Redeemable rewards, one record per family member per reward.

        The window bounds also pull in already-redeemed rewards; the web app
        passes a rolling 30 days of both. Each reward carries a *to-one*
        ``category`` relationship — a reward belongs to exactly one member, and
        Skylight duplicates it across members rather than sharing one record.
        """
        return await self._request(
            "GET",
            f"/api/frames/{_id(frame_id)}/rewards",
            params={
                "redeemed_at_min": redeemed_at_min,
                "redeemed_at_max": redeemed_at_max,
            },
        )

    async def create_reward(
        self,
        frame_id: str,
        name: str,
        point_value: int,
        *,
        description: str | None = None,
        emoji_icon: str | None = None,
        category_ids: list[str] | None = None,
        respawn_on_redemption: bool = False,
    ) -> dict:
        """Create a reward for each of ``category_ids``.

        INFERRED wire shape, not captured. A GET shows every reward carrying a
        *to-one* ``category`` and the same reward duplicated once per member
        ("High Five" exists separately for each child) — the same fan-out
        :meth:`create_chores` does. So this mirrors the one chore-create shape
        that is confirmed: flat body, no JSON:API envelope, ``category_ids`` as
        an array. The ported ``categories`` to-many relationship it replaces was
        wrong on both key and cardinality.

        If this 422s, the response now echoes the payload we sent — capture the
        web app creating a reward and correct from that rather than guessing.
        """
        body = {
            "name": name,
            "point_value": point_value,
            "description": description,
            "emoji_icon": emoji_icon,
            "respawn_on_redemption": respawn_on_redemption,
            "category_ids": [str(c) for c in category_ids or []],
        }
        return await self._request(
            "POST", f"/api/frames/{_id(frame_id)}/rewards", json_body=body
        )

    async def update_reward(
        self,
        frame_id: str,
        reward_id: str,
        attributes: dict,
        *,
        category_ids: list[str] | None = None,
    ) -> dict:
        """Partial update of a reward (plain-JSON PATCH).

        Only the keys in ``attributes`` change. Flat body for the same reason as
        :meth:`create_reward` — also inferred rather than captured.
        """
        body = dict(attributes)
        if category_ids is not None:
            body["category_ids"] = [str(c) for c in category_ids]
        return await self._request(
            "PATCH", f"/api/frames/{_id(frame_id)}/rewards/{_id(reward_id)}", json_body=body
        )

    async def delete_reward(self, frame_id: str, reward_id: str) -> None:
        await self._request("DELETE", f"/api/frames/{_id(frame_id)}/rewards/{_id(reward_id)}")

    async def redeem_reward(
        self, frame_id: str, reward_id: str, category_id: str | None = None
    ) -> dict:
        """Spend points on a reward. ``category_id`` is the redeeming member."""
        return await self._request(
            "POST",
            f"/api/frames/{_id(frame_id)}/rewards/{_id(reward_id)}/redeem",
            json_body=_compact(category_id=category_id),
        )

    async def unredeem_reward(self, frame_id: str, reward_id: str) -> dict:
        """Cancel a redemption and refund the points."""
        return await self._request(
            "POST",
            f"/api/frames/{_id(frame_id)}/rewards/{_id(reward_id)}/unredeem",
            json_body={},
        )

    async def get_task_box(self, frame_id: str) -> dict:
        """Reusable chore-template items (the frame's 'Task Box').

        Returns a flat list of task_box_item records — the pool the frame
        pulls from when adding an ad-hoc chore from its touchscreen.
        """
        return await self._request("GET", f"/api/frames/{_id(frame_id)}/task_box/items")

    async def create_task_box_item(
        self,
        frame_id: str,
        summary: str,
        *,
        emoji_icon: str | None = None,
        routine: bool = False,
        reward_points: int | None = None,
    ) -> dict:
        """Add an unscheduled item to the frame's Task Box (JSON:API POST).

        Task box items carry no date — the frame assigns them to a day later.
        """
        doc = _jsonapi_doc(
            "task_box_item",
            {
                "summary": summary,
                "emoji_icon": emoji_icon,
                "routine": routine,
                "reward_points": reward_points,
            },
        )
        return await self._request(
            "POST", f"/api/frames/{_id(frame_id)}/task_box/items", json_body=doc
        )

    async def get_recipes(self, frame_id: str, include: str = "meal_category") -> dict:
        return await self._request(
            "GET",
            f"/api/frames/{_id(frame_id)}/meals/recipes",
            params={"include": include},
        )

    async def get_recipe(self, frame_id: str, recipe_id: str) -> dict:
        return await self._request(
            "GET", f"/api/frames/{_id(frame_id)}/meals/recipes/{_id(recipe_id)}"
        )

    async def create_recipe(
        self,
        frame_id: str,
        summary: str,
        *,
        description: str | None = None,
        meal_category_id: str | None = None,
    ) -> dict:
        """Create a recipe (plain-JSON body, no JSON:API envelope)."""
        body = {
            "summary": summary,
            "description": description,
            **_compact(meal_category_id=meal_category_id),
        }
        return await self._request(
            "POST", f"/api/frames/{_id(frame_id)}/meals/recipes", json_body=body
        )

    async def update_recipe(
        self, frame_id: str, recipe_id: str, attributes: dict
    ) -> dict:
        """Partial update of a recipe (plain-JSON PATCH) — ``summary``,
        ``description``, ``meal_category_id``."""
        return await self._request(
            "PATCH",
            f"/api/frames/{_id(frame_id)}/meals/recipes/{_id(recipe_id)}",
            json_body=attributes,
        )

    async def delete_recipe(self, frame_id: str, recipe_id: str) -> None:
        await self._request(
            "DELETE", f"/api/frames/{_id(frame_id)}/meals/recipes/{_id(recipe_id)}"
        )

    async def add_recipe_to_grocery_list(self, frame_id: str, recipe_id: str) -> dict:
        """Push a recipe's ingredients onto the frame's default grocery list."""
        return await self._request(
            "POST",
            f"/api/frames/{_id(frame_id)}/meals/recipes/{_id(recipe_id)}/add_to_grocery_list",
            json_body={},
        )

    async def get_albums(self, frame_id: str) -> dict:
        """Photo albums configured on the frame."""
        return await self._request("GET", f"/api/frames/{_id(frame_id)}/albums")

    async def get_avatars(self) -> dict:
        """Account-wide avatar options (used on family member profiles)."""
        return await self._request("GET", "/api/avatars", cacheable=True)

    async def get_colors(self) -> dict:
        """Account-wide colour palette (used on categories and lists)."""
        return await self._request("GET", "/api/colors", cacheable=True)

    async def get_cloud_upload_credentials(self) -> dict:
        """Fetch short-lived S3 credentials for uploading media."""
        return await self._request("GET", "/api/messages/cloud_upload_credentials")

    async def notify_media_upload(
        self,
        frame_ids: list[str],
        bucket: str,
        key: str,
        etag: str,
        ext: str,
        caption: str = "",
    ) -> dict:
        """Register a completed S3 upload with Skylight → creates message_status records."""
        body = {
            "file_upload": {"bucket": bucket, "etag": f'"{etag}"', "key": key},
            "frame_ids": [str(f) for f in frame_ids],
            "caption": caption,
            "ext": ext,
        }
        return await self._request("POST", "/api/messages/uploads", json_body=body)

    async def upload_media(
        self,
        frame_ids: list[str],
        file_data: bytes,
        ext: str,
        content_type: str,
        caption: str = "",
    ) -> dict:
        """End-to-end upload: cloud creds → SigV4 PUT to S3 → notify Skylight.

        Returns the notify_media_upload response containing ``data.message_ids``.
        """
        import uuid as _uuid

        creds_resp = await self.get_cloud_upload_credentials()
        try:
            data = creds_resp["data"]
            creds = data["credentials"]
            bucket = data["bucket"]
            region = data["region"]
            prefix = data["key_prefix"].rstrip("/")
            missing = [k for k in ("access_key_id", "secret_access_key", "session_token") if k not in creds]
            if missing:
                raise KeyError(", ".join(missing))
            if not isinstance(prefix, str) or not prefix:
                raise TypeError("key_prefix must be a non-empty string")
            if not all(isinstance(v, str) and _BUCKET_RE.fullmatch(v) for v in (bucket, region)):
                # A tampered or odd response must not steer the signed PUT to
                # another host (S7 note) — and a bracket would blow up in the
                # URL parser inside the signer, outside this except.
                raise TypeError("bucket and region must be plain host labels")
            if not all(isinstance(creds[k], str) and creds[k] for k in ("access_key_id", "secret_access_key", "session_token")):
                raise TypeError("credentials must be non-empty strings")
        except (KeyError, TypeError, AttributeError) as err:
            # A 200 with an unexpected shape must not surface as a bare
            # KeyError/TypeError/AttributeError; name the call and what failed.
            raise SkylightAPIError(
                f"GET /api/messages/cloud_upload_credentials → 200 but malformed "
                f"({type(err).__name__}: {err}); cannot upload"
            ) from err
        key = f"{prefix}/{_uuid.uuid4()}.{ext}"
        s3_url = f"https://{bucket}.s3.{region}.amazonaws.com/{key}?x-id=PutObject"

        # SHA-256 of the complete body is CPU-bound: sign it off the event loop
        # so a large video on slow hardware can't hold up Home Assistant.
        put_headers = await asyncio.to_thread(
            _sigv4_sign,
            "PUT",
            s3_url,
            headers={"Content-Type": content_type},
            body=file_data,
            access_key=creds["access_key_id"],
            secret_key=creds["secret_access_key"],
            session_token=creds["session_token"],
            region=region,
        )
        put_headers["Content-Length"] = str(len(file_data))

        try:
            async with self._session.put(
                s3_url, data=file_data, headers=put_headers, timeout=_UPLOAD_TIMEOUT
            ) as resp:
                if resp.status not in (200, 204):
                    text = await resp.text(errors="replace")
                    raise SkylightAPIError(
                        f"S3 upload failed {resp.status}: {text[:200]}"
                    )
                etag = (resp.headers.get("ETag") or "").strip('"')
        except (TimeoutError, aiohttp.ClientError) as err:
            raise SkylightAPIError(f"S3 upload failed: {err}") from err

        return await self.notify_media_upload(
            frame_ids=frame_ids,
            bucket=bucket,
            key=key,
            etag=etag,
            ext=ext,
            caption=caption,
        )

    async def get_messages(self, frame_id: str, page_token: str = "__START__") -> dict:
        """Photo/message feed."""
        return await self._request(
            "GET",
            f"/api/frames/{_id(frame_id)}/messages",
            params={"page_token": page_token},
        )

    async def get_message(self, frame_id: str, message_id: str) -> dict:
        """One upload's details — the only place a photo's caption lives.

        The feed (``get_messages``) carries no caption field at all (wire
        2026-12-15); the web app reads each photo's details for it
        (``GET /api/frames/{fid}/messages/{id}``: ``caption``,
        ``sender_name``, ``comments_count`` …). Returns the row's
        ``attributes``; a 200 without a data/attributes object is an API
        error, never an empty caption.
        """
        resp = await self._request(
            "GET", f"/api/frames/{_id(frame_id)}/messages/{_id(message_id)}"
        )
        data = resp.get("data") if isinstance(resp, dict) else None
        attrs = data.get("attributes") if isinstance(data, dict) else None
        if not isinstance(attrs, dict):
            shape = f"data is {type(data).__name__}" if isinstance(data, dict) else f"document is {type(data).__name__}"
            if isinstance(data, dict):
                shape = f"attributes is {type(attrs).__name__}"
            raise SkylightAPIError(f"message → 200 with an unexpected shape ({shape})")
        return attrs

    async def delete_message(self, frame_id: str, message_id: str) -> None:
        """Delete one uploaded photo or video from the frame.

        Uploads are "messages" in Skylight's feed. The website deletes one
        with a plain DELETE on the message resource (captured 2026-12-14,
        answered 200); there is no bulk route.
        """
        await self._request(
            "DELETE", f"/api/frames/{_id(frame_id)}/messages/{_id(message_id)}"
        )


async def exchange_authorization_code(
    session: aiohttp.ClientSession,
    code: str,
    code_verifier: str,
    device_fingerprint: str = "",
) -> dict:
    """OAuth2 authorization_code + PKCE exchange used by the config flow.

    The Skylight OAuth server only allows one registered redirect URI
    (``https://ourskylight.com/welcome``), so we always pass that back. The
    code comes from password_login, which reads it from Skylight's redirect to
    that URI without following it, or from the user pasting it out of their
    browser's address bar in the fallback step.
    """
    from .const import OAUTH_REDIRECT_URI

    payload = {
        "grant_type": "authorization_code",
        "code": code,
        "client_id": CLIENT_ID,
        "redirect_uri": OAUTH_REDIRECT_URI,
        "code_verifier": code_verifier,
        "scope": "everything",
        "source": "js-mobile",
        "skylight_api_client_device_fingerprint": device_fingerprint,
        "skylight_api_client_device_platform": "web",
        "skylight_api_client_device_name": "home-assistant",
        "skylight_api_client_device_os_version": "unknown",
        "skylight_api_client_device_app_version": "unknown",
        "skylight_api_client_device_hardware": "3",
    }
    headers = {
        "Content-Type": "application/x-www-form-urlencoded",
        "Accept": "application/json",
        "User-Agent": USER_AGENT,
    }
    async with session.post(
        OAUTH_URL,
        data=payload,
        headers=headers,
        timeout=aiohttp.ClientTimeout(total=15),
    ) as resp:
        text = await resp.text(errors="replace")
        if resp.status != 200:
            raise SkylightAuthError(
                f"Authorization code exchange failed ({resp.status}): {text[:200]}"
            )
        data = _oauth_json(text, "Code exchange")
    access = data.get("access_token")
    refresh = data.get("refresh_token")
    if not isinstance(access, str) or not access or not isinstance(refresh, str) or not refresh:
        # Keys only: a partial response can contain a live token.
        raise SkylightAuthError(f"Code exchange: missing tokens (keys: {sorted(data)})")
    return {"access_token": access, "refresh_token": refresh}
