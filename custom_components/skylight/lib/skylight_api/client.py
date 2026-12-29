"""Async Skylight API client with OAuth2 Bearer + refresh_token cascade.

Synced with the ``skylight`` Home Assistant integration
(MegaTheLEGEND/skylight_calendar) through v3.5.1: request-path id validation,
typed response parsing, OAuth hardening, and every wire-shape correction
learned from live probes is carried here. Endpoint shapes marked "captured"
were observed on the Skylight web app; shapes marked "INFERRED" are
best-effort and a 4xx response echoes the payload that was sent so they can
be corrected from a capture.

The one surface that did NOT come from the integration is Messages — the
app's text messages that render on the frame (wire resource: ``nudges``).
That contract was verified against the production API on 2026-12-28 by
byte-identical A/B probes, and the integration has no such surface yet.
Those routes carry their own client headers — the delivery gate (see
``_MESSAGE_HEADERS``). Nouns follow the app's labels, not the wire slugs:
the photo stream is ``photos`` here even though its resource is
``/messages``.
"""

from __future__ import annotations

import asyncio
import json as _json
import logging
import re as _re
import uuid as _uuid
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from datetime import datetime
from typing import Any

import aiohttp
from yarl import URL

from . import upload as _upload
from .const import (
    API_VERSION,
    BASE_URL,
    CHORE_STATUS_COMPLETE,
    CHORE_STATUS_PENDING,
    ETAG_CACHE_MAX_ENTRIES,
    MESSAGE_API_VERSION,
    MESSAGE_ORIGIN,
    MESSAGE_REFERER,
    MESSAGE_USER_AGENT,
    MESSAGE_VOICE_KIRK,
    MESSAGE_VOICE_KINDS,
    OAUTH_CLIENT_ID,
    OAUTH_REDIRECT_URI,
    OAUTH_URL,
    USER_AGENT,
)
from .exceptions import SkylightAPIError, SkylightAuthError

_LOGGER = logging.getLogger(__name__)

# One shared timeout for API calls. Module-level so tests can shorten it
# instead of waiting out the real 20 s.
_REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=20)

# Media uploads push the largest payloads through a presigned S3 PUT; give
# them their own (more generous) ceiling instead of the session default.
_UPLOAD_TIMEOUT = aiohttp.ClientTimeout(total=300)

OAUTH_TIMEOUT = 15

TokenUpdateCallback = Callable[[str, str, str | None], Awaitable[None]]

_BUCKET_RE = _re.compile(r"[a-z0-9][a-z0-9.-]*")

_ID_RE = _re.compile(r"[A-Za-z0-9_-]+")
# The finished path, checked at the one place every request goes through:
# /api/ followed only by segments an id could legally be. Whatever way a
# caller assembled the string — f-string, alias, concatenation, .format —
# nothing outside this shape ever becomes a URL.
_PATH_RE = _re.compile(r"/api(?:/[A-Za-z0-9_-]+)+")
_DIGITS_RE = _re.compile(r"-?\d+")

# The Messages delivery gate (wire resource: nudges). The same payload sent
# without these is accepted (HTTP 200) and NEVER renders on any frame —
# client identity and API version decide whether the server delivers at all
# (A/B-probed 2026-12-28). Scoped to those routes only: every other endpoint
# is verified against USER_AGENT / API_VERSION, which stay as they are.
_MESSAGE_HEADERS: Mapping[str, str] = {
    "User-Agent": MESSAGE_USER_AGENT,
    "Skylight-Api-Version": MESSAGE_API_VERSION,
    "Origin": MESSAGE_ORIGIN,
    "Referer": MESSAGE_REFERER,
}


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
    (tests/unit/test_path_guard.py) catches the obvious forgets.
    """
    if value is None or isinstance(value, bool):
        raise SkylightAPIError(f"refusing to use {value!r} as a record id")
    text = str(value)
    if not _ID_RE.fullmatch(text):
        raise SkylightAPIError(
            f"refusing to build a request path with id {text!r}: not an identifier"
        )
    return text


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


def _attrs(obj: Any) -> dict[str, Any]:
    """The ``attributes`` object of a row, or ``{}`` when it is not an object."""
    attrs = obj.get("attributes") if isinstance(obj, dict) else None
    return attrs if isinstance(attrs, dict) else {}


def _parse_json(text: str, what: str) -> Any:
    """Parse a 200 body, turning a non-JSON body into ``SkylightAPIError``.

    A 200 is not proof of JSON: captive portals, maintenance pages and WAF
    interstitials answer 200 with HTML.
    """
    try:
        return _json.loads(text)
    except ValueError as err:
        raise SkylightAPIError(f"{what} → 200 with a non-JSON body: {_body_hint(text)}") from err


def data_rows(resp: Any, what: str) -> list[dict[str, Any]]:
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
        raise SkylightAPIError(
            f"{what} → 200 with an unexpected shape (data is {type(rows).__name__})"
        )
    return [row for row in rows if isinstance(row, dict)]


# The old private name; the HA integration's vendored copy imports it.
_data_rows = data_rows


def _data_object(resp: Any, what: str) -> dict[str, Any]:
    """The ONE ``data`` object of a create/edit echo, or an API error.

    The message list puts an array under ``data`` and the create/edit echo
    puts a single object there. One decoder that accepts both hands a list
    back where a row is expected, so this one refuses an array outright.
    """
    if not isinstance(resp, dict):
        raise SkylightAPIError(f"{what} → 200 with an unexpected shape ({type(resp).__name__})")
    row = resp.get("data")
    if not isinstance(row, dict):
        raise SkylightAPIError(
            f"{what} → 200 with an unexpected shape (data is {type(row).__name__})"
        )
    return row


def _rel_ids(obj: Mapping[str, Any], name: str) -> list[str]:
    """Ids of a to-many JSON:API relationship (``relationships.{name}.data[]``).

    Missing, ``null`` or odd-shaped reads as no members — a defensive read,
    never a traceback — and members without an id are skipped.
    """
    rels = obj.get("relationships")
    rel = rels.get(name) if isinstance(rels, dict) else None
    rows = rel.get("data") if isinstance(rel, dict) else None
    if not isinstance(rows, list):
        return []
    return [str(r["id"]) for r in rows if isinstance(r, dict) and r.get("id") is not None]


def _rel_id(obj: Mapping[str, Any], name: str) -> str | None:
    """The id of a to-one relationship's ``data``; ``null`` or odd → ``None``."""
    rels = obj.get("relationships")
    rel = rels.get(name) if isinstance(rels, dict) else None
    data = rel.get("data") if isinstance(rel, dict) else None
    if isinstance(data, dict) and data.get("id") is not None:
        return str(data["id"])
    return None


def message_row(row: Mapping[str, Any]) -> dict[str, Any]:
    """One message row flattened: its ``attributes`` plus the relationships as ids.

    The wire keeps the targeting apart from the attributes, so this maps
    exactly that and nothing else: ``id``; every attribute (``body``,
    ``deliver_at``, ``rrule``, ``recurring_until``, ``recurring``,
    ``voice_kind``, ``all_profiles``, ``all_devices``, ``audio_url`` …);
    ``category_ids`` — the recipients, from ``relationships.categories``;
    ``device_ids`` — the bound screens, from ``relationships.devices`` (EMPTY
    on a create echo that named devices means the targeting did not take);
    and ``sender_category_id`` — the "From" line, ``None`` when unset. Every
    id is a string, like every other id this library returns;
    :meth:`SkylightAPI.create_message` and :meth:`SkylightAPI.update_message`
    send them back in the types the wire wants.
    """
    if not isinstance(row, dict):
        raise SkylightAPIError(f"message row → unexpected shape ({type(row).__name__})")
    out: dict[str, Any] = dict(_attrs(row))
    out["id"] = None if row.get("id") is None else str(row["id"])
    out["category_ids"] = _rel_ids(row, "categories")
    out["device_ids"] = _rel_ids(row, "devices")
    out["sender_category_id"] = _rel_id(row, "sender_category")
    return out


def _message_items(values: Any, field: str) -> list[Any]:
    """A JSON array of ids, or a refusal. A bare string is the common slip."""
    if values is None or isinstance(values, (str, bytes)) or not isinstance(values, Iterable):
        raise SkylightAPIError(f"refusing to send {field}={values!r}: an array of ids is required")
    return list(values)


def _message_category_id(value: Any, field: str) -> int:
    """One category id as the wire wants it: an INTEGER (the app sends map(Number))."""
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if isinstance(value, str) and _DIGITS_RE.fullmatch(value):
        return int(value)
    raise SkylightAPIError(f"refusing to send {field}={value!r}: not a category id")


def _message_category_ids(values: Any, field: str) -> list[int]:
    return [_message_category_id(v, field) for v in _message_items(values, field)]


def _message_device_ids(values: Any) -> list[str]:
    """Device ids as the wire wants them: an array of STRINGS.

    A numeric id is silently dropped server-side — the create answers 200,
    no device relationship is created and the frame never renders the
    message — so an int is stringified here, never sent as a number.
    """
    out: list[str] = []
    for value in _message_items(values, "device_ids"):
        if value is None or isinstance(value, bool):
            raise SkylightAPIError(
                f"refusing to send a device_ids entry {value!r}: not a device id"
            )
        out.append(str(value))
    return out


def _message_deliver_at(value: str | datetime) -> str:
    """``deliver_at`` as an offset-aware ISO 8601 string, or a refusal.

    A NAIVE timestamp is accepted on the wire and stored as UTC — almost
    never what the caller meant. A ``datetime`` is serialized with its
    offset; a string is sent byte-exact once it parses as aware.
    """
    if isinstance(value, datetime):
        if value.tzinfo is None or value.utcoffset() is None:
            raise SkylightAPIError(
                "refusing a naive deliver_at datetime: the wire would store it "
                "as UTC; attach a timezone"
            )
        return value.isoformat()
    if not isinstance(value, str) or not value:
        raise SkylightAPIError(
            "refusing deliver_at: an ISO 8601 timestamp with an offset is required"
        )
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as err:
        raise SkylightAPIError(f"refusing deliver_at {value!r}: not an ISO 8601 timestamp") from err
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise SkylightAPIError(
            f"refusing a naive deliver_at {value!r}: the wire would store it as "
            "UTC; add an offset (±HH:MM or Z)"
        )
    return value


def _message_voice(value: Any) -> str:
    """A read-aloud mode, or a refusal — ``null`` or anything else is a 500."""
    if not isinstance(value, str) or value not in MESSAGE_VOICE_KINDS:
        raise SkylightAPIError(
            f"refusing voice_kind={value!r}: one of "
            f"{', '.join(sorted(MESSAGE_VOICE_KINDS))} (the wire answers 500 to "
            "null or any other value)"
        )
    return value


def _message_flag(value: Any, field: str) -> bool:
    """A targeting flag as a JSON boolean — the app always sends both, and a
    shape missing one is accepted 200 and never renders."""
    if not isinstance(value, bool):
        raise SkylightAPIError(f"refusing {field}={value!r}: a JSON boolean is required")
    return value


def _message_text(value: Any, field: str) -> str | None:
    """A free-text wire field: a string or ``None`` (sent as explicit null)."""
    if value is not None and not isinstance(value, str):
        raise SkylightAPIError(f"refusing {field}={value!r}: a string or null")
    return value


def frame_plus(frames: Any, frame_id: str) -> dict[str, Any] | None:
    """The frame's Calendar Plus status from the ``GET /api/frames`` payload.

    That payload carries ``plus`` / ``trialing`` / ``trial_expires_at`` /
    ``plus_trial_offers`` — what the app shows. (``GET /api/plus_access`` is
    NOT the source: it answers an empty subscriptions list to the
    integration's token even for a Plus household — live-proven 2026-12-15.)
    ``None`` when the frame is not in the list: unknown, not "off". Odd
    members are read defensively, never as a traceback.
    """
    for item in frames if isinstance(frames, list) else []:
        if not isinstance(item, dict) or str(item.get("id")) != str(frame_id):
            continue
        offers = item.get("plus_trial_offers")
        expires = item.get("trial_expires_at")
        return {
            "active": item.get("plus") is True,
            "trialing": item.get("trialing") is True,
            "trial_expires_at": expires if isinstance(expires, str) else None,
            "trial_offers": (
                [o for o in offers if isinstance(o, dict)] if isinstance(offers, list) else []
            ),
        }
    return None


def _oauth_json(text: str, what: str) -> dict[str, Any]:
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


def _compact(**fields: Any) -> dict[str, Any]:
    """Drop ``None`` fields — used where the API rejects explicit nulls."""
    return {k: v for k, v in fields.items() if v is not None}


def _jsonapi_doc(resource_type: str, attributes: Mapping[str, Any]) -> dict[str, Any]:
    """Wrap attributes in a JSON:API request document.

    UNVERIFIED. The one remaining caller (create task_box item) came from the
    skylight-mcp reference, which has no fixtures for it. Three endpoints
    ported from that reference wanted flat bodies instead — chore create and
    reward create (earlier), and list create/update, wire-verified
    2026-12-15: the server reads an envelope as blank fields on create (422)
    and answers 200 while changing nothing on update. Treat this envelope as
    wrong until a capture confirms it for task_box items.

    Confirmed flat: chore create, calendar events, recipes, meal sittings,
    list items, device PATCH, list create/update, message create/PATCH
    (the app's Messages, wire ``nudges``). Inferred flat: reward
    create/update.
    """
    return {"data": {"type": resource_type, "attributes": dict(attributes)}}


def _refresh_payload(refresh_token: str, device_fingerprint: str) -> dict[str, Any]:
    """Form body for the refresh_token grant (mirrors the web app)."""
    return {
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
        "client_id": OAUTH_CLIENT_ID,
        "scope": "everything",
        "skylight_api_client_device_fingerprint": device_fingerprint,
        "skylight_api_client_device_platform": "web",
        "skylight_api_client_device_name": "home-assistant",
        "skylight_api_client_device_os_version": "10",
        "skylight_api_client_device_app_version": "unknown",
        "skylight_api_client_device_hardware": "3",
        "source": "web",
    }


class SkylightAPI:
    """Async Skylight API client.

    The caller owns the aiohttp session (pass Home Assistant's shared session
    via ``async_get_clientsession``); this class never closes it.

    Args:
        session: aiohttp session to make requests with.
        access_token: OAuth2 bearer token.
        refresh_token: OAuth2 refresh token for the automatic 401 cascade.
        device_fingerprint: Device fingerprint Skylight issued at authorization.
        token_update_cb: Async callback invoked with
            ``(access_token, refresh_token, device_fingerprint)`` whenever the
            refresh cascade rotates tokens, so the caller can persist them.
    """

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
        # cacheable=True. The raw text is stored rather than the parsed object
        # so a caller can never mutate another poll's data.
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
        extra_headers: Mapping[str, str] | None = None,
        _retry: bool = True,
    ) -> Any:
        """One API call, with transport failures mapped to SkylightAPIError.

        aiohttp raises TimeoutError/ClientError subtypes that a caller's
        mapped catches may not know about, so an outage or a stall would
        surface as a raw traceback. Wrap at the boundary once; the 401-retry
        re-enters through here and is covered too.
        """
        try:
            return await self._request_once(
                method,
                path,
                params=params,
                json_body=json_body,
                cacheable=cacheable,
                extra_headers=extra_headers,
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
        extra_headers: Mapping[str, str] | None = None,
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
        # Per-route overrides, merged OVER the defaults (a route can present
        # a different client identity — see _MESSAGE_HEADERS) without any
        # other endpoint changing what it sends.
        if extra_headers:
            headers.update(extra_headers)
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
                    return (
                        _parse_json(cached[1], f"{method} {path} (cached body)")
                        if cached[1]
                        else {}
                    )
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
                    extra_headers=extra_headers,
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
                    f"{method} {path} → {resp.status}: {text[:200]}{detail}",
                    status_code=resp.status,
                    response_body=text[:500],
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
                if len(self._etags) >= ETAG_CACHE_MAX_ENTRIES:
                    self._etags.clear()
                self._etags[cache_key] = (etag, text)
            return result

    async def _request_json(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        """_request, narrowed to a JSON object response.

        A 200 whose document is not an object (a list, a scalar) is an API
        error here rather than a silent ``{}``: a caller asking for a
        document and getting a different shape asked for the wrong thing.
        """
        data = await self._request(method, path, **kwargs)
        if not isinstance(data, dict):
            raise SkylightAPIError(
                f"{method} {path} → 200 with an unexpected shape ({type(data).__name__})"
            )
        return data

    async def _request_list(self, method: str, path: str, **kwargs: Any) -> list[Any]:
        """_request, narrowed to a JSON array response.

        The few routes that answer a bare array (the spec's ``type: array``)
        read through here: a document where an array was expected is an API
        error by the same rule as ``_request_json`` in reverse.
        """
        data = await self._request(method, path, **kwargs)
        if not isinstance(data, list):
            raise SkylightAPIError(
                f"{method} {path} → 200 with an unexpected shape ({type(data).__name__})"
            )
        return data

    async def _refresh_access_token(self, stale_token: str | None = None) -> None:
        async with self._refresh_lock:
            if stale_token is not None and self._access_token != stale_token:
                # A concurrent caller refreshed while we waited on the lock;
                # the retry below sends the new token, so skip the re-refresh.
                _LOGGER.debug("Skylight token already refreshed concurrently — reusing it")
                return
            headers = {
                "Content-Type": "application/x-www-form-urlencoded",
                "Accept": "application/json",
                "User-Agent": USER_AGENT,
            }
            try:
                async with self._session.post(
                    OAUTH_URL,
                    data=_refresh_payload(self._refresh_token, self._device_fingerprint),
                    headers=headers,
                    timeout=aiohttp.ClientTimeout(total=OAUTH_TIMEOUT),
                ) as resp:
                    body = await resp.text(errors="replace")
                    if resp.status != 200:
                        raise SkylightAuthError(
                            f"OAuth refresh failed ({resp.status}): {_body_hint(body)}"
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
                    await self._token_update_cb(new_access, new_refresh, self._device_fingerprint)
                except Exception:
                    _LOGGER.exception("Token persistence callback failed")

    # ── Frames and devices ──────────────────────────────────────────────

    async def get_frames(self) -> list[dict[str, Any]]:
        """Frames on the account, as ``{id, name}`` for the config flow.

        ``attributes.name`` is a generated slug ("byrd-malone-7772"), so prefer
        ``household_name`` ("Byrd & Malone") — that's what the app displays and
        what a user will recognise in the frame picker. Each frame also carries
        its Calendar Plus status (``plus``, ``trialing``, ``trial_expires_at``,
        ``plus_trial_offers`` — see :func:`frame_plus`).
        """
        rows = data_rows(
            await self._request("GET", "/api/frames", cacheable=True), "GET /api/frames"
        )
        out = []
        for item in rows:
            fid = item.get("id")
            attrs = _attrs(item)
            name = attrs.get("household_name") or attrs.get("name")
            offers = attrs.get("plus_trial_offers")
            if fid:
                out.append(
                    {
                        "id": str(fid),
                        "name": name or f"Skylight Frame {fid}",
                        "plus": attrs.get("plus") is True,
                        "trialing": attrs.get("trialing") is True,
                        "trial_expires_at": attrs.get("trial_expires_at"),
                        "plus_trial_offers": offers if isinstance(offers, list) else [],
                    }
                )
        return out

    async def get_frame(self, frame_id: str) -> dict[str, Any]:
        return await self._request_json("GET", f"/api/frames/{_id(frame_id)}", cacheable=True)

    async def get_devices(self, frame_id: str) -> list[dict[str, Any]]:
        """List devices attached to a frame.

        Frame-level settings (brightness, slideshow_speed, sleep_mode_on, etc.)
        actually live on the device, not the frame — ``/api/frames/{fid}``
        embeds the device attributes for convenience, but the writable resource
        is ``/api/frames/{fid}/devices/{did}``. Returns each device as a dict
        with ``{id, attributes}``.
        """
        path = f"/api/frames/{_id(frame_id)}/devices"
        rows = data_rows(await self._request("GET", path, cacheable=True), f"GET {path}")
        return [
            {"id": str(d.get("id")), "attributes": _attrs(d)}
            for d in rows
            if d.get("id") is not None
        ]

    async def patch_device(
        self, frame_id: str, device_id: str, attributes: dict[str, Any]
    ) -> dict[str, Any]:
        """PATCH device settings (brightness 0-255, slideshow_speed, sleep_mode_on, …).

        Verified request shape: plain-JSON body, keys sent flat (no JSON:API
        envelope, no ``device`` wrapper). Returns the fresh device resource so
        callers can update local state without a re-fetch.
        """
        return await self._request_json(
            "PATCH",
            f"/api/frames/{_id(frame_id)}/devices/{_id(device_id)}",
            json_body=attributes,
        )

    async def set_device_sleeping(
        self, frame_id: str, device_id: str, sleeping: bool
    ) -> dict[str, Any]:
        """Sleep the screen now (``start_sleep``) or wake it (``end_sleep``).

        This is the app's "Sleep now" — the website has no such control. The
        route was read out of the Android app's bundle (2.36.0,
        ``updateDeviceSleep``): a POST with no body onto one of two action
        paths. Nothing here touches the sleep schedule; the resulting state
        is the device's ``currently_sleeping``.
        """
        action = "start_sleep" if sleeping else "end_sleep"
        return await self._request_json(
            "POST",
            f"/api/frames/{_id(frame_id)}/devices/{_id(device_id)}/{action}",
        )

    async def get_alarms(self, frame_id: str, device_id: str) -> list[dict[str, Any]]:
        """Alarms on a Buddy, as ``{id, attributes}``.

        Only the collection route exists — ``GET .../alarms/{id}`` is a 404.
        """
        path = f"/api/frames/{_id(frame_id)}/devices/{_id(device_id)}/alarms"
        rows = data_rows(await self._request("GET", path), f"GET {path}")
        return [
            {"id": str(a.get("id")), "attributes": _attrs(a)}
            for a in rows
            if a.get("id") is not None
        ]

    async def patch_alarm(
        self, frame_id: str, device_id: str, alarm_id: str, attributes: dict[str, Any]
    ) -> dict[str, Any]:
        """PATCH an alarm (enabled, time "HH:MM", label, volume, rrule, …).

        Flat body like ``patch_device``; an ``{"alarm": {...}}`` wrapper is a 500.
        """
        return await self._request_json(
            "PATCH",
            f"/api/frames/{_id(frame_id)}/devices/{_id(device_id)}/alarms/{_id(alarm_id)}",
            json_body=attributes,
        )

    # ── Calendar ────────────────────────────────────────────────────────

    async def get_calendar_events(
        self, frame_id: str, date_min: str, date_max: str, timezone: str = "UTC"
    ) -> dict[str, Any]:
        return await self._request_json(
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
    ) -> dict[str, Any]:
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
        return await self._request_json(
            "POST", f"/api/frames/{_id(frame_id)}/calendar_events", json_body=body
        )

    async def update_calendar_event(
        self, frame_id: str, event_id: str, attributes: dict[str, Any]
    ) -> dict[str, Any]:
        """Partial update of a calendar event (plain-JSON PUT body).

        Only the keys present in ``attributes`` change. Use wire names:
        ``summary``, ``starts_at``, ``ends_at``, ``all_day``, ``description``,
        ``location``, ``category_ids``, ``rrule``, ``timezone``.
        """
        return await self._request_json(
            "PUT",
            f"/api/frames/{_id(frame_id)}/calendar_events/{_id(event_id)}",
            json_body=attributes,
        )

    async def delete_calendar_event(self, frame_id: str, event_id: str) -> None:
        await self._request_json(
            "DELETE", f"/api/frames/{_id(frame_id)}/calendar_events/{_id(event_id)}"
        )

    async def get_source_calendars(self, frame_id: str) -> dict[str, Any]:
        return await self._request_json(
            "GET", f"/api/frames/{_id(frame_id)}/source_calendars", cacheable=True
        )

    async def get_categories(self, frame_id: str, include_profiles: bool = True) -> dict[str, Any]:
        return await self._request_json(
            "GET",
            f"/api/frames/{_id(frame_id)}/categories",
            params={"include_profiles": "true" if include_profiles else None},
            cacheable=True,
        )

    # ── Lists (shopping / to-do) ────────────────────────────────────────

    async def get_lists(self, frame_id: str) -> dict[str, Any]:
        return await self._request_json("GET", f"/api/frames/{_id(frame_id)}/lists")

    async def create_list(self, frame_id: str, label: str, kind: str, color: str) -> dict[str, Any]:
        """Create a list with a FLAT body.

        Wire-verified 2026-12-15: ``label``, ``kind`` and ``color`` are all
        required at the top level (a JSON:API envelope reads as blank fields,
        422). ``kind`` is ``shopping`` or ``to_do``; the colour is a palette
        hex from ``get_colors()``. The return is the raw JSON:API document:
        ``{"data": {"id", "type", "attributes"}}``.
        """
        return await self._request_json(
            "POST",
            f"/api/frames/{_id(frame_id)}/lists",
            json_body={"label": label, "kind": kind, "color": color},
        )

    async def update_list(
        self, frame_id: str, list_id: str, attributes: dict[str, Any]
    ) -> dict[str, Any]:
        """Partial update of a list with a FLAT body — ``label``, ``kind``, ``color``.

        With a JSON:API envelope the server answers 200 and changes nothing,
        so a rename would silently fail (wire-verified 2026-12-15).
        """
        return await self._request_json(
            "PUT",
            f"/api/frames/{_id(frame_id)}/lists/{_id(list_id)}",
            json_body=dict(attributes),
        )

    async def delete_list(self, frame_id: str, list_id: str) -> None:
        await self._request_json("DELETE", f"/api/frames/{_id(frame_id)}/lists/{_id(list_id)}")

    async def get_list_items(self, frame_id: str, list_id: str) -> dict[str, Any]:
        return await self._request_json(
            "GET",
            f"/api/frames/{_id(frame_id)}/lists/{_id(list_id)}",
            params={"include": "list_items"},
        )

    async def add_list_item(self, frame_id: str, list_id: str, label: str) -> dict[str, Any]:
        return await self._request_json(
            "POST",
            f"/api/frames/{_id(frame_id)}/lists/{_id(list_id)}/list_items",
            json_body={"label": label},
        )

    async def update_list_item(
        self, frame_id: str, list_id: str, item_id: str, attrs: dict[str, Any]
    ) -> dict[str, Any]:
        return await self._request_json(
            "PUT",
            f"/api/frames/{_id(frame_id)}/lists/{_id(list_id)}/list_items/{_id(item_id)}",
            json_body=attrs,
        )

    async def delete_list_item(self, frame_id: str, list_id: str, item_id: str) -> None:
        await self._request_json(
            "DELETE",
            f"/api/frames/{_id(frame_id)}/lists/{_id(list_id)}/list_items/{_id(item_id)}",
        )

    # ── Chores ──────────────────────────────────────────────────────────

    async def get_chores(
        self,
        frame_id: str,
        after: str,
        before: str,
        *,
        filter_linked_to_profile: bool = False,
    ) -> dict[str, Any]:
        """Chores in a date range. Set ``filter_linked_to_profile`` to drop chores
        that aren't assigned to a real family member profile.

        ``include_up_for_grabs`` mirrors the web app, which always asks for
        unclaimed chores; without it they're missing from the feed entirely.
        """
        return await self._request_json(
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
    ) -> dict[str, Any]:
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
        return await self._request_json(
            "POST",
            f"/api/frames/{_id(frame_id)}/chores/create_multiple",
            json_body=body,
        )

    async def update_chore(
        self,
        frame_id: str,
        chore_id: str,
        attributes: dict[str, Any],
    ) -> dict[str, Any]:
        """Partial edit of a chore's own fields (``summary``, ``start``, …).

        Cannot change completion — that's a separate sub-resource, see
        :meth:`complete_chore`.

        INFERRED body: flat, matching the confirmed shapes of both
        :meth:`create_chores` and :meth:`complete_chore`. The route itself hasn't
        been captured; a 4xx here echoes the payload so it can be corrected.
        """
        return await self._request_json(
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
    ) -> dict[str, Any]:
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
        return await self._request_json(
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
    ) -> dict[str, Any]:
        """Un-tick a chore.

        The *same* PUT on the same sub-resource as :meth:`complete_chore`, just
        ``pending`` and with no ``completed_on`` — there is nothing to record a
        date for. Not a DELETE: the collection name reads like one, but the
        endpoint sets a state rather than removing a record. The response clears
        ``completed_on``, ``completed_at`` and ``completed_category``.

        ``instance_date`` and ``instance_time`` follow the same rules as
        completing, and an on-demand chore acquires one *by being completed* —
        so un-ticking it does pass the date that completing it created.
        """
        return await self._request_json(
            "PUT",
            f"/api/frames/{_id(frame_id)}/chores/{_id(chore_id)}/completions",
            json_body=_compact(
                status=CHORE_STATUS_PENDING,
                instance_date=instance_date,
                instance_time=instance_time,
            ),
        )

    async def delete_chore(self, frame_id: str, chore_id: str) -> None:
        """Delete a chore outright — the only way to remove an up-for-grabs
        chore, since it has no assignee and so never appears in a per-member
        todo list."""
        await self._request_json("DELETE", f"/api/frames/{_id(frame_id)}/chores/{_id(chore_id)}")

    # ── Meals ───────────────────────────────────────────────────────────

    async def get_meals(self, frame_id: str, date_min: str, date_max: str) -> dict[str, Any]:
        return await self._request_json(
            "GET",
            f"/api/frames/{_id(frame_id)}/meals/sittings",
            params={
                "date_min": date_min,
                "date_max": date_max,
                "include": "meal_category,meal_recipe",
            },
        )

    async def get_meal_categories(self, frame_id: str) -> dict[str, Any]:
        """Meal slots for the frame (Breakfast, Lunch, Dinner, Snack)."""
        return await self._request_json("GET", f"/api/frames/{_id(frame_id)}/meals/categories")

    async def create_meal_sitting(
        self,
        frame_id: str,
        date: str,
        meal_category_id: str,
        recipe_id: str | None = None,
    ) -> dict[str, Any]:
        """Schedule a meal into a slot on a date (plain-JSON body).

        Omit ``recipe_id`` to block out the slot without picking a recipe.
        """
        body = {
            "date": date,
            "meal_category_id": meal_category_id,
            **_compact(meal_recipe_id=recipe_id),
        }
        return await self._request_json(
            "POST", f"/api/frames/{_id(frame_id)}/meals/sittings", json_body=body
        )

    async def get_recipes(self, frame_id: str, include: str = "meal_category") -> dict[str, Any]:
        return await self._request_json(
            "GET",
            f"/api/frames/{_id(frame_id)}/meals/recipes",
            params={"include": include},
        )

    async def get_recipe(self, frame_id: str, recipe_id: str) -> dict[str, Any]:
        return await self._request_json(
            "GET", f"/api/frames/{_id(frame_id)}/meals/recipes/{_id(recipe_id)}"
        )

    async def create_recipe(
        self,
        frame_id: str,
        summary: str,
        *,
        description: str | None = None,
        meal_category_id: str | None = None,
    ) -> dict[str, Any]:
        """Create a recipe (plain-JSON body, no JSON:API envelope)."""
        body = {
            "summary": summary,
            "description": description,
            **_compact(meal_category_id=meal_category_id),
        }
        return await self._request_json(
            "POST", f"/api/frames/{_id(frame_id)}/meals/recipes", json_body=body
        )

    async def update_recipe(
        self, frame_id: str, recipe_id: str, attributes: dict[str, Any]
    ) -> dict[str, Any]:
        """Partial update of a recipe (plain-JSON PATCH) — ``summary``,
        ``description``, ``meal_category_id``."""
        return await self._request_json(
            "PATCH",
            f"/api/frames/{_id(frame_id)}/meals/recipes/{_id(recipe_id)}",
            json_body=attributes,
        )

    async def delete_recipe(self, frame_id: str, recipe_id: str) -> None:
        await self._request_json(
            "DELETE", f"/api/frames/{_id(frame_id)}/meals/recipes/{_id(recipe_id)}"
        )

    async def add_recipe_to_grocery_list(self, frame_id: str, recipe_id: str) -> dict[str, Any]:
        """Push a recipe's ingredients onto the frame's default grocery list."""
        return await self._request_json(
            "POST",
            f"/api/frames/{_id(frame_id)}/meals/recipes/{_id(recipe_id)}/add_to_grocery_list",
            json_body={},
        )

    # ── Rewards ─────────────────────────────────────────────────────────

    async def get_reward_points(self, frame_id: str) -> list[dict[str, Any]]:
        """Star balances — one plain object per family member.

        The wire answers a bare JSON array, ``[{"category_id": …,
        "current_point_balance": …, "lifetime_points_earned": …}, …]``, not a
        document (live 2026-12-29; the spec's ``RewardPointBalance``). 0.3.0
        read it as a document and raised on every real reply.
        """
        return await self._request_list("GET", f"/api/frames/{_id(frame_id)}/reward_points")

    async def adjust_reward_points(
        self, frame_id: str, category_ids: list[str], points: int
    ) -> dict[str, Any]:
        """Give (positive ``points``) or take away (negative) stars directly.

        The same call the Skylight app's "Give stars" sheet makes: a flat body
        with the members' ``category_ids`` and a signed ``points`` delta, applied
        to each member. Taking stars away needs a Calendar Plus subscription on
        Skylight's side; without it the request is rejected.
        """
        return await self._request_json(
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
    ) -> dict[str, Any]:
        """Redeemable rewards, one record per family member per reward.

        The window bounds also pull in already-redeemed rewards; the web app
        passes a rolling 30 days of both. Each reward carries a *to-one*
        ``category`` relationship — a reward belongs to exactly one member, and
        Skylight duplicates it across members rather than sharing one record.
        """
        return await self._request_json(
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
    ) -> dict[str, Any]:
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
        return await self._request_json(
            "POST", f"/api/frames/{_id(frame_id)}/rewards", json_body=body
        )

    async def update_reward(
        self,
        frame_id: str,
        reward_id: str,
        attributes: dict[str, Any],
        *,
        category_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        """Partial update of a reward (plain-JSON PATCH).

        Only the keys in ``attributes`` change. Flat body for the same reason as
        :meth:`create_reward` — also inferred rather than captured.
        """
        body = dict(attributes)
        if category_ids is not None:
            body["category_ids"] = [str(c) for c in category_ids]
        return await self._request_json(
            "PATCH",
            f"/api/frames/{_id(frame_id)}/rewards/{_id(reward_id)}",
            json_body=body,
        )

    async def delete_reward(self, frame_id: str, reward_id: str) -> None:
        await self._request_json("DELETE", f"/api/frames/{_id(frame_id)}/rewards/{_id(reward_id)}")

    async def redeem_reward(
        self, frame_id: str, reward_id: str, category_id: str | None = None
    ) -> dict[str, Any]:
        """Spend points on a reward. ``category_id`` is the redeeming member."""
        return await self._request_json(
            "POST",
            f"/api/frames/{_id(frame_id)}/rewards/{_id(reward_id)}/redeem",
            json_body=_compact(category_id=category_id),
        )

    async def unredeem_reward(self, frame_id: str, reward_id: str) -> dict[str, Any]:
        """Cancel a redemption and refund the points."""
        return await self._request_json(
            "POST",
            f"/api/frames/{_id(frame_id)}/rewards/{_id(reward_id)}/unredeem",
            json_body={},
        )

    # ── Task box ────────────────────────────────────────────────────────

    async def get_task_box(self, frame_id: str) -> dict[str, Any]:
        """Reusable chore-template items (the frame's 'Task Box').

        Returns a flat list of task_box_item records — the pool the frame
        pulls from when adding an ad-hoc chore from its touchscreen.
        """
        return await self._request_json("GET", f"/api/frames/{_id(frame_id)}/task_box/items")

    async def create_task_box_item(
        self,
        frame_id: str,
        summary: str,
        *,
        emoji_icon: str | None = None,
        routine: bool = False,
        reward_points: int | None = None,
    ) -> dict[str, Any]:
        """Add an unscheduled item to the frame's Task Box — a flat POST body.

        Task box items carry no date — the frame assigns them to a day later.
        The JSON:API envelope this once sent is refused 422 ("Summary can't be
        blank"); the flat body answers 201 with the item — verified live
        2026-12-29 (skylight-cli audit) and again through this library. Nulls
        are sent, not omitted; a flat ``points`` key is silently ignored.
        """
        body = {
            "summary": summary,
            "emoji_icon": emoji_icon,
            "routine": routine,
            "reward_points": reward_points,
        }
        return await self._request_json(
            "POST", f"/api/frames/{_id(frame_id)}/task_box/items", json_body=body
        )

    # ── Photos / media ──────────────────────────────────────────────────

    async def get_albums(self, frame_id: str) -> dict[str, Any]:
        """Photo albums configured on the frame."""
        return await self._request_json("GET", f"/api/frames/{_id(frame_id)}/albums")

    async def get_photos(self, frame_id: str, page_token: str = "__START__") -> dict[str, Any]:
        """The photo feed — uploads are "messages" on the wire, Photos in the app.

        Nouns here follow the app's labels, not the wire slugs: this is
        ``GET /api/frames/{fid}/messages`` (the app's Photos tab), while
        "Messages" in the app — text that renders on the frame — is the
        ``/nudges`` resource behind :meth:`get_messages`.
        """
        return await self._request_json(
            "GET",
            f"/api/frames/{_id(frame_id)}/messages",
            params={"page_token": page_token},
        )

    async def get_photo(self, frame_id: str, photo_id: str) -> dict[str, Any]:
        """One upload's details — the only place a photo's caption lives.

        The feed (``get_photos``) carries no caption field at all (wire
        2026-12-15); the web app reads each photo's details for it
        (``GET /api/frames/{fid}/messages/{id}``: ``caption``,
        ``sender_name``, ``comments_count`` …). Returns the row's
        ``attributes``; a 200 without a data/attributes object is an API
        error, never an empty caption.
        """
        resp = await self._request("GET", f"/api/frames/{_id(frame_id)}/messages/{_id(photo_id)}")
        data = resp.get("data") if isinstance(resp, dict) else None
        attrs = data.get("attributes") if isinstance(data, dict) else None
        if not isinstance(attrs, dict):
            if isinstance(data, dict):
                shape = f"attributes is {type(attrs).__name__}"
            else:
                shape = f"document is {type(resp).__name__}"
            raise SkylightAPIError(f"photo → 200 with an unexpected shape ({shape})")
        return attrs

    async def delete_photo(self, frame_id: str, photo_id: str) -> None:
        """Delete one uploaded photo or video from the frame.

        Uploads are "messages" on the wire (Photos in the app). The website
        deletes one with a plain DELETE on that resource (captured
        2026-12-14, answered 200); there is no bulk route.
        """
        await self._request_json("DELETE", f"/api/frames/{_id(frame_id)}/messages/{_id(photo_id)}")

    async def get_avatars(self) -> dict[str, Any]:
        """Account-wide avatar options (used on family member profiles)."""
        return await self._request_json("GET", "/api/avatars", cacheable=True)

    async def get_colors(self) -> dict[str, Any]:
        """Account-wide colour palette (used on categories and lists)."""
        return await self._request_json("GET", "/api/colors", cacheable=True)

    async def get_cloud_upload_credentials(self) -> dict[str, Any]:
        """Fetch short-lived S3 credentials for uploading media."""
        return await self._request_json("GET", "/api/messages/cloud_upload_credentials")

    async def notify_media_upload(
        self,
        frame_ids: list[str],
        bucket: str,
        key: str,
        etag: str,
        ext: str,
        caption: str = "",
    ) -> dict[str, Any]:
        """Register a completed S3 upload with Skylight → creates message_status records."""
        body = {
            "file_upload": {"bucket": bucket, "etag": f'"{etag}"', "key": key},
            "frame_ids": [str(f) for f in frame_ids],
            "caption": caption,
            "ext": ext,
        }
        return await self._request_json("POST", "/api/messages/uploads", json_body=body)

    async def upload_media(
        self,
        frame_ids: list[str],
        file_data: bytes,
        ext: str,
        content_type: str,
        caption: str = "",
    ) -> dict[str, Any]:
        """End-to-end upload: cloud creds → SigV4 PUT to S3 → notify Skylight.

        Returns the notify_media_upload response containing ``data.message_ids``.
        """
        creds_resp = await self.get_cloud_upload_credentials()
        try:
            data = creds_resp["data"]
            creds = data["credentials"]
            bucket = data["bucket"]
            region = data["region"]
            prefix = data["key_prefix"].rstrip("/")
            missing = [
                k for k in ("access_key_id", "secret_access_key", "session_token") if k not in creds
            ]
            if missing:
                raise KeyError(", ".join(missing))
            if not isinstance(prefix, str) or not prefix:
                raise TypeError("key_prefix must be a non-empty string")
            if not all(isinstance(v, str) and _BUCKET_RE.fullmatch(v) for v in (bucket, region)):
                # A tampered or odd response must not steer the signed PUT to
                # another host — and a bracket would blow up in the URL parser
                # inside the signer, outside this except.
                raise TypeError("bucket and region must be plain host labels")
            if not all(
                isinstance(creds[k], str) and creds[k]
                for k in ("access_key_id", "secret_access_key", "session_token")
            ):
                raise TypeError("credentials must be non-empty strings")
        except (KeyError, TypeError, AttributeError) as err:
            # A 200 with an unexpected shape must not surface as a bare
            # KeyError/TypeError/AttributeError; name the call and what failed.
            raise SkylightAPIError(
                "GET /api/messages/cloud_upload_credentials → 200 but malformed "
                f"({type(err).__name__}: {err}); cannot upload"
            ) from err
        key = f"{prefix}/{_uuid.uuid4()}.{ext}"
        s3_url = _upload.build_s3_put_url(bucket, region, key)

        # SHA-256 of the complete body is CPU-bound: sign it off the event loop
        # so a large video on slow hardware can't hold up the caller.
        put_headers = await asyncio.to_thread(
            _upload.sigv4_sign,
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
                        f"S3 upload failed {resp.status}: {text[:200]}",
                        status_code=resp.status,
                        response_body=text[:500],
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

    # ── Messages (wire resource: nudges) ────────────────────────────────
    #
    # Text that renders full-screen on the frame, optionally read aloud.
    # Verified against the production API 2026-12-28 by byte-identical A/B
    # probes; the integration has no such surface yet, so this section is
    # the library's own. Every route carries _MESSAGE_HEADERS — the gate.

    async def get_messages(self, frame_id: str, after: str, before: str) -> dict[str, Any]:
        """Messages whose ``deliver_at`` falls in ``[after, before]`` (ISO 8601).

        Both bounds are required on the wire (422 ``After is required.`` /
        ``Before is required.``). Returns the raw JSON:API document, ``data``
        an ARRAY of rows — map each with :func:`message_row`. A recurring
        message arrives already expanded: one row per occurrence sharing the
        parent id, so :meth:`delete_message` on any of them removes the whole
        series. A delivered message leaves this list (consumed);
        :meth:`get_message_deliveries` keeps the record. There is no
        single-message GET on the wire; read it from this list.
        """
        path = f"/api/frames/{_id(frame_id)}/nudges"
        return await self._request_json(
            "GET",
            path,
            params={"after": after, "before": before},
            extra_headers=_MESSAGE_HEADERS,
        )

    async def get_message_deliveries(
        self, frame_id: str, after: str, before: str
    ) -> dict[str, Any]:
        """The delivery ledger — what actually rendered, in ``[after, before]``.

        The source of truth when testing. A ``deliver_at`` of about-now
        produces its row the same second; a future one at due time. A message
        that stored but has no row never delivered: check the create echo's
        ``device_ids`` first (empty = the targeting did not take). Rows the
        app's own Send Now produces carry ``nudge_id: null``.
        """
        path = f"/api/frames/{_id(frame_id)}/nudge_deliveries"
        return await self._request_json(
            "GET",
            path,
            params={"after": after, "before": before},
            extra_headers=_MESSAGE_HEADERS,
        )

    async def create_message(
        self,
        frame_id: str,
        body: str,
        deliver_at: str | datetime,
        *,
        all_profiles: bool = True,
        category_ids: Sequence[int | str] | None = None,
        all_devices: bool = True,
        device_ids: Sequence[int | str] | None = None,
        sender_category_id: int | str | None = None,
        rrule: str | None = None,
        recurring_until: str | None = None,
        voice_kind: str = MESSAGE_VOICE_KIRK,
    ) -> dict[str, Any]:
        """Send a Message; returns the flattened row (see :func:`message_row`).

        FLAT request body; the echo is a JSON:API document with ONE object
        under ``data`` (the list wraps an array), decoded here — so
        ``row["device_ids"]`` is the binding proof: empty after a create
        that named devices means the targeting did not take.

        Targeting is the app's own schema. ``all_profiles`` / ``all_devices``
        are always sent (a shape missing either is accepted 200 and never
        renders); ``True`` replaces the matching array, which is then
        omitted — an empty ``category_ids`` beside ``all_profiles=True`` is
        a 422, and a non-empty one is refused here because the flag would
        silently win. With a flag ``False`` the matching array is required,
        in the wire's types because both slips are SILENT: ``category_ids``
        as integers, ``device_ids`` as strings (numeric device ids are
        dropped server-side: 200, no relationship, nothing renders). Both
        are enforced here rather than sent wrong.

        ``deliver_at`` must be offset-aware (``±HH:MM`` or ``Z``); naive is
        stored as UTC. ``voice_kind``: ``kirk_voice`` (default),
        ``parent_voice`` or ``silent`` — ``None`` is a 500, refused here.
        ``sender_category_id`` is the optional "From" line (always carried,
        ``None`` when unset). ``rrule`` with ``recurring_until`` repeats.
        """
        payload: dict[str, Any] = {
            "body": body,
            "all_profiles": _message_flag(all_profiles, "all_profiles"),
            "all_devices": _message_flag(all_devices, "all_devices"),
            "sender_category_id": (
                None
                if sender_category_id is None
                else _message_category_id(sender_category_id, "sender_category_id")
            ),
            "deliver_at": _message_deliver_at(deliver_at),
            "rrule": _message_text(rrule, "rrule"),
            "voice_kind": _message_voice(voice_kind),
        }
        if all_profiles:
            if category_ids:
                raise SkylightAPIError(
                    "refusing category_ids beside all_profiles=True: the flag "
                    "replaces the array and sends to everyone — pass False to "
                    "target them"
                )
        else:
            recipients = _message_category_ids(category_ids, "category_ids")
            if not recipients:
                raise SkylightAPIError(
                    "refusing to create a message with all_profiles=False and no "
                    "category_ids: name at least one recipient, or set "
                    "all_profiles=True"
                )
            payload["category_ids"] = recipients
        if all_devices:
            if device_ids:
                raise SkylightAPIError(
                    "refusing device_ids beside all_devices=True: the flag replaces "
                    "the array and binds every screen — pass False to target them"
                )
        else:
            screens = _message_device_ids(device_ids)
            if not screens:
                raise SkylightAPIError(
                    "refusing to create a message with all_devices=False and no "
                    "device_ids: name at least one screen, or set all_devices=True"
                )
            payload["device_ids"] = screens
        if recurring_until is not None:
            payload["recurring_until"] = _message_text(recurring_until, "recurring_until")
        path = f"/api/frames/{_id(frame_id)}/nudges"
        echo = await self._request_json(
            "POST", path, json_body=payload, extra_headers=_MESSAGE_HEADERS
        )
        return message_row(_data_object(echo, f"POST {path}"))

    async def update_message(
        self, frame_id: str, message_id: str, attributes: Mapping[str, Any]
    ) -> dict[str, Any]:
        """Partial edit of a Message with a FLAT PATCH body; returns the flattened row.

        Only the keys present in ``attributes`` change — wire names:
        ``body``, ``deliver_at``, ``all_profiles``, ``category_ids``,
        ``all_devices``, ``device_ids``, ``sender_category_id``, ``rrule``,
        ``recurring_until``, ``voice_kind``. Explicit nulls are SENT, never
        dropped: clearing a repeat is ``{"rrule": None, "recurring_until":
        None}`` (wire-verified). The typed fields are checked exactly as on
        create — ``voice_kind=None`` is refused because the wire answers
        500 — and ``category_ids`` goes with ``all_profiles``, ``device_ids``
        with ``all_devices``, as the app sends them.
        """
        payload = dict(attributes)
        if "deliver_at" in payload:
            payload["deliver_at"] = _message_deliver_at(payload["deliver_at"])
        if "all_profiles" in payload:
            payload["all_profiles"] = _message_flag(payload["all_profiles"], "all_profiles")
        if "all_devices" in payload:
            payload["all_devices"] = _message_flag(payload["all_devices"], "all_devices")
        if "category_ids" in payload:
            payload["category_ids"] = _message_category_ids(payload["category_ids"], "category_ids")
        if "device_ids" in payload:
            payload["device_ids"] = _message_device_ids(payload["device_ids"])
        if "sender_category_id" in payload:
            sender = payload["sender_category_id"]
            payload["sender_category_id"] = (
                None if sender is None else _message_category_id(sender, "sender_category_id")
            )
        if "rrule" in payload:
            payload["rrule"] = _message_text(payload["rrule"], "rrule")
        if "recurring_until" in payload:
            payload["recurring_until"] = _message_text(
                payload["recurring_until"], "recurring_until"
            )
        if "voice_kind" in payload:
            payload["voice_kind"] = _message_voice(payload["voice_kind"])
        path = f"/api/frames/{_id(frame_id)}/nudges/{_id(message_id)}"
        echo = await self._request_json(
            "PATCH", path, json_body=payload, extra_headers=_MESSAGE_HEADERS
        )
        return message_row(_data_object(echo, f"PATCH {path}"))

    async def delete_message(self, frame_id: str, message_id: str) -> None:
        """Delete a Message.

        On a recurring message this removes the whole series and every future
        occurrence — there is no instance-level delete. A due-but-undelivered
        message deleted before its time never delivers.
        """
        await self._request_json(
            "DELETE",
            f"/api/frames/{_id(frame_id)}/nudges/{_id(message_id)}",
            extra_headers=_MESSAGE_HEADERS,
        )


async def exchange_refresh_token(
    session: aiohttp.ClientSession,
    refresh_token: str,
    device_fingerprint: str = "",
) -> dict[str, Any]:
    """One-shot refresh exchange used to verify tokens (e.g. in a config flow)."""
    headers = {
        "Content-Type": "application/x-www-form-urlencoded",
        "Accept": "application/json",
        "User-Agent": USER_AGENT,
    }
    async with session.post(
        OAUTH_URL,
        data=_refresh_payload(refresh_token, device_fingerprint),
        headers=headers,
        timeout=aiohttp.ClientTimeout(total=OAUTH_TIMEOUT),
    ) as resp:
        text = await resp.text(errors="replace")
        if resp.status != 200:
            raise SkylightAuthError(f"Refresh exchange failed ({resp.status}): {_body_hint(text)}")
        data = _oauth_json(text, "Refresh exchange")
    access = data.get("access_token")
    refresh = data.get("refresh_token")
    if not isinstance(access, str) or not access:
        # Keys only: a partial response can contain a live token.
        raise SkylightAuthError(f"Refresh exchange: no access_token (keys: {sorted(data)})")
    if not isinstance(refresh, str) or not refresh:
        refresh = refresh_token
    return {"access_token": access, "refresh_token": refresh}


async def exchange_authorization_code(
    session: aiohttp.ClientSession,
    code: str,
    code_verifier: str,
    device_fingerprint: str = "",
) -> dict[str, Any]:
    """OAuth2 authorization_code + PKCE exchange used by a config flow.

    The Skylight OAuth server only allows one registered redirect URI (see
    ``const.OAUTH_REDIRECT_URI``), so we always pass that back — the server
    never actually redirects there during a headless flow; the user copies
    the ``?code=...`` value out of their browser's address bar, or a
    :mod:`skylight_api.password_login` sign-in reads it from Skylight's
    redirect without following it.
    """
    payload = {
        "grant_type": "authorization_code",
        "code": code,
        "client_id": OAUTH_CLIENT_ID,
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
        timeout=aiohttp.ClientTimeout(total=OAUTH_TIMEOUT),
    ) as resp:
        text = await resp.text(errors="replace")
        if resp.status != 200:
            raise SkylightAuthError(
                f"Authorization code exchange failed ({resp.status}): {_body_hint(text)}"
            )
        data = _oauth_json(text, "Code exchange")
    access = data.get("access_token")
    refresh = data.get("refresh_token")
    if not isinstance(access, str) or not access or not isinstance(refresh, str) or not refresh:
        # Keys only: a partial response can contain a live token.
        raise SkylightAuthError(f"Code exchange: missing tokens (keys: {sorted(data)})")
    return {"access_token": access, "refresh_token": refresh}
