"""DataUpdateCoordinators for Skylight resources."""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import date, timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntryAuthFailed
from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .const import (
    CALENDAR_SCAN_INTERVAL,
    DOMAIN,
    FRAME_SCAN_INTERVAL,
    LISTS_SCAN_INTERVAL,
    PHOTOS_SCAN_INTERVAL,
    SENSOR_SCAN_INTERVAL,
)
from .lib.skylight_api import (
    SkylightAPI,
    SkylightAPIError,
    SkylightAuthError,
    frame_plus,
)
from .lib.skylight_api.client import _data_rows

_LOGGER = logging.getLogger(__name__)

# How long a calendar range whose live fetch just failed is not retried,
# so an outage degrades once instead of once per open view per poll.
_FETCH_FAILURE_TTL = 60.0


class SkylightCalendarCoordinator(DataUpdateCoordinator):
    """Fetch calendar events + source_calendars for splitting into per-calendar entities."""

    def __init__(
        self,
        hass: HomeAssistant,
        api: SkylightAPI,
        frame_id: str,
        update_interval: int = CALENDAR_SCAN_INTERVAL,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN} calendar {frame_id}",
            update_interval=timedelta(seconds=update_interval),
        )
        self.api = api
        self.frame_id = frame_id
        self._window: tuple[date, date] | None = None
        # Ranges fetched on demand for calendar views outside the poll window:
        # (date_min, date_max) -> (fetched_at, raw response). Short-lived, so a
        # view left open past the poll interval refetches instead of going stale.
        self._extra_windows: dict[tuple[str, str], tuple[float, dict]] = {}
        # key -> monotonic time of the last failed live fetch for that range
        # (negative cache: an outage degrades once per TTL, not per view).
        self._extra_window_failures: dict[tuple[str, str], float] = {}
        # key -> in-flight fetch task, so concurrent views of the same range
        # share one API call instead of stampeding it.
        self._inflight: dict[tuple[str, str], asyncio.Task] = {}

    @property
    def poll_window(self) -> tuple[date, date] | None:
        """The date range the last successful poll actually covered."""
        return self._window

    def covers(self, start: date, end: date) -> bool:
        """Whether the poll window already covers ``[start, end]``."""
        return self._window is not None and start >= self._window[0] and end <= self._window[1]

    def _prune_extra_windows(self) -> None:
        """Drop expired live-window caches and stale failure markers.

        Both dicts would otherwise grow for the life of the entry: ranges
        shift daily even for the same dashboard view, so keys accumulate.
        Called on every successful poll.
        """
        ttl = (
            self.update_interval or timedelta(seconds=CALENDAR_SCAN_INTERVAL)
        ).total_seconds()
        now = time.monotonic()
        for key in [
            key
            for key, (fetched_at, _) in self._extra_windows.items()
            if now - fetched_at >= ttl
        ]:
            self._extra_windows.pop(key, None)
        for key in [
            key
            for key, failed_at in self._extra_window_failures.items()
            if now - failed_at >= _FETCH_FAILURE_TTL
        ]:
            self._extra_window_failures.pop(key, None)

    async def async_fetch_events(self, start: date, end: date) -> dict:
        """Raw events for ``[start, end]``, fetched live beyond the poll window.

        Raises ``SkylightAuthError`` / ``SkylightAPIError``; the caller decides
        whether to degrade. Three guards keep an awkward dashboard from
        hammering the API: a short-lived cache per range (a view left open
        refetches after one poll interval instead of going stale), a
        negative cache so a range whose fetch just failed is not re-hit on
        every render during an outage, and single-flight so concurrent views
        of the same range share one API call.
        """
        key = (start.isoformat(), end.isoformat())
        ttl = (
            self.update_interval or timedelta(seconds=CALENDAR_SCAN_INTERVAL)
        ).total_seconds()
        now = time.monotonic()
        cached = self._extra_windows.get(key)
        if cached is not None:
            fetched_at, payload = cached
            if now - fetched_at < ttl:
                return payload
            # Expired: prune on touch so the dict cannot grow without bound.
            self._extra_windows.pop(key, None)
        failed_at = self._extra_window_failures.get(key)
        if failed_at is not None and now - failed_at < _FETCH_FAILURE_TTL:
            raise SkylightAPIError(f"fetch for {key[0]}..{key[1]} recently failed")
        inflight = self._inflight.get(key)
        if inflight is not None:
            return await asyncio.shield(inflight)
        task = asyncio.create_task(self._async_fetch_events_uncached(key, start, end))
        self._inflight[key] = task

        def _done(finished: asyncio.Task, k=key) -> None:
            # Cleanup belongs to the task: a caller cancelled mid-flight must
            # not unregister a fetch others are still waiting on, and the
            # exception is retrieved here so an abandoned task never logs
            # "exception was never retrieved".
            if self._inflight.get(k) is finished:
                self._inflight.pop(k, None)
            if not finished.cancelled():
                finished.exception()

        task.add_done_callback(_done)
        # shield: the creator awaits like everyone else. Awaiting the task
        # directly would let a cancelled creator cancel the shared fetch.
        return await asyncio.shield(task)

    async def _async_fetch_events_uncached(
        self, key: tuple[str, str], start: date, end: date
    ) -> dict:
        tz = getattr(self.hass.config, "time_zone", "UTC") or "UTC"
        try:
            raw = await self.api.get_calendar_events(
                self.frame_id, key[0], key[1], timezone=tz
            )
        except SkylightAPIError:
            # Auth failures are deliberately not cached: they clear the
            # moment the reauth flow finishes.
            self._extra_window_failures[key] = time.monotonic()
            raise
        self._extra_window_failures.pop(key, None)
        self._extra_windows[key] = (time.monotonic(), raw)
        return raw

    async def _async_update_data(self) -> dict:
        today = dt_util.now().date()
        date_min = (today - timedelta(days=14)).isoformat()
        date_max = (today + timedelta(days=60)).isoformat()
        tz = getattr(self.hass.config, "time_zone", "UTC") or "UTC"
        try:
            events = await self.api.get_calendar_events(
                self.frame_id, date_min, date_max, timezone=tz
            )
        except SkylightAuthError as err:
            raise ConfigEntryAuthFailed(f"Auth failed: {err}") from err
        except SkylightAPIError as err:
            raise UpdateFailed(str(err)) from err
        # Record the window only after a successful fetch, so a failed poll
        # never lets a later view assume data it does not have is cached.
        self._window = (today - timedelta(days=14), today + timedelta(days=60))
        self._prune_extra_windows()

        # Best-effort source_calendars fetch (used to split into per-calendar
        # entities). The flag says whether the list is real: on a failed fetch
        # it is empty, and the entity lifecycle must not read that as "every
        # source was removed".
        source_calendars: list[dict] = []
        source_calendars_ok = False
        try:
            sc_resp = await self.api.get_source_calendars(self.frame_id)
            # `included` carries the calendar_account records holding the real
            # account email. `source_id` is NOT an email for caldav/webcal feeds
            # — it's the full collection URL — so the two are tracked separately.
            accounts = {
                str(inc.get("id")): (inc.get("attributes", {}) or {}).get("email")
                for inc in sc_resp.get("included", []) or []
                if inc.get("type") == "calendar_account"
            }
            for entry in sc_resp.get("data", []):
                a = entry.get("attributes", {})
                account = (
                    ((entry.get("relationships", {}) or {}).get("calendar_account") or {})
                    .get("data")
                    or {}
                )
                source_calendars.append(
                    {
                        "id": str(entry.get("id")),
                        "name": a.get("label") or a.get("name") or a.get("source_id") or f"Calendar {entry.get('id')}",
                        # Matching key for events: calendar_event.calendar_id
                        # equals the source calendar's source_id.
                        "source_id": a.get("source_id"),
                        "account_email": accounts.get(str(account.get("id"))),
                        "editable": a.get("editable"),
                        "default_for_new_events": a.get("default_for_new_events"),
                        "role": a.get("role"),
                        "kind": a.get("kind"),
                    }
                )
        except (SkylightAuthError, SkylightAPIError) as err:
            _LOGGER.debug("source_calendars fetch failed: %s", err)
        else:
            source_calendars_ok = True

        return {
            "events": events,
            "source_calendars": source_calendars,
            "source_calendars_ok": source_calendars_ok,
        }


class SkylightListsCoordinator(DataUpdateCoordinator):
    """Fetch every list + its items."""

    def __init__(
        self,
        hass: HomeAssistant,
        api: SkylightAPI,
        frame_id: str,
        update_interval: int = LISTS_SCAN_INTERVAL,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN} lists {frame_id}",
            update_interval=timedelta(seconds=update_interval),
        )
        self.api = api
        self.frame_id = frame_id
        # False until a poll fetched EVERY list's items: a list whose items
        # fetch failed is absent from `data`, and that must never read as
        # "deleted" (the calendar coordinator's source_calendars_ok rule).
        self.lists_ok = False

    async def _async_update_data(self) -> dict:
        try:
            lists_resp = await self.api.get_lists(self.frame_id)
            # A malformed or empty 200 must fail the poll, not read as "the
            # frame has no lists": the registry cleanup below trusts a clean
            # poll, and an empty-body 200 parses to {} (review round 6).
            if not isinstance(lists_resp, dict) or "data" not in lists_resp:
                raise SkylightAPIError(
                    "lists → 200 with an unexpected shape (no data member)"
                )
            entries = _data_rows(lists_resp, "lists")
        except SkylightAuthError as err:
            raise ConfigEntryAuthFailed(f"Auth failed: {err}") from err
        except SkylightAPIError as err:
            raise UpdateFailed(str(err)) from err

        out: dict[str, dict] = {}
        lists_ok = True
        for entry in entries:
            lid = str(entry.get("id"))
            attrs = entry.get("attributes", {})
            try:
                detail = await self.api.get_list_items(self.frame_id, lid)
            except (SkylightAuthError, SkylightAPIError) as err:
                lists_ok = False
                _LOGGER.warning("Failed to fetch items for list %s: %s", lid, err)
                continue
            items = []
            for inc in detail.get("included", []) or []:
                if inc.get("type") != "list_item":
                    continue
                i_attrs = inc.get("attributes", {})
                items.append(
                    {
                        "id": str(inc.get("id")),
                        "name": i_attrs.get("label", ""),
                        "status": i_attrs.get("status", "pending"),
                        "position": i_attrs.get("position", 0) or 0,
                    }
                )
            items.sort(key=lambda x: x["position"])
            out[lid] = {
                "id": lid,
                "name": attrs.get("label", f"List {lid}"),
                "color": attrs.get("color"),
                "kind": attrs.get("kind"),
                "items": items,
            }
        self.lists_ok = lists_ok
        return out


class SkylightSensorCoordinator(DataUpdateCoordinator):
    """Aggregate chores + meals + rewards + categories for sensors and per-member todos."""

    def __init__(
        self,
        hass: HomeAssistant,
        api: SkylightAPI,
        frame_id: str,
        update_interval: int = SENSOR_SCAN_INTERVAL,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN} sensors {frame_id}",
            update_interval=timedelta(seconds=update_interval),
        )
        self.api = api
        self.frame_id = frame_id
        self._features: dict | None = None

    async def _async_load_features(self) -> None:
        """Cache the frame's ``feature_bundle`` on first use.

        Features track the subscription and hardware, neither of which changes
        while HA is running, so this is fetched once rather than every poll. A
        plan change is picked up on reload.
        """
        if self._features is not None:
            return
        try:
            resp = await self.api.get_frame(self.frame_id)
            attrs = (resp.get("data") or {}).get("attributes") or {}
            self._features = attrs.get("feature_bundle") or {}
        except (SkylightAuthError, SkylightAPIError) as err:
            _LOGGER.debug("feature_bundle fetch failed: %s", err)
            self._features = {}

    def _enabled(self, feature: str) -> bool:
        """Whether a frame app is switched on.

        Fails open: an unrecognised or missing feature is treated as enabled, so
        a payload change upstream can never silently blank a working sensor.
        """
        entry = (self._features or {}).get(feature)
        if not isinstance(entry, dict):
            return True
        return bool(entry.get("enabled", True))

    async def _async_update_data(self) -> dict:
        await self._async_load_features()
        today = dt_util.now().date()
        week_end = (today + timedelta(days=7)).isoformat()
        result: dict = {
            "chores": None,
            "meals": None,
            "meals_included": [],
            "meal_categories": None,
            "reward_points": None,
            "categories": None,
            "task_box": None,
        }
        # Skipping disabled apps saves a request per poll and, more usefully,
        # stops a permanent 4xx from a feature this household doesn't have from
        # looking like a transient failure in the logs.
        if self._enabled("chores"):
            try:
                result["chores"] = await self.api.get_chores(
                    self.frame_id, today.isoformat(), week_end
                )
            except SkylightAuthError as err:
                raise ConfigEntryAuthFailed(f"Auth failed: {err}") from err
            except SkylightAPIError as err:
                _LOGGER.debug("chores fetch failed: %s", err)
            try:
                result["task_box"] = await self.api.get_task_box(self.frame_id)
            except SkylightAuthError as err:
                raise ConfigEntryAuthFailed(f"Auth failed: {err}") from err
            except SkylightAPIError as err:
                _LOGGER.debug("task_box fetch failed: %s", err)
        if self._enabled("meal_planning"):
            try:
                meals = await self.api.get_meals(
                    self.frame_id, today.isoformat(), week_end
                )
                result["meals"] = meals
                # Preserve JSON:API `included` payload for recipe / category label lookup.
                if isinstance(meals, dict):
                    result["meals_included"] = meals.get("included", []) or []
            except SkylightAuthError as err:
                raise ConfigEntryAuthFailed(f"Auth failed: {err}") from err
            except SkylightAPIError as err:
                _LOGGER.debug("meals fetch failed: %s", err)
            # The slots come from the frame: Skylight assigns different meal
            # category IDs per account, so hardcoded ones would leave every
            # slot sensor empty on any other household.
            try:
                result["meal_categories"] = await self.api.get_meal_categories(
                    self.frame_id
                )
            except SkylightAuthError as err:
                raise ConfigEntryAuthFailed(f"Auth failed: {err}") from err
            except SkylightAPIError as err:
                _LOGGER.debug("meal categories fetch failed: %s", err)
        if self._enabled("rewards"):
            try:
                result["reward_points"] = await self.api.get_reward_points(self.frame_id)
            except SkylightAuthError as err:
                raise ConfigEntryAuthFailed(f"Auth failed: {err}") from err
            except SkylightAPIError as err:
                _LOGGER.debug("reward_points fetch failed: %s", err)
        # Categories are not feature-gated: they name the family members every
        # other platform keys off.
        try:
            result["categories"] = await self.api.get_categories(self.frame_id)
        except SkylightAuthError as err:
            raise ConfigEntryAuthFailed(f"Auth failed: {err}") from err
        except SkylightAPIError as err:
            _LOGGER.debug("categories fetch failed: %s", err)
        return result


class SkylightFrameCoordinator(DataUpdateCoordinator):
    """Fetch device settings (brightness, sleep_mode_on, slideshow_speed, name...).

    Despite the name, this coordinator reads and writes the *device* resource
    (``/api/frames/{fid}/devices/{did}``), which is where brightness /
    slideshow_speed / sleep_mode_on actually live. The `/api/frames/{fid}`
    endpoint embeds these attributes on the frame for convenience but treats
    them as read-only — writes there return 404 "Record not found".

    Data shape: ``{"device_id": "5669988", "attributes": {...}}``
    """

    def __init__(
        self,
        hass: HomeAssistant,
        api: SkylightAPI,
        frame_id: str,
        update_interval: int = FRAME_SCAN_INTERVAL,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN} frame {frame_id}",
            update_interval=timedelta(seconds=update_interval),
        )
        self.api = api
        self.frame_id = frame_id
        self._device_id: str | None = None

    @property
    def device_id(self) -> str | None:
        """Cached device_id — becomes available after the first successful refresh."""
        return self._device_id

    async def _async_update_data(self) -> dict:
        try:
            devices = await self.api.get_devices(self.frame_id)
        except SkylightAuthError as err:
            raise ConfigEntryAuthFailed(f"Auth failed: {err}") from err
        except SkylightAPIError as err:
            raise UpdateFailed(str(err)) from err

        if not devices:
            raise UpdateFailed(
                f"Skylight frame {self.frame_id} has no device attached — "
                "cannot control settings"
            )

        # A frame is a 1:1 device pairing in production; if that ever changes we
        # take the first (primary) device deterministically.
        primary = devices[0]
        self._device_id = primary["id"]
        result: dict[str, Any] = {"device_id": primary["id"], "attributes": primary["attributes"]}
        # Calendar Plus status rides along on the frame's poll (best effort: the
        # device read above already validated auth, so a failure here is only
        # the sensor going unknown until the next poll). It comes from the
        # frames payload, not plus_access — see skylight_api.frame_plus.
        try:
            result["plus"] = frame_plus(await self.api.get_frames(), self.frame_id)
        except (SkylightAPIError, SkylightAuthError) as err:
            _LOGGER.debug("frames fetch for Plus status failed: %s", err)
        return result


class SkylightPhotosCoordinator(DataUpdateCoordinator):
    """Fetch latest frame photos (messages feed)."""

    def __init__(
        self,
        hass: HomeAssistant,
        api: SkylightAPI,
        frame_id: str,
        update_interval: int = PHOTOS_SCAN_INTERVAL,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN} photos {frame_id}",
            update_interval=timedelta(seconds=update_interval),
        )
        self.api = api
        self.frame_id = frame_id

    async def _async_update_data(self) -> list[dict]:
        try:
            resp = await self.api.get_photos(self.frame_id)
        except SkylightAuthError as err:
            raise ConfigEntryAuthFailed(f"Auth failed: {err}") from err
        except SkylightAPIError as err:
            # Photos are non-critical — don't kill the whole entry over this.
            _LOGGER.debug("photos fetch failed: %s", err)
            return []
        return resp.get("data", []) if isinstance(resp, dict) else []
