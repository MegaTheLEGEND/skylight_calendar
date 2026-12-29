"""The Skylight Calendar integration."""

from __future__ import annotations

import asyncio
import logging
import math
import mimetypes
import os
import re
from collections.abc import Awaitable, Callable, Mapping
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import voluptuous as vol
from homeassistant.auth.permissions.const import POLICY_CONTROL
from homeassistant.config_entries import ConfigEntry, ConfigEntryNotReady
from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
)
from homeassistant.exceptions import HomeAssistantError, Unauthorized, UnknownUser
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.util import dt as dt_util

from .buddy import SkylightBuddyCoordinator
from .chore_ids import split_chore_uid
from .const import (
    CHORE_COMPLETE_STATUSES,
    CONF_ACCESS_TOKEN,
    CONF_CALENDAR_INTERVAL,
    CONF_DEVICE_FINGERPRINT,
    CONF_FRAME_ID,
    CONF_FRAME_INTERVAL,
    CONF_FRAME_NAME,
    CONF_LISTS_INTERVAL,
    CONF_PHOTOS_INTERVAL,
    CONF_REFRESH_TOKEN,
    CONF_SENSOR_INTERVAL,
    DOMAIN,
    PLATFORM_BINARY_SENSOR,
    PLATFORM_CALENDAR,
    PLATFORM_IMAGE,
    PLATFORM_NUMBER,
    PLATFORM_SENSOR,
    PLATFORM_SWITCH,
    PLATFORM_TIME,
    PLATFORM_TODO,
    SCAN_INTERVAL_OPTIONS,
    SLEEP_NOW_RECORD,
)
from .coordinator import (
    SkylightCalendarCoordinator,
    SkylightFrameCoordinator,
    SkylightListsCoordinator,
    SkylightPhotosCoordinator,
    SkylightSensorCoordinator,
)
from .errors import raise_write_error
from .lib.skylight_api import (
    SkylightAPI,
    SkylightAPIError,
    SkylightAuthError,
    frame_plus,
)
from .lib.skylight_api.client import _data_rows
from .sensor import (
    _all_meal_rows,
    _attrs_of,
    _enrich_meal,
    _meal_category_id,
    _meal_included_maps,
    _meal_slots,
)

_LOGGER = logging.getLogger(__name__)

PLATFORMS = [
    PLATFORM_CALENDAR,
    PLATFORM_TODO,
    PLATFORM_SENSOR,
    PLATFORM_IMAGE,
    PLATFORM_SWITCH,
    PLATFORM_NUMBER,
    PLATFORM_TIME,
    PLATFORM_BINARY_SENSOR,
]


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up a Skylight frame from a config entry."""
    session = async_get_clientsession(hass)

    access_token = entry.data.get(CONF_ACCESS_TOKEN)
    refresh_token = entry.data.get(CONF_REFRESH_TOKEN)
    device_fp = entry.data.get(CONF_DEVICE_FINGERPRINT, "")
    frame_id = entry.data.get(CONF_FRAME_ID)
    frame_name = entry.data.get(CONF_FRAME_NAME) or f"Skylight Frame {frame_id}"

    if not access_token or not refresh_token or not frame_id:
        _LOGGER.error(
            "Skylight config entry incomplete (missing tokens or frame_id) — "
            "please remove and re-add the integration"
        )
        return False

    async def _persist_tokens(new_access: str, new_refresh: str, new_fp: str | None) -> None:
        new_data = {
            **entry.data,
            CONF_ACCESS_TOKEN: new_access,
            CONF_REFRESH_TOKEN: new_refresh,
        }
        if new_fp:
            new_data[CONF_DEVICE_FINGERPRINT] = new_fp
        hass.config_entries.async_update_entry(entry, data=new_data)

    api = SkylightAPI(
        session=session,
        access_token=access_token,
        refresh_token=refresh_token,
        device_fingerprint=device_fp,
        token_update_cb=_persist_tokens,
    )

    def _interval(key: str) -> int:
        return int(entry.options.get(key, SCAN_INTERVAL_OPTIONS[key]))

    calendar_coord = SkylightCalendarCoordinator(
        hass, api, frame_id, _interval(CONF_CALENDAR_INTERVAL)
    )
    lists_coord = SkylightListsCoordinator(
        hass, api, frame_id, _interval(CONF_LISTS_INTERVAL)
    )
    sensor_coord = SkylightSensorCoordinator(
        hass, api, frame_id, _interval(CONF_SENSOR_INTERVAL)
    )
    frame_coord = SkylightFrameCoordinator(
        hass, api, frame_id, _interval(CONF_FRAME_INTERVAL)
    )
    photos_coord = SkylightPhotosCoordinator(
        hass, api, frame_id, _interval(CONF_PHOTOS_INTERVAL)
    )
    buddy_coord = SkylightBuddyCoordinator(
        hass, api, frame_id, _interval(CONF_FRAME_INTERVAL)
    )

    await calendar_coord.async_config_entry_first_refresh()
    await lists_coord.async_config_entry_first_refresh()
    await sensor_coord.async_config_entry_first_refresh()
    await frame_coord.async_config_entry_first_refresh()
    # Photos and Buddies are optional: a "not ready" first refresh must not
    # take the whole entry down. Auth failures are NOT optional — they have
    # to reach the user as a re-auth prompt (the old blanket except swallowed
    # them and left the entry running on a dead token).
    await _optional_first_refresh(photos_coord, "photos")
    await _optional_first_refresh(buddy_coord, "Buddy")

    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = {
        "api": api,
        "frame_id": frame_id,
        "frame_name": frame_name,
        "calendar_coordinator": calendar_coord,
        "lists_coordinator": lists_coord,
        "sensor_coordinator": sensor_coord,
        "frame_coordinator": frame_coord,
        "photos_coordinator": photos_coord,
        "buddy_coordinator": buddy_coord,
        # Setup-time entry data/options, compared by _async_reload_entry so a
        # token-only update (see _persist_tokens) skips the full reload.
        "_setup_snapshot": (dict(entry.data), dict(entry.options)),
    }

    device_registry = dr.async_get(hass)
    device_registry.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, frame_id)},
        manufacturer="Skylight",
        name=frame_name,
        model="Calendar Frame",
    )

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    _async_register_services(hass)
    # Poll intervals are baked into the coordinators at construction, so a change
    # only takes effect on reload.
    entry.async_on_unload(entry.add_update_listener(_async_reload_entry))
    return True


# Entry-data keys that rotate during normal operation; updating them must not
# reload the entry (see _async_reload_entry).
_TOKEN_KEYS = frozenset({CONF_ACCESS_TOKEN, CONF_REFRESH_TOKEN, CONF_DEVICE_FINGERPRINT})


def _tokens_only_changed(
    old_data: Mapping[str, Any],
    new_data: Mapping[str, Any],
    old_options: Mapping[str, Any],
    new_options: Mapping[str, Any],
) -> bool:
    """Whether a config-entry update only rotated auth tokens.

    The client already holds the new tokens in memory (and _persist_tokens
    stores them through async_update_entry), so a reload would tear down every
    platform for an hourly no-op — and strand in-flight requests while no
    entries are loaded.
    """

    def without_tokens(data: Mapping[str, Any]) -> dict:
        return {k: v for k, v in data.items() if k not in _TOKEN_KEYS}

    def without_sleep_record(options: Mapping[str, Any]) -> dict:
        # The Sleeping switch stores the schedule it moved aside in the entry
        # options; that is not a settings change and must not reload anything.
        return {k: v for k, v in options.items() if k != SLEEP_NOW_RECORD}

    return without_tokens(old_data) == without_tokens(new_data) and without_sleep_record(
        old_options
    ) == without_sleep_record(new_options)


async def _optional_first_refresh(coordinator: Any, what: str) -> None:
    """First refresh of an optional platform's coordinator.

    Only ``ConfigEntryNotReady`` is tolerated — Home Assistant's "try again
    later" for a coordinator whose first fetch failed — and it is logged at
    WARNING with the reason, not hidden at DEBUG. (For the photos feed a 5xx,
    a timeout or a non-JSON body never gets here: that coordinator returns an
    empty list instead. For Buddies an API error becomes UpdateFailed →
    NotReady, which is what this tolerates.) ``ConfigEntryAuthFailed`` and
    anything unexpected propagate: an auth failure has to become a re-auth
    prompt, and a bug should fail setup loudly rather than leave a half-alive
    entry.
    """
    try:
        await coordinator.async_config_entry_first_refresh()
    except ConfigEntryNotReady as err:
        # HA raises a message-less NotReady with the real error chained as
        # __cause__; name that rather than a generic translation string.
        _LOGGER.warning(
            "Initial %s refresh failed — continuing without it for now: %s",
            what,
            err.__cause__ or err,
        )


async def _async_reload_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload after the options flow saves — but not for token rotations.

    _persist_tokens stores refreshed tokens through async_update_entry, which
    fires this listener on every routine refresh (~hourly). Reloading there
    tears down all platforms for a no-op; when only token keys moved, refresh
    the snapshot and carry on with the already-updated client.
    """
    runtime = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    snapshot = runtime.get("_setup_snapshot") if runtime else None
    if snapshot is not None and _tokens_only_changed(
        snapshot[0], entry.data, snapshot[1], entry.options
    ):
        runtime["_setup_snapshot"] = (dict(entry.data), dict(entry.options))
        return
    await hass.config_entries.async_reload(entry.entry_id)


SERVICE_UPLOAD_MEDIA = "upload_media"
SERVICE_CREATE_EVENT = "create_event"
SERVICE_UPDATE_EVENT = "update_event"
SERVICE_DELETE_EVENT = "delete_event"
SERVICE_GET_EVENTS = "get_events"
SERVICE_GET_MEALS = "get_meals"
SERVICE_GET_RECIPES = "get_recipes"
SERVICE_GET_REWARDS = "get_rewards"
SERVICE_GET_CALENDARS = "get_calendars"
SERVICE_GET_PHOTOS = "get_photos"
SERVICE_CREATE_CHORE = "create_chore"
SERVICE_UPDATE_CHORE = "update_chore"
SERVICE_COMPLETE_CHORE = "complete_chore"
SERVICE_CREATE_TASK = "create_task"
SERVICE_CREATE_LIST = "create_list"
SERVICE_DELETE_LIST = "delete_list"
SERVICE_DELETE_PHOTO = "delete_photo"
SERVICE_DELETE_CHORE = "delete_chore"
SERVICE_CREATE_REWARD = "create_reward"
SERVICE_REDEEM_REWARD = "redeem_reward"
SERVICE_ADD_STARS = "add_stars"
SERVICE_REMOVE_STARS = "remove_stars"
SERVICE_CREATE_RECIPE = "create_recipe"
SERVICE_PLAN_MEAL = "plan_meal"
SERVICE_ADD_RECIPE_TO_GROCERY_LIST = "add_recipe_to_grocery_list"

_ALLOWED_EXTS = {
    # images
    "jpg", "jpeg", "png", "gif", "heic", "heif", "webp",
    # videos (Skylight app accepts short clips)
    "mp4", "mov", "m4v",
}

# Home Assistant's protection, not the frame's: the upload is read into memory
# whole, so refuse anything larger before the first byte is read. The Skylight
# app enforces its own MAX_UPLOAD_SIZE_MB (2.36.0) whose value is not published;
# the upload-credentials response states no limit, so S3 would take anything.
MAX_UPLOAD_BYTES = 50 * 1024 * 1024


class UploadPathNotAllowed(Exception):
    """Raised inside the upload executor job when the path fails the allowlist.

    It is a plain exception so the job stays free of Home Assistant types and
    the caller translates it into a HomeAssistantError with user-facing advice.
    """


class UploadTooLarge(Exception):
    """Raised inside the upload executor job when the file exceeds MAX_UPLOAD_BYTES.

    Carries the size so the caller can name it; plain, like UploadPathNotAllowed.
    """

    def __init__(self, size: int) -> None:
        super().__init__(f"{size} bytes")
        self.size = size


# Every service accepts an optional frame_id; it's only required when more than
# one frame is configured.
_FRAME_ID_FIELD = {vol.Optional("frame_id"): vol.All(str, vol.Length(min=1))}
# Record ids that end up in a request path: opaque tokens of letters, digits,
# "-" and "_" — Skylight's numeric ids, and the digit-dash chore occurrence
# ids such as 12345-2026-11-11-1400. Anything else — "../x", "a/b", "a?b" —
# is refused here with a validation error; api._id refuses it again at the
# client boundary. (frame_id is an entry selector, resolved by _resolve_entry,
# not one of these.)
_ID = vol.All(cv.string, vol.Match(r"[A-Za-z0-9_-]+\Z"))
_SUMMARY = vol.All(str, vol.Length(min=1))
_POINTS = vol.All(vol.Coerce(int), vol.Range(min=0))


UPLOAD_MEDIA_SCHEMA = vol.Schema(
    {
        vol.Required("file_path"): vol.All(str, vol.Length(min=1)),
        vol.Optional("caption", default=""): str,
        **_FRAME_ID_FIELD,
    }
)

CREATE_EVENT_SCHEMA = vol.Schema(
    {
        vol.Required("summary"): _SUMMARY,
        # A bare date makes an all-day event; a date and time makes a timed one.
        # cv.date first: cv.datetime also accepts a bare date (as midnight).
        vol.Required("start"): vol.Any(cv.date, cv.datetime),
        vol.Optional("end"): vol.Any(cv.date, cv.datetime),
        vol.Optional("description"): cv.string,
        vol.Optional("location"): cv.string,
        # Unlike chores, Skylight keeps one event for all its assignees.
        vol.Optional("assignees"): vol.All(cv.ensure_list, [cv.string]),
        vol.Optional("category_ids"): vol.All(cv.ensure_list, [cv.string]),
        # A connected calendar (Google, iCloud) to sync the event to, by name.
        vol.Optional("calendar"): vol.All(cv.string, vol.Strip, vol.Length(min=1)),
        **_FRAME_ID_FIELD,
    }
)


_EVENT_TIME = vol.Any(cv.date, cv.datetime)  # cv.date first; see CREATE_EVENT_SCHEMA

UPDATE_EVENT_SCHEMA = vol.Schema(
    {
        vol.Required("event_id"): _ID,
        vol.Optional("summary"): _SUMMARY,
        vol.Optional("start"): _EVENT_TIME,
        vol.Optional("end"): _EVENT_TIME,
        vol.Optional("description"): cv.string,
        vol.Optional("location"): cv.string,
        # Replaces the event's family members; an empty list unassigns it.
        vol.Optional("assignees"): vol.All(cv.ensure_list, [cv.string]),
        vol.Optional("category_ids"): vol.All(cv.ensure_list, [cv.string]),
        **_FRAME_ID_FIELD,
    }
)

DELETE_EVENT_SCHEMA = vol.Schema(
    {
        vol.Required("event_id"): _ID,
        **_FRAME_ID_FIELD,
    }
)

GET_CALENDARS_SCHEMA = vol.Schema({**_FRAME_ID_FIELD})

GET_PHOTOS_SCHEMA = vol.Schema(
    {
        vol.Optional("limit", default=25): vol.All(vol.Coerce(int), vol.Range(min=1, max=100)),
        **_FRAME_ID_FIELD,
    }
)

GET_EVENTS_SCHEMA = vol.Schema(
    {
        vol.Optional("start"): cv.date,
        vol.Optional("end"): cv.date,
        vol.Optional("query"): cv.string,
        **_FRAME_ID_FIELD,
    }
)

GET_MEALS_SCHEMA = vol.Schema(
    {
        vol.Optional("start"): cv.date,
        vol.Optional("end"): cv.date,
        vol.Optional("slot"): cv.string,
        **_FRAME_ID_FIELD,
    }
)

GET_RECIPES_SCHEMA = vol.Schema(
    {
        vol.Optional("query"): cv.string,
        vol.Optional("slot"): cv.string,
        **_FRAME_ID_FIELD,
    }
)

GET_REWARDS_SCHEMA = vol.Schema(
    {
        vol.Optional("query"): cv.string,
        vol.Optional("who"): cv.string,
        vol.Optional("include_redeemed", default=False): cv.boolean,
        **_FRAME_ID_FIELD,
    }
)

# How far back skylight.get_rewards looks for redeemed rewards, as the web app does.
REDEEMED_WINDOW = timedelta(days=30)


def _has_assignee(data: dict) -> dict:
    """A normal chore needs an assignee; an up-for-grabs chore is
    intentionally unassigned, so the requirement is skipped in that case."""
    if data.get("up_for_grabs"):
        return data
    if not data.get("assignees") and not data.get("category_ids"):
        raise vol.Invalid(
            "A chore needs an assignee: pass assignees (family member names) "
            "or category_ids (raw IDs), unless up_for_grabs is true."
        )
    return data


def _has_renewal_schedule(data: dict) -> dict:
    """Require one complete scheduling mode for completion-based renewal."""
    interval = data.get("renewal_interval")
    unit = data.get("renewal_unit")
    if (interval is None) != (unit is None):
        raise vol.Invalid("renewal_interval and renewal_unit must be supplied together")
    if interval is not None and (
        data.get("recurrence_set") or data.get("recurring_until")
    ):
        raise vol.Invalid("Renewal cannot be combined with calendar recurrence")
    return data


CREATE_CHORE_SCHEMA = vol.All(
    vol.Schema(
        {
            vol.Required("summary"): _SUMMARY,
            # Either form works, and both accept one value or several — the
            # route creates one chore per assignee.
            vol.Optional("assignees"): vol.All(cv.ensure_list, [cv.string]),
            vol.Optional("category_ids"): vol.All(cv.ensure_list, [cv.string]),
            vol.Optional("start"): cv.date,
            vol.Optional("start_time"): cv.string,
            vol.Optional("description"): cv.string,
            vol.Optional("routine", default=False): cv.boolean,
            vol.Optional("up_for_grabs", default=False): cv.boolean,
            vol.Optional("recurrence_set"): cv.string,
            vol.Optional("recurring_until"): cv.date,
            vol.Optional("renewal_interval"): vol.All(
                vol.Coerce(int), vol.Range(min=1)
            ),
            vol.Optional("renewal_unit"): vol.In(["day", "week", "month"]),
            **_FRAME_ID_FIELD,
        }
    ),
    _has_assignee,
    _has_renewal_schedule,
)


def _has_chore_metadata(data: dict) -> dict:
    """Avoid issuing empty updates or accidentally addressing an occurrence."""
    if not data["chore_id"].isascii() or not data["chore_id"].isdigit():
        raise vol.Invalid("chore_id must be the bare numeric series ID")
    if "emoji" not in data and "reward_points" not in data:
        raise vol.Invalid("Supply emoji or reward_points, or both")
    return data


UPDATE_CHORE_SCHEMA = vol.All(
    vol.Schema(
        {
            vol.Required("chore_id"): _ID,
            vol.Optional("emoji"): vol.All(cv.string, vol.Length(min=1)),
            vol.Optional("reward_points"): _POINTS,
            **_FRAME_ID_FIELD,
        }
    ),
    _has_chore_metadata,
)


def _has_completion_target(data: dict) -> dict:
    """Validate exact chore identity and one explicit completion recipient."""
    # Anything that doesn't parse comes back whole as the "series", so a bad
    # occurrence suffix fails the digit check below.
    series_id = split_chore_uid(data["chore_id"]).series
    if not series_id.isascii() or not series_id.isdigit():
        raise vol.Invalid(
            "chore_id must be a numeric series ID, optionally followed by "
            "-YYYY-MM-DD or -YYYY-MM-DD-HHMM"
        )
    if bool(data.get("assignee")) == bool(data.get("category_id")):
        raise vol.Invalid("Supply exactly one of assignee or category_id")
    if "assignee" in data and not data["assignee"].strip():
        raise vol.Invalid("assignee must contain a family member name")
    return data


COMPLETE_CHORE_SCHEMA = vol.All(
    vol.Schema(
        {
            vol.Required("chore_id"): _ID,
            vol.Optional("assignee"): vol.All(cv.string, vol.Length(min=1)),
            vol.Optional("category_id"): vol.All(cv.string, vol.Length(min=1)),
            vol.Optional("completed_on"): cv.date,
            **_FRAME_ID_FIELD,
        }
    ),
    _has_completion_target,
)


CREATE_TASK_SCHEMA = vol.Schema(
    {
        vol.Required("summary"): _SUMMARY,
        vol.Optional("emoji"): cv.string,
        vol.Optional("reward_points"): _POINTS,
        vol.Optional("routine", default=False): cv.boolean,
        **_FRAME_ID_FIELD,
    }
)

CREATE_LIST_SCHEMA = vol.Schema(
    {
        vol.Required("label"): _SUMMARY,
        vol.Optional("kind", default="to_do"): vol.In(["to_do", "shopping"]),
        vol.Optional("color"): cv.string,
        **_FRAME_ID_FIELD,
    }
)

DELETE_LIST_SCHEMA = vol.Schema(
    {vol.Required("list_id"): _ID, **_FRAME_ID_FIELD}
)

def _has_one_photo_id(data: dict) -> dict:
    """A photo is addressed by photo_id; message_id is the wire's word for an
    upload and the field's old name, kept so existing automations keep
    working — exactly one of the two."""
    if ("photo_id" in data) == ("message_id" in data):
        raise vol.Invalid("Supply exactly one of photo_id or message_id")
    return data


DELETE_PHOTO_SCHEMA = vol.All(
    vol.Schema(
        {vol.Optional("photo_id"): _ID, vol.Optional("message_id"): _ID, **_FRAME_ID_FIELD}
    ),
    _has_one_photo_id,
)

DEPRECATED_FIELDS_WARNED: set[tuple[str, str]] = set()


def _warn_deprecated_field(service: str, field: str, replacement: str) -> None:
    """Say it once per session: a deprecated field still works, but is going."""
    if (service, field) not in DEPRECATED_FIELDS_WARNED:
        DEPRECATED_FIELDS_WARNED.add((service, field))
        _LOGGER.warning(
            "skylight.%s: '%s' is deprecated, use '%s' instead (an upload is a message "
            "on Skylight's wire; the integration says photo)",
            service, field, replacement,
        )

DELETE_CHORE_SCHEMA = vol.Schema(
    {vol.Required("chore_id"): _ID, **_FRAME_ID_FIELD}
)

CREATE_REWARD_SCHEMA = vol.Schema(
    {
        vol.Required("name"): _SUMMARY,
        vol.Required("point_value"): _POINTS,
        vol.Optional("description"): cv.string,
        vol.Optional("emoji"): cv.string,
        vol.Optional("category_ids"): vol.All(cv.ensure_list, [cv.string]),
        vol.Optional("respawn_on_redemption", default=False): cv.boolean,
        **_FRAME_ID_FIELD,
    }
)

REDEEM_REWARD_SCHEMA = vol.Schema(
    {
        vol.Required("reward_id"): _ID,
        vol.Optional("category_id"): _ID,
        **_FRAME_ID_FIELD,
    }
)


def _has_star_recipients(data: dict) -> dict:
    """Stars go to named members or to category IDs, never both or neither."""
    if bool(data.get("who")) == bool(data.get("category_ids")):
        raise vol.Invalid("Supply exactly one of who or category_ids")
    if "who" in data and not all(name.strip() for name in data["who"]):
        raise vol.Invalid("who must contain family member names")
    return data


ADJUST_STARS_SCHEMA = vol.All(
    vol.Schema(
        {
            vol.Required("stars"): vol.All(vol.Coerce(int), vol.Range(min=1, max=10000)),
            vol.Optional("who"): vol.All(cv.ensure_list, [cv.string]),
            vol.Optional("category_ids"): vol.All(cv.ensure_list, [cv.string]),
            **_FRAME_ID_FIELD,
        }
    ),
    _has_star_recipients,
)

CREATE_RECIPE_SCHEMA = vol.Schema(
    {
        vol.Required("summary"): _SUMMARY,
        vol.Optional("description"): cv.string,
        vol.Optional("meal_category_id"): cv.string,
        **_FRAME_ID_FIELD,
    }
)

PLAN_MEAL_SCHEMA = vol.Schema(
    {
        vol.Required("date"): cv.date,
        vol.Required("meal_category_id"): cv.string,
        vol.Optional("recipe_id"): cv.string,
        **_FRAME_ID_FIELD,
    }
)

ADD_RECIPE_TO_GROCERY_LIST_SCHEMA = vol.Schema(
    {vol.Required("recipe_id"): _ID, **_FRAME_ID_FIELD}
)


def _resolve_entry(hass: HomeAssistant, target_frame: str | None) -> dict:
    """Pick the loaded config entry a service call targets."""
    entries = hass.data.get(DOMAIN, {})
    if not entries:
        raise HomeAssistantError("No Skylight config entries loaded.")

    if target_frame:
        entry_data = next(
            (v for v in entries.values() if str(v.get("frame_id")) == str(target_frame)),
            None,
        )
        if entry_data is None:
            raise HomeAssistantError(
                f"No Skylight frame with id={target_frame} configured."
            )
        return entry_data

    if len(entries) > 1:
        raise HomeAssistantError(
            "Multiple Skylight frames configured — pass frame_id to disambiguate."
        )
    return next(iter(entries.values()))


# ── Service actions ─────────────────────────────────────────────────────
# Each takes the resolved client + frame and the validated call data. The
# dispatcher in _make_write_handler owns entry resolution, error translation and
# the follow-up coordinator refresh, so these stay one call each.

ServiceAction = Callable[
    [SkylightAPI, str, Mapping[str, Any]], Awaitable[ServiceResponse]
]


async def _resolve_assignees(
    api: SkylightAPI, frame_id: str, names: list[str]
) -> list[str]:
    """Map family member names onto category IDs.

    Only categories with ``linked_to_profile`` are candidates. A frame's
    category list also holds calendar buckets ("US Holidays", "Garbage Pickup")
    and near-miss names — "Robbie" and "Robbie's Calendar" both exist on a real
    frame — and assigning a chore to one of those is silently wrong rather than
    an error, so they're excluded outright. Exact matches beat substring ones
    for the same reason.
    """
    people: list[tuple[str, str]] = [
        (str(c.get("id")), (c.get("attributes") or {}).get("label") or "")
        for c in (await api.get_categories(frame_id)).get("data", []) or []
        if (c.get("attributes") or {}).get("linked_to_profile")
    ]

    resolved: list[str] = []
    unknown: list[str] = []
    for name in names:
        wanted = name.strip().lower()
        exact = next((cid for cid, label in people if label.lower() == wanted), None)
        partial = next((cid for cid, label in people if wanted in label.lower()), None)
        if match := (exact or partial):
            resolved.append(match)
        else:
            unknown.append(name)

    if unknown:
        known = ", ".join(sorted(label for _, label in people if label)) or "none"
        raise HomeAssistantError(
            f"Unknown Skylight family member(s): {', '.join(unknown)}. "
            f"Known members on this frame: {known}."
        )
    return resolved


async def _create_chore(api: SkylightAPI, frame_id: str, data: Mapping[str, Any]) -> None:
    start: date | None = data.get("start")
    until: date | None = data.get("recurring_until")
    category_ids = list(data.get("category_ids") or [])
    if names := data.get("assignees"):
        category_ids += await _resolve_assignees(api, frame_id, names)
    await api.create_chores(
        frame_id,
        summary=data["summary"],
        start=start.isoformat() if start else None,
        category_ids=category_ids,
        description=data.get("description"),
        start_time=data.get("start_time"),
        routine=data["routine"],
        up_for_grabs=data["up_for_grabs"],
        recurrence_set=data.get("recurrence_set"),
        recurring_until=until.isoformat() if until else None,
        renewal_interval=data.get("renewal_interval"),
        renewal_unit=data.get("renewal_unit"),
    )


def _event_window(start, end):
    """Normalise a start/end pair: (start, end, all_day).

    A bare date is all-day and ends the next day by default (HA's exclusive end
    convention); a date and time is timed and ends an hour later by default.
    Naive times use HA's time zone.
    """
    all_day = not isinstance(start, datetime)
    if end is not None and isinstance(end, datetime) == all_day:
        raise HomeAssistantError(
            "Start and end must both be dates (all-day) or both be date and time."
        )
    if all_day:
        end = end or start + timedelta(days=1)
    else:
        tz = dt_util.get_default_time_zone()
        start = start if start.tzinfo else start.replace(tzinfo=tz)
        end = end or start + timedelta(hours=1)
        end = end if end.tzinfo else end.replace(tzinfo=tz)
    if end <= start:
        raise HomeAssistantError("The event has to end after it starts.")
    return start, end, all_day


def _source_calendar_list(resp: Mapping[str, Any]) -> list[dict]:
    """Flatten a source_calendars response into name, ids and account email."""
    accounts = {
        str(inc.get("id")): (inc.get("attributes") or {}).get("email")
        for inc in resp.get("included", []) or []
        if inc.get("type") == "calendar_account"
    }
    out = []
    for entry in resp.get("data", []) or []:
        a = entry.get("attributes") or {}
        account = (((entry.get("relationships") or {}).get("calendar_account") or {})
                   .get("data") or {})
        account_id = account.get("id") or a.get("calendar_account_id")
        out.append({
            "id": str(entry.get("id")),
            "name": a.get("label") or a.get("name") or a.get("source_id") or "",
            "calendar_id": a.get("source_id"),
            "calendar_account_id": str(account_id) if account_id is not None else None,
            "account_email": accounts.get(str(account_id)),
            "editable": bool(a.get("editable")),
            "default_for_new_events": bool(a.get("default_for_new_events")),
        })
    return out


async def _resolve_calendar(api: SkylightAPI, frame_id: str, wanted: str) -> dict:
    """Find a writable connected calendar by name, "account/name" or id.

    Skylight only copies an event to Google or iCloud when the event names that
    calendar; a matching name alone isn't enough, so an unknown or read-only one
    is an error rather than an event that silently stays on the frame.
    """
    calendars = [
        c for c in _source_calendar_list(await api.get_source_calendars(frame_id))
        if c["editable"] and c["calendar_id"] and c["calendar_account_id"]
    ]
    key = wanted.strip().casefold()

    def labels(c):
        yield c["id"]
        yield c["name"].casefold()
        if c["account_email"]:
            yield f'{c["account_email"]}/{c["name"]}'.casefold()

    matches = [c for c in calendars if key in labels(c)]
    if len(matches) == 1:
        return matches[0]
    known = ", ".join(
        sorted(f'{c["account_email"]}/{c["name"]}' if c["account_email"] else c["name"]
               for c in calendars)
    ) or "none"
    if matches:
        raise HomeAssistantError(
            f"More than one Skylight calendar is called {wanted!r}; "
            f"use account/name. Writable calendars: {known}."
        )
    raise HomeAssistantError(
        f"No writable Skylight calendar called {wanted!r}. Writable calendars: {known}."
    )


async def _calendar_target(api: SkylightAPI, frame_id: str, data: Mapping[str, Any]) -> dict:
    if not (wanted := data.get("calendar")):
        return {}
    cal = await _resolve_calendar(api, frame_id, wanted)
    return {"calendar_account_id": cal["calendar_account_id"], "calendar_id": cal["calendar_id"]}


async def _get_calendars(api: SkylightAPI, frame_id: str, data: Mapping[str, Any]) -> dict:
    """List the connected calendars, so callers know what ``calendar`` accepts."""
    return {"calendars": _source_calendar_list(await api.get_source_calendars(frame_id))}


async def _create_event(api: SkylightAPI, frame_id: str, data: Mapping[str, Any]) -> None:
    """Create an event on the frame, optionally for family members.

    It lands on the frame's own calendar, or on a connected calendar when
    ``calendar`` names one.

    This is what ``calendar.create_event`` can't do: the generic HA action has no
    way to say whose event it is, so events made there show up unassigned.
    """
    start, end, all_day = _event_window(data["start"], data.get("end"))
    category_ids = list(data.get("category_ids") or [])
    if names := data.get("assignees"):
        category_ids += await _resolve_assignees(api, frame_id, names)
    await api.create_calendar_event(
        frame_id,
        summary=data["summary"],
        starts_at=start.isoformat(),
        ends_at=end.isoformat(),
        all_day=all_day,
        description=data.get("description"),
        location=data.get("location"),
        category_ids=list(dict.fromkeys(category_ids)) or None,
        timezone=str(dt_util.get_default_time_zone()),
        **await _calendar_target(api, frame_id, data),
    )


async def _update_event(api: SkylightAPI, frame_id: str, data: Mapping[str, Any]) -> None:
    """Change only the supplied fields of one event, including who it's for."""
    attributes: dict[str, Any] = {}
    if "summary" in data:
        attributes["summary"] = data["summary"]
    for key in ("description", "location"):
        if key in data:
            attributes[key] = data[key] or ""
    if "start" in data:
        start, end, all_day = _event_window(data["start"], data.get("end"))
        attributes.update(
            starts_at=start.isoformat(), ends_at=end.isoformat(), all_day=all_day
        )
    elif "end" in data:
        raise HomeAssistantError("Pass start together with end when moving an event.")
    if "assignees" in data or "category_ids" in data:
        category_ids = list(data.get("category_ids") or [])
        if names := data.get("assignees"):
            category_ids += await _resolve_assignees(api, frame_id, names)
        attributes["category_ids"] = list(dict.fromkeys(category_ids))
    if not attributes:
        raise HomeAssistantError("Nothing to change: pass at least one field to update.")
    attributes["timezone"] = str(dt_util.get_default_time_zone())
    await api.update_calendar_event(frame_id, data["event_id"], attributes)


async def _delete_event(api: SkylightAPI, frame_id: str, data: Mapping[str, Any]) -> None:
    await api.delete_calendar_event(frame_id, data["event_id"])


def _event_category_ids(ev: Mapping[str, Any]) -> list[str]:
    """Family-member (category) IDs on one calendar event, whichever shape the feed uses.

    The create/update body takes a flat ``category_ids`` list, but the read feed has been
    seen to carry members elsewhere, so accept the attribute and JSON:API relationship forms.
    """
    def ids_of(value: Any) -> list[str]:
        if value is None:
            return []
        if isinstance(value, dict):
            value = value.get("data", value)
            if isinstance(value, dict):
                value = [value]
        if not isinstance(value, (list, tuple)):
            value = [value]
        out = []
        for item in value:
            item_id = item.get("id") if isinstance(item, dict) else item
            if item_id not in (None, ""):
                out.append(str(item_id))
        return out

    attrs = ev.get("attributes") or {}
    rels = ev.get("relationships") or {}
    for value in (
        attrs.get("category_ids"), attrs.get("categories"), attrs.get("category_id"),
        rels.get("categories"), rels.get("category"),
    ):
        if found := ids_of(value):
            return found
    _LOGGER.debug(
        "Skylight event %s: no family members found (attribute keys %s, relationship keys %s)",
        ev.get("id"), sorted(attrs), sorted(rels),
    )
    return []


async def _get_events(api: SkylightAPI, frame_id: str, data: Mapping[str, Any]) -> dict:
    """List events with their Skylight IDs and family members (read-only).

    calendar.get_events returns neither, so edits and deletes need this to find
    the event they mean.
    """
    start: date = data.get("start") or dt_util.now().date()
    end: date = data.get("end") or start + timedelta(days=14)
    if end < start:
        raise HomeAssistantError("end must not be before start.")
    query = (data.get("query") or "").strip().casefold()
    names = {
        str(c.get("id")): (c.get("attributes") or {}).get("label") or ""
        for c in (await api.get_categories(frame_id)).get("data", []) or []
    }
    raw = await api.get_calendar_events(
        frame_id, start.isoformat(), (end + timedelta(days=1)).isoformat(),
        timezone=str(dt_util.get_default_time_zone()),
    )
    events = []
    for ev in raw.get("data", []) or []:
        attrs = ev.get("attributes") or {}
        summary = attrs.get("summary") or ""
        if query and query not in summary.casefold():
            continue
        ids = _event_category_ids(ev)
        events.append(
            {
                "event_id": str(ev.get("id")),
                "summary": summary,
                "start": attrs.get("starts_at"),
                "end": attrs.get("ends_at"),
                "all_day": bool(attrs.get("all_day")),
                "location": attrs.get("location") or "",
                "description": attrs.get("description") or "",
                "assignees": [names.get(i, i) for i in ids],
            }
        )
    events.sort(key=lambda e: e["start"] or "")
    return {"events": events}


_GET_MEALS_MAX_DAYS = 366


async def _get_meals(api: SkylightAPI, frame_id: str, data: Mapping[str, Any]) -> dict:
    """Planned meals between two dates, with slot, recipe and per-date counts.

    The ranged companion to the ``all_meals`` sensor: same row shape, so a
    template written against the sensor's ``meals`` attribute works here.
    ``api.get_meals`` already accepts any range; the rows are the frame's
    (slot labels come from its own categories, never a fallback table).
    """
    start: date = data.get("start") or dt_util.now().date()
    end: date = data.get("end") or start + timedelta(days=6)
    if end < start:
        raise HomeAssistantError("end must not be before start.")
    if (end - start).days > _GET_MEALS_MAX_DAYS:
        # One very large sittings call serves no one: a year is the bound.
        raise HomeAssistantError(
            f"get_meals covers at most a year at a time ({_GET_MEALS_MAX_DAYS} days); ask for a narrower range."
        )
    raw = await api.get_meals(frame_id, start.isoformat(), end.isoformat())
    rows = _data_rows(raw, "meals/sittings")
    categories = await api.get_meal_categories(frame_id)
    included = raw.get("included")
    bundle = {
        "meals": rows,
        "meals_included": [i for i in included if isinstance(i, dict)] if isinstance(included, list) else [],
        "meal_categories": categories,
    }
    cats, recipes = _meal_included_maps(bundle)
    slot_names = dict(_meal_slots(bundle))
    # Every category the frame lists, enabled or not: a slot the household
    # switched off gets no sensor (_meal_slots skips it) but a meal sitting
    # in it is still planned, so it must still read with its real label.
    category_rows = categories.get("data") if isinstance(categories, dict) else None
    labels = {
        str(c.get("id")): str(_attrs_of(c).get("label") or "")
        for c in (category_rows if isinstance(category_rows, list) else [])
        if isinstance(c, dict) and c.get("id")
    }
    wanted = str(data.get("slot") or "").strip().casefold()
    by_slot: dict[str, int] = {
        label: 0 for label in dict.fromkeys([*slot_names.values(), *labels.values()]) if label
    }
    by_date: dict[str, int] = {}
    meals: list[dict[str, Any]] = []
    for m, dates in _all_meal_rows(bundle, start.isoformat(), end.isoformat()):
        cat_id = _meal_category_id(m) or ""
        # A slot the household switched off gets no sensor (_meal_slots skips
        # it) but a meal sitting in it is still planned: use the label the
        # frame sent in `included` rather than "Other".
        included_label = str(((cats.get(cat_id) or {}).get("attributes") or {}).get("label") or "")
        slot = slot_names.get(cat_id) or labels.get(cat_id) or included_label or "Other"
        if wanted and wanted not in (slot.casefold(), cat_id.casefold()):
            continue
        by_slot[slot] = by_slot.get(slot, 0) + 1
        for d in dates:
            by_date[d] = by_date.get(d, 0) + 1
        # `category` agrees with `slot`, including for a slot the household
        # switched off (no sensor, but its label is the frame's own).
        entry = _enrich_meal(m, cats, recipes, {**labels, **slot_names})
        entry["slot"] = slot
        entry["dates"] = dates
        meals.append(entry)
    meals.sort(key=lambda e: (e["dates"][0] if e["dates"] else "", e["slot"]))
    return {"meals": meals, "by_slot": by_slot, "by_date": dict(sorted(by_date.items()))}


async def _get_recipes(api: SkylightAPI, frame_id: str, data: Mapping[str, Any]) -> dict:
    """Every recipe saved on the frame, planned or not (read-only).

    The meal sensors and ``get_meals`` only carry recipes that are on the plan;
    this lists the whole recipe box, with the ``recipe_id`` that ``plan_meal``
    and ``add_recipe_to_grocery_list`` need. Skylight sends it in one response
    (no ``meta``; wire-verified 2026-12-28 on an 86-recipe box), so nothing pages.
    """
    query = (data.get("query") or "").strip().casefold()
    wanted = (data.get("slot") or "").strip().casefold()
    raw = await api.get_recipes(frame_id)
    rows = _data_rows(raw, "meals/recipes")
    cats, _ = _meal_included_maps({"meals_included": raw.get("included")})
    recipes: list[dict[str, Any]] = []
    for row in rows:
        if row.get("id") is None:
            continue
        attrs = _attrs_of(row)
        summary = str(attrs.get("summary") or "")
        category_id = _meal_category_id(row)
        slot = str(_attrs_of(cats.get(category_id or "")).get("label") or "")
        if query and query not in summary.casefold():
            continue
        if wanted and wanted not in (slot.casefold(), (category_id or "").casefold()):
            continue
        recipes.append(
            {
                "recipe_id": str(row["id"]),
                "summary": summary,
                "description": attrs.get("description") or "",
                "meal_category_id": category_id,
                "slot": slot,
            }
        )
    recipes.sort(key=lambda r: (r["summary"].casefold(), r["recipe_id"]))
    return {"recipes": recipes}


def _reward_category_id(reward: Mapping[str, Any]) -> str:
    """The family member a reward belongs to: Skylight gives each reward one category."""
    rel = ((reward.get("relationships") or {}).get("category") or {}).get("data")
    if isinstance(rel, dict) and rel.get("id") is not None:
        return str(rel["id"])
    attrs = reward.get("attributes") or {}
    if attrs.get("category_id") is not None:
        return str(attrs["category_id"])
    many = ((reward.get("relationships") or {}).get("categories") or {}).get("data") or []
    return str(many[0].get("id")) if many and isinstance(many[0], dict) else ""


async def _get_rewards(api: SkylightAPI, frame_id: str, data: Mapping[str, Any]) -> dict:
    """List rewards with their IDs, star cost and family member (read-only).

    skylight.redeem_reward needs a reward_id and the member's category_id; nothing else
    gives them. Skylight keeps one reward record per family member, so the same reward
    appears once for each member it was made for.
    """
    query = (data.get("query") or "").strip().casefold()
    who = (data.get("who") or "").strip().casefold()
    include_redeemed = bool(data.get("include_redeemed"))
    names = {
        str(c.get("id")): (c.get("attributes") or {}).get("label") or ""
        for c in (await api.get_categories(frame_id)).get("data", []) or []
    }
    if include_redeemed:
        now = dt_util.now()
        raw = await api.get_rewards(
            frame_id, (now - REDEEMED_WINDOW).isoformat(), now.isoformat()
        )
    else:
        raw = await api.get_rewards(frame_id)
    records = (raw or {}).get("data") or []
    rewards = []
    for reward in records if isinstance(records, list) else []:
        if not isinstance(reward, dict):
            continue
        attrs = reward.get("attributes") or {}
        name = attrs.get("name") or ""
        category_id = _reward_category_id(reward)
        member = names.get(category_id, "")
        redeemed_at = attrs.get("redeemed_at")
        if redeemed_at and not include_redeemed:
            continue
        if query and query not in name.casefold():
            continue
        if who and not member.casefold().startswith(who):
            continue
        rewards.append(
            {
                "reward_id": str(reward.get("id")),
                "name": name,
                "point_value": attrs.get("point_value"),
                "emoji": attrs.get("emoji_icon") or "",
                "description": attrs.get("description") or "",
                "category_id": category_id,
                "who": member,
                "redeemed": bool(redeemed_at),
                "redeemed_at": redeemed_at,
                "stays_available": bool(attrs.get("respawn_on_redemption")),
            }
        )
    rewards.sort(key=lambda r: (r["who"].casefold(), r["point_value"] or 0, r["name"].casefold()))
    return {"rewards": rewards}


# Total time _get_photos may spend reading photo details, so a stalling
# server cannot hold one service call for limit × the request timeout.
_PHOTOS_DETAIL_BUDGET_SECONDS = 30.0


async def _get_photos(api: SkylightAPI, frame_id: str, data: Mapping[str, Any]) -> dict:
    """List the frame's uploaded photos and videos with their IDs (read-only).

    skylight.delete_photo needs the photo ID of an upload (the wire's
    ``message`` row), and the
    latest-photo image entity shows only the newest one. The feed is paged
    (``meta.next_page_token``), so pages are followed until ``limit`` is
    reached. ``has_more`` means "more may exist": something was left on the
    page where the limit hit, or the feed advertised a next page — that next
    page may still hold no media. Items without an ``asset_type`` are not
    media and are skipped, as are rows without a usable id. At most 50 pages
    are read, so a server that keeps minting fresh page tokens cannot keep
    this running.

    Each listed photo's ``caption`` and ``sender_name`` are then read from its
    details — the feed rows carry neither (wire 2026-12-15), and the web app
    reads them the same way. One request per photo; a failed read leaves that
    row's fields empty rather than failing the listing.
    """
    limit = int(data.get("limit") or 25)
    photos: list[dict] = []
    has_more = False
    token = "__START__"
    seen_tokens: set[str] = set()
    for _ in range(50):
        seen_tokens.add(token)
        resp = await api.get_photos(frame_id, token)
        if not isinstance(resp, dict):
            break
        items = resp.get("data")
        meta = resp.get("meta") if isinstance(resp.get("meta"), dict) else {}
        if isinstance(items, list):
            for item in items:
                attrs = item.get("attributes") if isinstance(item, dict) else None
                attrs = attrs if isinstance(attrs, dict) else {}
                if not attrs.get("asset_type"):
                    continue
                photo_id = str(item.get("id") or attrs.get("id") or "")
                if not photo_id:
                    continue
                if len(photos) >= limit:
                    has_more = True
                    break
                photos.append(
                    {
                        "id": photo_id,
                        "caption": attrs.get("caption"),
                        "created_at": attrs.get("created_at"),
                        "asset_type": attrs.get("asset_type"),
                        "status": attrs.get("status"),
                        "sender_id": attrs.get("sender_id"),
                        "sender_name": attrs.get("sender_name"),
                    }
                )
        if has_more or len(photos) >= limit:
            has_more = has_more or bool(meta.get("has_next"))
            break
        token = meta.get("next_page_token")
        token = token if isinstance(token, str) and token else ""
        if not token or not meta.get("has_next") or token in seen_tokens:
            break
    else:
        has_more = True  # hit the page cap: more may exist
    # The feed never carries a caption (wire 2026-12-15: the wire's message row —
    # an upload — has
    # no such field); the web app reads each photo's details for it. One
    # request per listed photo, bounded by ``limit`` and by an overall budget.
    # A failed read leaves that row without a caption rather than failing the
    # listing; an auth failure ends the reads (every further one would only
    # re-trigger a token refresh), as does a spent budget.
    # The loop's clock, not ``import time``: under HA's loader a stdlib import
    # inside this package resolves to a sibling module of the same name (the
    # time.py platform), which has no monotonic (live 2026-12-15).
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _PHOTOS_DETAIL_BUDGET_SECONDS
    for idx, row in enumerate(photos):
        if loop.time() > deadline:
            _LOGGER.debug("Photo details: budget spent; %d rows left without one", len(photos) - idx)
            break
        try:
            detail = await api.get_photo(frame_id, row["id"])
        except SkylightAuthError as err:
            _LOGGER.debug("Photo %s: details unavailable (%s); stopping", row["id"], type(err).__name__)
            break
        except SkylightAPIError as err:
            _LOGGER.debug("Photo %s: details unavailable (%s)", row["id"], type(err).__name__)
            continue
        if not row.get("caption"):
            row["caption"] = detail.get("caption")
        if not row.get("sender_name"):
            row["sender_name"] = detail.get("sender_name")
    return {"photos": photos, "count": len(photos), "has_more": has_more}


async def _update_chore(
    api: SkylightAPI, frame_id: str, data: Mapping[str, Any]
) -> None:
    """Only change explicitly supplied metadata; zero means no star reward."""
    attributes = {}
    if "emoji" in data:
        attributes["emoji_icon"] = data["emoji"]
    if "reward_points" in data:
        # Skylight rejects numeric zero; null is its native no-reward value.
        attributes["reward_points"] = data["reward_points"] or None
    await api.update_chore(frame_id, data["chore_id"], attributes)


async def _complete_chore(
    api: SkylightAPI, frame_id: str, data: Mapping[str, Any]
) -> None:
    """Complete a fresh pending occurrence for one exact family member."""
    members = [
        c for c in (await api.get_categories(frame_id)).get("data", []) or []
        if (c.get("attributes") or {}).get("linked_to_profile") and c.get("id")
    ]
    if "category_id" in data:
        matches = [c for c in members if str(c["id"]) == data["category_id"]]
    else:
        wanted = data["assignee"].strip().casefold()
        matches = [
            c for c in members
            if ((c.get("attributes") or {}).get("label") or "").strip().casefold()
            == wanted
        ]
    if len(matches) != 1:
        raise HomeAssistantError(
            "Completion recipient must identify exactly one family member on this frame"
        )
    category_id = str(matches[0]["id"])
    series_id, instance_date, instance_time = split_chore_uid(data["chore_id"])
    completed_on = data.get("completed_on") or dt_util.now().date()
    day = date.fromisoformat(instance_date) if instance_date else completed_on
    payload = await api.get_chores(
        frame_id, day.isoformat(), (day + timedelta(days=1)).isoformat()
    )
    chores = [
        c for c in payload.get("data", []) or []
        if str(c.get("id")) == data["chore_id"]
    ]
    if len(chores) != 1:
        raise HomeAssistantError("Chore occurrence was not found; refresh its ID first")
    attrs = chores[0].get("attributes") or {}
    if attrs.get("status") in CHORE_COMPLETE_STATUSES or attrs.get(
        "completed_on"
    ) or attrs.get("completed_at"):
        return  # Do not award stars again or change an existing completion's owner.
    if attrs.get("status") != "pending":
        raise HomeAssistantError("Chore does not have a confirmed pending status")
    category = (chores[0].get("relationships") or {}).get("category") or {}
    assigned = (category.get("data") or {}).get("id") or attrs.get("category_id")
    if not attrs.get("up_for_grabs") and str(assigned or "") != category_id:
        raise HomeAssistantError("Chore is assigned to a different family member")
    await api.complete_chore(
        frame_id, series_id, completed_on.isoformat(), instance_date,
        instance_time=instance_time,
        # Only an up-for-grabs completion names its recipient. For a chore
        # that already has an assignee Skylight rejects the field outright
        # (422 "category_id must be blank", seen live) — the member is the
        # chore's own, and the check above has already confirmed it matches.
        category_id=category_id if attrs.get("up_for_grabs") else None,
    )


async def _create_task(api: SkylightAPI, frame_id: str, data: Mapping[str, Any]) -> None:
    await api.create_task_box_item(
        frame_id,
        summary=data["summary"],
        emoji_icon=data.get("emoji"),
        routine=data["routine"],
        reward_points=data.get("reward_points"),
    )


_DEFAULT_LIST_COLOR = "Cyan"
_HEX_RE = re.compile(r"#[0-9A-Fa-f]{6}")  # a palette hex as Skylight writes it


async def _list_color(api: SkylightAPI, color: str | None) -> str:
    """Resolve a list colour to a palette hex from ``GET /api/colors``.

    The server refuses a list without a colour (422 "Color can't be blank"),
    and the palette is what the Skylight app offers for lists, so a colour is
    a palette name or hex, case-insensitive; anything else is refused before
    the list is created. No colour means Cyan, or the first palette entry if
    Skylight ever drops Cyan.

    A failed palette fetch is deliberately NOT translated here: like every
    other write helper, the error propagates to ``_make_write_handler``, whose
    ``raise_write_error`` turns an auth failure into the re-authenticate hint.
    """
    palette = await api.get_colors()
    entries = palette.get("data") if isinstance(palette, dict) else palette
    by_key: dict[str, str] = {}
    titles: dict[str, str] = {}  # lower-cased name → spelling to show the user
    for entry in entries if isinstance(entries, list) else []:
        attrs = entry.get("attributes") if isinstance(entry, dict) and isinstance(entry.get("attributes"), dict) else entry
        if not isinstance(attrs, dict):
            continue
        name, hex_value = attrs.get("name"), attrs.get("hex")
        if not isinstance(name, str) or not isinstance(hex_value, str):
            continue
        name, hex_value = name.strip(), hex_value.strip()
        if not name or not _HEX_RE.fullmatch(hex_value):
            continue
        by_key[name.lower()] = hex_value
        by_key[hex_value.lower()] = hex_value
        titles[name.lower()] = name
    if not by_key:
        raise HomeAssistantError("Skylight returned an empty colour palette; cannot pick a list colour")
    if color is None or not str(color).strip():
        return by_key.get(_DEFAULT_LIST_COLOR.lower()) or next(iter(by_key.values()))
    resolved = by_key.get(str(color).strip().lower())
    if resolved is None:
        raise HomeAssistantError(
            f"Colour '{color}' is not in the Skylight palette. Use a palette name or hex value: "
            + ", ".join(titles.values())
        )
    return resolved


async def _create_list(api: SkylightAPI, frame_id: str, data: Mapping[str, Any]) -> None:
    await api.create_list(
        frame_id,
        label=data["label"],
        kind=data["kind"],
        color=await _list_color(api, data.get("color")),
    )


async def _delete_list(api: SkylightAPI, frame_id: str, data: Mapping[str, Any]) -> None:
    await api.delete_list(frame_id, data["list_id"])


async def _delete_photo(api: SkylightAPI, frame_id: str, data: Mapping[str, Any]) -> None:
    """Delete one uploaded photo or video from the frame.

    The photo_id comes from skylight.get_photos, or the id attribute of the
    latest-photo image entity for the newest upload. ``message_id`` is the
    field's old name (the wire calls an upload a message); it still works and
    logs a deprecation once.
    """
    if "photo_id" not in data:
        _warn_deprecated_field("delete_photo", "message_id", "photo_id")
    await api.delete_photo(frame_id, data["photo_id"] if "photo_id" in data else data["message_id"])


async def _delete_chore(api: SkylightAPI, frame_id: str, data: Mapping[str, Any]) -> None:
    """Delete a chore outright — the only supported way to remove an
    up-for-grabs chore, since it has no assignee and so never appears in a
    per-member todo list (todo.remove_item has nothing to target).

    Accepts an occurrence id as listed in a chores sensor; the route is keyed on
    the series, so the date/time suffix is dropped, as the todo entity does."""
    await api.delete_chore(frame_id, split_chore_uid(data["chore_id"]).series)


async def _create_reward(api: SkylightAPI, frame_id: str, data: Mapping[str, Any]) -> None:
    await api.create_reward(
        frame_id,
        name=data["name"],
        point_value=data["point_value"],
        description=data.get("description"),
        emoji_icon=data.get("emoji"),
        category_ids=data.get("category_ids"),
        respawn_on_redemption=data["respawn_on_redemption"],
    )


async def _redeem_reward(api: SkylightAPI, frame_id: str, data: Mapping[str, Any]) -> None:
    await api.redeem_reward(frame_id, data["reward_id"], data.get("category_id"))


async def _star_recipients(
    api: SkylightAPI, frame_id: str, data: Mapping[str, Any]
) -> list[str]:
    if names := data.get("who"):
        return await _resolve_assignees(api, frame_id, names)
    return list(data["category_ids"])


async def _add_stars(api: SkylightAPI, frame_id: str, data: Mapping[str, Any]) -> None:
    await api.adjust_reward_points(
        frame_id, await _star_recipients(api, frame_id, data), data["stars"]
    )


async def _remove_stars(api: SkylightAPI, frame_id: str, data: Mapping[str, Any]) -> None:
    # Star removal is a Calendar Plus feature on Skylight's side. Ask the
    # account first so the refusal is ours and readable; if the check itself
    # fails, let Skylight's own answer decide (best effort, never a block).
    try:
        plus = frame_plus(await api.get_frames(), frame_id)
    except (SkylightAPIError, SkylightAuthError):
        # Not a subclass pair: an auth failure on the pre-check must also let
        # Skylight's own answer decide (the real call is translated there).
        plus = None
    if plus is not None and plus["active"] is False:
        raise HomeAssistantError(
            "Removing stars needs an active Skylight Calendar Plus subscription; "
            "this account doesn't have one."
        )
    await api.adjust_reward_points(
        frame_id, await _star_recipients(api, frame_id, data), -data["stars"]
    )


async def _create_recipe(api: SkylightAPI, frame_id: str, data: Mapping[str, Any]) -> dict:
    """Create a recipe and return its ID, ready for ``plan_meal``.

    By the time the reply is read the recipe exists, so a reply without an ID
    is ``None`` rather than an error: an error would invite a retry, and the
    retry would make a second copy. On the wire (2026-12-28) Skylight answers a
    create with a single ``data`` object carrying the new id; a recipe without
    a slot is refused outright (400, "categoryless recipes"), so callers pass
    ``meal_category_id`` in practice.
    """
    created = await api.create_recipe(
        frame_id,
        summary=data["summary"],
        description=data.get("description"),
        meal_category_id=data.get("meal_category_id"),
    )
    row = created.get("data") if isinstance(created, dict) else None
    if isinstance(row, list):  # guard only: a list-shaped reply, as planned meals come
        row = row[0] if row else None
    recipe_id = row.get("id") if isinstance(row, dict) else None
    return {"recipe_id": None if recipe_id is None else str(recipe_id)}


async def _plan_meal(api: SkylightAPI, frame_id: str, data: Mapping[str, Any]) -> None:
    await api.create_meal_sitting(
        frame_id,
        date=data["date"].isoformat(),
        meal_category_id=data["meal_category_id"],
        recipe_id=data.get("recipe_id"),
    )


async def _add_recipe_to_grocery(
    api: SkylightAPI, frame_id: str, data: Mapping[str, Any]
) -> None:
    await api.add_recipe_to_grocery_list(frame_id, data["recipe_id"])


# (service name, schema, coordinator to refresh afterwards, action)
_WRITE_SERVICES: tuple[tuple[str, vol.Schema, str, ServiceAction], ...] = (
    (SERVICE_CREATE_EVENT, CREATE_EVENT_SCHEMA, "calendar_coordinator", _create_event),
    (SERVICE_UPDATE_EVENT, UPDATE_EVENT_SCHEMA, "calendar_coordinator", _update_event),
    (SERVICE_DELETE_EVENT, DELETE_EVENT_SCHEMA, "calendar_coordinator", _delete_event),
    (SERVICE_CREATE_CHORE, CREATE_CHORE_SCHEMA, "sensor_coordinator", _create_chore),
    (SERVICE_UPDATE_CHORE, UPDATE_CHORE_SCHEMA, "sensor_coordinator", _update_chore),
    (SERVICE_COMPLETE_CHORE, COMPLETE_CHORE_SCHEMA, "sensor_coordinator", _complete_chore),
    (SERVICE_CREATE_TASK, CREATE_TASK_SCHEMA, "sensor_coordinator", _create_task),
    (SERVICE_CREATE_LIST, CREATE_LIST_SCHEMA, "lists_coordinator", _create_list),
    (SERVICE_DELETE_LIST, DELETE_LIST_SCHEMA, "lists_coordinator", _delete_list),
    (SERVICE_DELETE_PHOTO, DELETE_PHOTO_SCHEMA, "photos_coordinator", _delete_photo),
    (SERVICE_DELETE_CHORE, DELETE_CHORE_SCHEMA, "sensor_coordinator", _delete_chore),
    (SERVICE_CREATE_REWARD, CREATE_REWARD_SCHEMA, "sensor_coordinator", _create_reward),
    (SERVICE_REDEEM_REWARD, REDEEM_REWARD_SCHEMA, "sensor_coordinator", _redeem_reward),
    (SERVICE_ADD_STARS, ADJUST_STARS_SCHEMA, "sensor_coordinator", _add_stars),
    (SERVICE_REMOVE_STARS, ADJUST_STARS_SCHEMA, "sensor_coordinator", _remove_stars),
    (SERVICE_CREATE_RECIPE, CREATE_RECIPE_SCHEMA, "sensor_coordinator", _create_recipe),
    (SERVICE_PLAN_MEAL, PLAN_MEAL_SCHEMA, "sensor_coordinator", _plan_meal),
    (
        SERVICE_ADD_RECIPE_TO_GROCERY_LIST,
        ADD_RECIPE_TO_GROCERY_LIST_SCHEMA,
        "lists_coordinator",
        _add_recipe_to_grocery,
    ),
)

# Write services that return data when the caller asks for it.
_WRITE_SERVICES_WITH_RESPONSE = frozenset({SERVICE_CREATE_RECIPE})

_ALL_SERVICES = (
    SERVICE_UPLOAD_MEDIA,
    SERVICE_GET_EVENTS,
    SERVICE_GET_MEALS,
    SERVICE_GET_RECIPES,
    SERVICE_GET_REWARDS,
    SERVICE_GET_CALENDARS,
    SERVICE_GET_PHOTOS,
    *(name for name, *_ in _WRITE_SERVICES),
)


async def _async_authorize_frame_write(
    hass: HomeAssistant, call: ServiceCall, frame_id: str
) -> None:
    """Require control of the selected frame's aggregate calendar.

    HA's generic service dispatch preserves user context but does not enforce
    entity permissions for domain services. Context-free trusted automations
    retain their existing behavior. Media upload and photo deletion — the two
    surfaces that change what the family sees on the frame — additionally
    need an admin.
    """
    if not call.context.user_id:
        return
    user = await hass.auth.async_get_user(call.context.user_id)
    if user is None:
        raise UnknownUser(context=call.context)
    if not user.is_active:
        raise Unauthorized(context=call.context)
    if call.service in (SERVICE_UPLOAD_MEDIA, SERVICE_DELETE_PHOTO):
        if not user.is_admin:
            raise Unauthorized(context=call.context)
        return
    registry = er.async_get(hass)
    entity_id = registry.async_get_entity_id(
        "calendar", DOMAIN, f"skylight_{frame_id}_calendar"
    )
    if entity_id is None or not user.permissions.check_entity(entity_id, POLICY_CONTROL):
        raise Unauthorized(context=call.context)


def _make_write_handler(
    hass: HomeAssistant, coordinator_key: str, action: ServiceAction
):
    """Wrap a service action with entry resolution, error mapping and a refresh."""

    async def _handler(call: ServiceCall) -> ServiceResponse:
        entry_data = _resolve_entry(hass, call.data.get("frame_id"))
        await _async_authorize_frame_write(hass, call, entry_data["frame_id"])
        try:
            response = await action(entry_data["api"], entry_data["frame_id"], call.data)
        except (SkylightAPIError, SkylightAuthError) as err:
            raise_write_error(
                err,
                auth_action=f"calling skylight.{call.service}",
                api_message=f"Skylight rejected {DOMAIN}.{call.service}: {err}",
            )
        coordinator = entry_data.get(coordinator_key)
        if coordinator is not None:
            await coordinator.async_request_refresh()
        return response

    return _handler


def _async_register_services(hass: HomeAssistant) -> None:
    """Register domain-level services once. Idempotent."""
    if hass.services.has_service(DOMAIN, SERVICE_UPLOAD_MEDIA):
        return

    async def _handle_upload_media(call: ServiceCall) -> None:
        file_path = call.data["file_path"]
        caption = call.data.get("caption", "") or ""

        entry_data = _resolve_entry(hass, call.data.get("frame_id"))
        await _async_authorize_frame_write(hass, call, entry_data["frame_id"])
        api: SkylightAPI = entry_data["api"]
        frame_id: str = entry_data["frame_id"]

        # Four things here touch the filesystem — the allowlist check
        # (hass.config.is_allowed_path does Path.exists() and resolve()), the
        # existence stat, the size check on the open handle and the read — so
        # all four run inside the executor job below, in that order: a
        # disallowed path is refused before it is ever stat'ed, and an
        # oversized file before more than MAX_UPLOAD_BYTES + 1 are read.
        # Path(), expanduser() and suffix are cheap.
        path = Path(file_path).expanduser()

        def _read_upload() -> bytes:
            # Enforce allowlist_external_dirs so users can't sneak arbitrary reads.
            if not hass.config.is_allowed_path(str(path)):
                raise UploadPathNotAllowed(str(path))
            if not path.is_file():
                raise FileNotFoundError(f"File not found: {path}")
            # Size from the open handle, then a bounded read: the cap holds even
            # if the file grows or is swapped between the stat and the read, or
            # if a filesystem reports an inaccurate size.
            with path.open("rb") as handle:
                size = os.fstat(handle.fileno()).st_size
                if size > MAX_UPLOAD_BYTES:
                    raise UploadTooLarge(size)
                data = handle.read(MAX_UPLOAD_BYTES + 1)
            if len(data) > MAX_UPLOAD_BYTES:
                raise UploadTooLarge(len(data))
            return data

        ext = path.suffix.lstrip(".").lower() or "jpg"
        if ext not in _ALLOWED_EXTS:
            raise HomeAssistantError(
                f"Extension .{ext} not supported. Allowed: "
                + ", ".join(sorted(_ALLOWED_EXTS))
            )
        content_type = mimetypes.guess_type(str(path))[0] or f"image/{ext}"

        # Allowlist check + stat + read, all off the event loop.
        try:
            file_data = await hass.async_add_executor_job(_read_upload)
        except FileNotFoundError as err:
            raise HomeAssistantError(str(err)) from err
        except UploadPathNotAllowed as err:
            raise HomeAssistantError(
                f"{err} is not under a path Home Assistant is allowed to read. "
                "Put the file in /config/www or your media folder (/media, or "
                "/config/media on Core), or add its folder to "
                "homeassistant.allowlist_external_dirs in configuration.yaml."
            ) from err
        except UploadTooLarge as err:
            # Round UP to one decimal so a file just over the cap never reads
            # as "50.0 MB ... limited to 50 MB". 1024-based units, called MB
            # as file managers do; the limit is the same number either way.
            size_mb = math.ceil(err.size / 104857.6) / 10
            raise HomeAssistantError(
                f"{path.name} is {size_mb:.1f} MB; uploads are limited to "
                f"{MAX_UPLOAD_BYTES // (1024 * 1024)} MB."
            ) from err
        except OSError as err:
            raise HomeAssistantError(f"Could not read {path}: {err}") from err

        _LOGGER.info(
            "Skylight upload_media: uploading %s (%d bytes, %s) to frame %s",
            path.name, len(file_data), content_type, frame_id,
        )
        try:
            result = await api.upload_media(
                frame_ids=[frame_id],
                file_data=file_data,
                ext=ext,
                content_type=content_type,
                caption=caption,
            )
        except (SkylightAPIError, SkylightAuthError) as err:
            raise_write_error(
                err,
                auth_action="uploading media",
                api_message=f"Skylight upload failed: {err}",
            )

        # the wire's upload reply calls them message_ids; here they are photo ids
        photo_ids = (result or {}).get("data", {}).get("message_ids", [])
        _LOGGER.info(
            "Skylight upload_media: success, photo_ids=%s (frame %s)",
            photo_ids, frame_id,
        )

        # Kick the photos coordinator to refresh quickly so image.<frame>_latest_photo
        # updates within seconds instead of waiting for the next scheduled poll.
        photos_coord: SkylightPhotosCoordinator | None = entry_data.get(
            "photos_coordinator"
        )
        if photos_coord is not None:
            await photos_coord.async_request_refresh()

    hass.services.async_register(
        DOMAIN, SERVICE_UPLOAD_MEDIA, _handle_upload_media, schema=UPLOAD_MEDIA_SCHEMA
    )

    for name, schema, coordinator_key, action in _WRITE_SERVICES:
        hass.services.async_register(
            DOMAIN,
            name,
            _make_write_handler(hass, coordinator_key, action),
            schema=schema,
            supports_response=(
                SupportsResponse.OPTIONAL
                if name in _WRITE_SERVICES_WITH_RESPONSE
                else SupportsResponse.NONE
            ),
        )

    async def _handle_get_events(call: ServiceCall) -> ServiceResponse:
        entry_data = _resolve_entry(hass, call.data.get("frame_id"))
        await _async_authorize_frame_write(hass, call, entry_data["frame_id"])
        try:
            return await _get_events(entry_data["api"], entry_data["frame_id"], call.data)
        except (SkylightAPIError, SkylightAuthError) as err:
            raise_write_error(
                err,
                auth_action="fetching events",
                api_message=f"Skylight rejected {DOMAIN}.get_events: {err}",
            )

    hass.services.async_register(
        DOMAIN, SERVICE_GET_EVENTS, _handle_get_events,
        schema=GET_EVENTS_SCHEMA, supports_response=SupportsResponse.ONLY,
    )

    async def _handle_get_meals(call: ServiceCall) -> ServiceResponse:
        entry_data = _resolve_entry(hass, call.data.get("frame_id"))
        await _async_authorize_frame_write(hass, call, entry_data["frame_id"])
        try:
            return await _get_meals(entry_data["api"], entry_data["frame_id"], call.data)
        except (SkylightAPIError, SkylightAuthError) as err:
            raise_write_error(
                err,
                auth_action="fetching meals",
                api_message=f"Skylight rejected {DOMAIN}.get_meals: {err}",
            )

    hass.services.async_register(
        DOMAIN, SERVICE_GET_MEALS, _handle_get_meals,
        schema=GET_MEALS_SCHEMA, supports_response=SupportsResponse.ONLY,
    )

    async def _handle_get_recipes(call: ServiceCall) -> ServiceResponse:
        entry_data = _resolve_entry(hass, call.data.get("frame_id"))
        await _async_authorize_frame_write(hass, call, entry_data["frame_id"])
        try:
            return await _get_recipes(entry_data["api"], entry_data["frame_id"], call.data)
        except (SkylightAPIError, SkylightAuthError) as err:
            raise_write_error(
                err,
                auth_action="fetching recipes",
                api_message=f"Skylight rejected {DOMAIN}.get_recipes: {err}",
            )

    hass.services.async_register(
        DOMAIN, SERVICE_GET_RECIPES, _handle_get_recipes,
        schema=GET_RECIPES_SCHEMA, supports_response=SupportsResponse.ONLY,
    )

    async def _handle_get_rewards(call: ServiceCall) -> ServiceResponse:
        entry_data = _resolve_entry(hass, call.data.get("frame_id"))
        await _async_authorize_frame_write(hass, call, entry_data["frame_id"])
        try:
            return await _get_rewards(entry_data["api"], entry_data["frame_id"], call.data)
        except (SkylightAPIError, SkylightAuthError) as err:
            raise_write_error(
                err,
                auth_action="fetching rewards",
                api_message=f"Skylight rejected {DOMAIN}.get_rewards: {err}",
            )

    hass.services.async_register(
        DOMAIN, SERVICE_GET_REWARDS, _handle_get_rewards,
        schema=GET_REWARDS_SCHEMA, supports_response=SupportsResponse.ONLY,
    )

    async def _handle_get_calendars(call: ServiceCall) -> ServiceResponse:
        entry_data = _resolve_entry(hass, call.data.get("frame_id"))
        await _async_authorize_frame_write(hass, call, entry_data["frame_id"])
        try:
            return await _get_calendars(entry_data["api"], entry_data["frame_id"], call.data)
        except (SkylightAPIError, SkylightAuthError) as err:
            raise_write_error(
                err,
                auth_action="fetching calendars",
                api_message=f"Skylight rejected {DOMAIN}.get_calendars: {err}",
            )

    hass.services.async_register(
        DOMAIN, SERVICE_GET_CALENDARS, _handle_get_calendars,
        schema=GET_CALENDARS_SCHEMA, supports_response=SupportsResponse.ONLY,
    )

    async def _handle_get_photos(call: ServiceCall) -> ServiceResponse:
        entry_data = _resolve_entry(hass, call.data.get("frame_id"))
        await _async_authorize_frame_write(hass, call, entry_data["frame_id"])
        try:
            return await _get_photos(entry_data["api"], entry_data["frame_id"], call.data)
        except (SkylightAPIError, SkylightAuthError) as err:
            raise_write_error(
                err,
                auth_action="fetching photos",
                api_message=f"Skylight rejected {DOMAIN}.get_photos: {err}",
            )

    hass.services.async_register(
        DOMAIN, SERVICE_GET_PHOTOS, _handle_get_photos,
        schema=GET_PHOTOS_SCHEMA, supports_response=SupportsResponse.ONLY,
    )


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        hass.data[DOMAIN].pop(entry.entry_id, None)
        # Remove the shared services when the last entry unloads.
        if not hass.data.get(DOMAIN):
            for name in _ALL_SERVICES:
                if hass.services.has_service(DOMAIN, name):
                    hass.services.async_remove(DOMAIN, name)
    return unload_ok
