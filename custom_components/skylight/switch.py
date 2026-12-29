"""Switch platform: boolean Skylight device settings, and the sleeping switch.

Every switch here is state-first: ``is_on`` is a value the device reports, and
``turn_on`` / ``turn_off`` change it. The setting switches PATCH one attribute;
the sleeping switch does what puts the screen to sleep on that frame: the
app's "Sleep now" / wake action where the frame honours it, and the sleep
schedule on a Calendar frame (see ``SkylightSleepingSwitch``).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from homeassistant.components.switch import SwitchEntity, SwitchEntityDescription
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_call_later, async_track_point_in_time
from homeassistant.util import dt as dt_util

from .buddy import SkylightBuddyEntity, add_new_entities
from .const import DOMAIN, SLEEP_NOW_RECORD
from .entity import SkylightDeviceEntity
from .errors import raise_write_error
from .lib.skylight_api import SkylightAPIError, SkylightAuthError

_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True, kw_only=True)
class SkylightSwitchDescription(SwitchEntityDescription):
    """A boolean device attribute. ``key`` is the wire name."""

    unique_suffix: str | None = None


SWITCHES: tuple[SkylightSwitchDescription, ...] = (
    # No entity_category: this one predates the others and is a day-to-day
    # control rather than configuration. Categorising it now would move it on
    # every existing user's device page.
    SkylightSwitchDescription(
        key="sleep_mode_on",
        unique_suffix="sleep_mode",
        name="Sleep mode",
        icon="mdi:sleep",
    ),
    SkylightSwitchDescription(
        key="nightlight",
        name="Night light",
        icon="mdi:weather-night",
        entity_category=EntityCategory.CONFIG,
    ),
    SkylightSwitchDescription(
        key="show_caption",
        name="Show captions",
        icon="mdi:closed-caption-outline",
        entity_category=EntityCategory.CONFIG,
    ),
    SkylightSwitchDescription(
        key="show_heart",
        name="Show heart",
        icon="mdi:heart-outline",
        entity_category=EntityCategory.CONFIG,
    ),
    SkylightSwitchDescription(
        key="blur_effect",
        name="Blur effect",
        icon="mdi:blur",
        entity_category=EntityCategory.CONFIG,
    ),
    SkylightSwitchDescription(
        key="start_sound",
        name="Start sound",
        icon="mdi:volume-high",
        entity_category=EntityCategory.CONFIG,
    ),
    SkylightSwitchDescription(
        key="side_by_side",
        name="Side by side",
        icon="mdi:view-split-vertical",
        entity_category=EntityCategory.CONFIG,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    data = hass.data[DOMAIN][entry.entry_id]
    async_add_entities(
        SkylightDeviceSwitch(
            data["frame_coordinator"],
            data["api"],
            data["frame_id"],
            data["frame_name"],
            description,
        )
        for description in SWITCHES
    )
    async_add_entities(
        [
            SkylightSleepingSwitch(
                data["frame_coordinator"], data["api"], data["frame_id"], data["frame_name"], entry
            )
        ]
    )

    buddy = data["buddy_coordinator"]

    def _buddy_entities(device_id: str, alarm_id: str | None) -> list:
        if alarm_id:
            return [SkylightAlarmSwitch(buddy, data["frame_id"], device_id, alarm_id)]
        return [SkylightBuddySwitch(buddy, data["frame_id"], device_id, "nightlight")]

    add_new_entities(entry, buddy, async_add_entities, _buddy_entities)


class SkylightDeviceSwitch(SkylightDeviceEntity, SwitchEntity):
    entity_description: SkylightSwitchDescription

    def __init__(
        self, coordinator, api, frame_id, frame_name, description
    ) -> None:
        super().__init__(
            coordinator,
            api,
            frame_id,
            frame_name,
            description.key,
            description.unique_suffix,
        )
        self.entity_description = description

    @property
    def is_on(self) -> bool | None:
        raw = self._raw_value
        return None if raw is None else bool(raw)

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._async_patch(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._async_patch(False)


def _parse_hhmm(value: object) -> time | None:
    try:
        hour, minute = str(value).split(":")[:2]
        return time(int(hour), int(minute))
    except (TypeError, ValueError):
        return None


def _in_window(now: time, sleeps: time, wakes: time) -> bool:
    """Whether ``now`` is inside a daily sleep window, which may wrap past midnight."""
    if sleeps == wakes:
        return False
    if sleeps < wakes:
        return sleeps <= now < wakes
    return now >= sleeps or now < wakes


def _next_minute(now: datetime) -> datetime:
    """The first whole minute at least a minute away.

    The frame has to see a new schedule time before that minute passes
    (verified 2026-12-24 with about a minute of lead), so the edge is never
    closer than a minute.
    """
    candidate = now.replace(second=0, microsecond=0) + timedelta(minutes=1)
    if (candidate - now).total_seconds() < 60:
        candidate += timedelta(minutes=1)
    return candidate


def frame_zone(attrs: dict) -> ZoneInfo | None:
    """The frame's own time zone, if it reports one we can load."""
    try:
        return ZoneInfo(str(attrs.get("timezone") or ""))
    except (ZoneInfoNotFoundError, ValueError):
        return None


def frame_now(attrs: dict) -> datetime:
    """Now on the frame's clock; Home Assistant's if the frame doesn't say.

    The frame runs its sleep schedule in its own time zone and reads the
    times we write as local to it, so every window and edge here is computed
    on that clock.
    """
    zone = frame_zone(attrs)
    return dt_util.now(zone) if zone is not None else dt_util.now()


def screen_asleep(attrs: dict, now: time) -> bool | None:
    """Whether a Calendar frame's screen is off right now.

    Its schedule and the clock answer that; the ``currently_sleeping`` flag
    does not (it stays false through a schedule sleep and only moves when the
    app's Buddy-only sleep actions are posted — #85).
    """
    sleeps, wakes = _parse_hhmm(attrs.get("sleeps_at")), _parse_hhmm(attrs.get("wakes_at"))
    if sleeps is None or wakes is None:
        return None
    if attrs.get("sleep_mode_on") is False:
        return False
    return _in_window(now, sleeps, wakes)


def _next_occurrence(now: datetime, at: time) -> datetime:
    today = now.replace(hour=at.hour, minute=at.minute, second=0, microsecond=0)
    return today if today > now else today + timedelta(days=1)


class SkylightSleepingSwitch(SkylightDeviceEntity, SwitchEntity):
    """Sleep the screen now, or wake it.

    On a Calendar frame the app's ``start_sleep`` / ``end_sleep`` actions only
    set a server-side flag — the screen never changes, in or out of the
    schedule window (#85). What the frame does act on is its sleep schedule at
    its edges: the screen sleeps when the bedtime minute passes and wakes when
    the wake-time minute passes, and restoring a time changes nothing. So here
    the switch rides the schedule: turning on moves the bedtime to the next
    minute (after remembering the real schedule in the entry, so a restart
    can't leave it moved), turning off moves the wake time to the next minute
    and then puts the schedule back. The state is the schedule and the clock,
    never the flag. Other frame roles keep the app's actions.

    Distinct from the ``sleep_mode_on`` switch, which arms the schedule.
    """

    _attr_name = "Sleeping"
    # Not mdi:sleep: that is the Sleep mode (schedule) switch's icon, and the
    # two sit next to each other on the device page.
    _attr_icon = "mdi:power-sleep"

    def __init__(self, coordinator, api, frame_id, frame_name, entry=None) -> None:
        super().__init__(coordinator, api, frame_id, frame_name, "currently_sleeping")
        self._entry = entry
        self._unsub: dict[str, Callable[[], None]] = {}
        self._retry_delay = self._RETRY_FIRST

    @property
    def _uses_schedule(self) -> bool:
        # The role is a device attribute on the wire; the data key is a fallback.
        role = self._attrs().get("role") or (self.coordinator.data or {}).get("role")
        return self._entry is not None and role == "calendar"

    def _attrs(self) -> dict:
        return (self.coordinator.data or {}).get("attributes") or {}

    def _now(self) -> datetime:
        return frame_now(self._attrs())

    def _device_times(self) -> tuple[time | None, time | None]:
        attrs = self._attrs()
        return _parse_hhmm(attrs.get("sleeps_at")), _parse_hhmm(attrs.get("wakes_at"))

    @property
    def is_on(self) -> bool | None:
        if not self._uses_schedule:
            raw = self._raw_value
            return None if raw is None else bool(raw)
        attrs = self._attrs()
        asleep = screen_asleep(attrs, frame_now(attrs).time())
        if asleep is None:
            return None
        if asleep:
            return True
        # A sleep that is about to happen counts as on from the moment it was
        # asked for; `pending` says when the frame will act.
        record = self._record()
        edge = self._pending_edge(record)
        return bool(record is not None and record.get("phase") == "sleeping" and edge is not None)

    @property
    def extra_state_attributes(self) -> dict:
        if not self._uses_schedule:
            return {}
        edge = self._pending_edge(self._record())
        return {"pending": edge.isoformat()} if edge is not None else {}

    def _pending_edge(self, record: dict | None) -> datetime | None:
        """The edge a transition is still waiting on, if any."""
        if record is None:
            return None
        edge = datetime.fromisoformat(record["edge"])
        return edge if self._now() < edge + self._EDGE_MARGIN else None

    async def async_turn_on(self, **kwargs: Any) -> None:
        if self._uses_schedule:
            await self._async_sleep_now()
        else:
            await self._async_set_sleeping(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        if self._uses_schedule:
            await self._async_wake_now()
        else:
            await self._async_set_sleeping(False)

    # ── the schedule path (Calendar frames) ─────────────────────────────────
    #
    # The record (entry.options[SLEEP_NOW_RECORD]) while an override is in motion:
    #   sleeps_at   the bedtime that was moved aside (always present)
    #   wakes_at    the wake time that was moved aside (once turning off moved it)
    #   phase       "sleeping" (bedtime moved) or "waking" (wake time moved)
    #   edge        the ISO minute being waited on (the bedtime edge or the wake edge)
    #   sleep_edge  the ISO minute the bedtime was moved to
    # It is written before the frame is touched and cleared only once the
    # schedule is back, so a restart anywhere in between ends restored.
    #
    # One pending timer per role ("edge" = the next schedule edge or retry,
    # "wake" = the natural wake that ends an override); they are cancelled with
    # the entity, so a reload never leaves a stale entity's timers behind.

    # The frame has to see the wake minute before the schedule goes back.
    _EDGE_MARGIN = timedelta(seconds=30)
    # ...and it has to see a new time this far ahead of its minute.
    _LEAD = timedelta(seconds=60)
    _RETRY_FIRST = timedelta(seconds=60)
    _RETRY_MAX = timedelta(minutes=30)

    def _record(self) -> dict | None:
        """The override record, or None if there is none or it isn't one we wrote.

        A record we can't read (an older or hand-edited shape) is treated as no
        record: the schedule on the frame is what it is, and nothing is restored.
        """
        record = (getattr(self._entry, "options", None) or {}).get(SLEEP_NOW_RECORD)
        if not isinstance(record, dict):
            return None
        try:
            datetime.fromisoformat(record["edge"])
            datetime.fromisoformat(record["sleep_edge"])
            return {**record, "sleeps_at": str(record["sleeps_at"]), "phase": str(record["phase"])}
        except (KeyError, TypeError, ValueError):
            return None

    @staticmethod
    def _minute(value: str) -> time:
        """The minute an ISO edge falls on — the grid the frame's times live on."""
        return datetime.fromisoformat(value).replace(second=0, microsecond=0).time()

    def _store_record(self, record: dict | None) -> None:
        options = dict(self._entry.options)
        if record is None:
            options.pop(SLEEP_NOW_RECORD, None)
        else:
            options[SLEEP_NOW_RECORD] = record
        self.hass.config_entries.async_update_entry(self._entry, options=options)

    async def _async_patch_schedule(self, attributes: dict) -> None:
        data = self.coordinator.data or {}
        device_id = data.get("device_id") or self.coordinator.device_id
        if not device_id:
            raise HomeAssistantError(
                "Skylight device_id not yet available — the first coordinator "
                "refresh hasn't completed"
            )
        try:
            await self._api.patch_device(self._frame_id, device_id, attributes)
        except (SkylightAPIError, SkylightAuthError) as err:
            raise_write_error(
                err,
                auth_action="changing the sleep schedule",
                api_message=f"Skylight rejected the sleep schedule change: {err}",
            )
        # Show the new schedule at once; the poll confirms it later.
        self._attrs().update(attributes)
        await self.coordinator.async_request_refresh()

    def _later(self, at: datetime, action) -> Callable[[], None]:
        """Schedule ``action`` shortly after ``at``; returns what cancels it.

        A plain callable handed to the schedulers runs in the executor, where
        writing entity state is refused — so it is marked as a callback, and
        an awaitable action becomes a task. Waits over an hour are tracked by
        wall clock so a DST change doesn't move them.
        """
        delay = max(0.0, (at - dt_util.now()).total_seconds()) + 5

        @callback
        def _fire(_now):
            result = action()
            if asyncio.iscoroutine(result):
                self.hass.async_create_task(result)

        if delay > 3600:
            return async_track_point_in_time(
                self.hass, _fire, dt_util.as_local(at + timedelta(seconds=5))
            )
        return async_call_later(self.hass, delay, _fire)

    def _arm(self, role: str, at: datetime) -> None:
        """Keep exactly one pending timer for ``role``; a fired one drops out of the table."""
        old = self._unsub.pop(role, None)
        if old is not None:
            old()

        def _run():
            self._unsub.pop(role, None)
            return self._async_recover_guarded()

        self._unsub[role] = self._later(at, _run)

    def _disarm(self, role: str) -> None:
        old = self._unsub.pop(role, None)
        if old is not None:
            old()

    def _cancel_timers(self) -> None:
        for unsub in self._unsub.values():
            unsub()
        self._unsub.clear()

    def _write_state_at(self, at: datetime) -> None:
        """Write the state at an edge; the recovery re-arms the next edge."""
        self._arm("edge", at)

    def _warn_and_retry(self, what: str, err: Exception) -> None:
        _LOGGER.warning(
            "Skylight %s: could not finish the sleep schedule %s yet, retrying in %d s: %s",
            self._frame_name,
            what,
            int(self._retry_delay.total_seconds()),
            err,
        )
        self._arm("edge", self._now() + self._retry_delay)
        self._retry_delay = min(self._retry_delay * 2, self._RETRY_MAX)

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if not self._uses_schedule:
            return
        self.async_on_remove(self._cancel_timers)
        try:
            await self._async_recover()
        except HomeAssistantError as err:
            # A failed setup-time restore must not take the entity down; the
            # record makes retrying safe.
            self._warn_and_retry("recovery", err)

    async def _async_recover_guarded(self) -> None:
        """The timer entry point: recover, and retry later if Skylight refuses."""
        try:
            await self._async_recover()
            self._retry_delay = self._RETRY_FIRST
        except HomeAssistantError as err:
            self._warn_and_retry("restore", err)

    async def _async_recover(self) -> None:
        """Keep the switch true to the clock and the schedule whole.

        Runs at setup, at every schedule edge (then re-arms the next one), and
        once an override's edge has passed.
        """
        record = self._record()
        now = self._now()
        sleeps, wakes = self._device_times()
        if record is None:
            if sleeps is None or wakes is None:
                return
            await self._async_write_and_refresh()
            self._arm("edge", min(_next_occurrence(now, sleeps), _next_occurrence(now, wakes)))
            return
        edge = datetime.fromisoformat(record["edge"])
        if record.get("phase") == "waking":
            if now >= edge + self._EDGE_MARGIN:
                await self._async_restore(record)
            else:
                self.async_write_ha_state()
                self._arm("edge", edge + self._EDGE_MARGIN)
            return
        if now < edge:
            # A restart right after turning on: the bedtime edge is still ahead.
            self.async_write_ha_state()
            self._arm("edge", edge)
            if wakes is not None:
                self._arm("wake", _next_occurrence(now, wakes))
            return
        # Past the bedtime edge: asleep on the override until the natural wake.
        await self._async_write_and_refresh()
        if wakes is None:
            self._arm("wake", now + timedelta(seconds=60))  # the wake time isn't known right now; look again
            return
        if _in_window(now.time(), sleeps, wakes):
            self._arm("wake", _next_occurrence(now, wakes))
            return
        await self._async_restore(record)  # it woke by schedule: bedtime back

    async def _async_write_and_refresh(self) -> None:
        self.async_write_ha_state()
        await self.coordinator.async_request_refresh()

    async def _async_sleep_now(self) -> None:
        attrs = self._attrs()
        if attrs.get("sleep_mode_on") is False:
            raise HomeAssistantError(
                "Sleep mode is off on this frame, so its schedule never sleeps "
                "the screen; turn on the Sleep mode switch first."
            )
        now = self._now()
        sleeps, wakes = self._device_times()
        if sleeps is None or wakes is None:
            raise HomeAssistantError(
                "The frame's sleep schedule isn't known yet — the first refresh "
                "hasn't completed."
            )
        record = self._record()
        if record is not None:
            if record.get("phase") == "waking":
                edge = datetime.fromisoformat(record["edge"])
                if now < edge and now + self._LEAD <= edge:
                    # The wake hasn't happened and the frame can still be told
                    # in time: cancel it and keep the override.
                    await self._async_patch_schedule({"wakes_at": record["wakes_at"]})
                    record = {**record, "phase": "sleeping", "edge": record["sleep_edge"]}
                    self._store_record(record)
                    self.async_write_ha_state()
                    self._disarm("edge")  # the restore that was waiting for the wake edge is moot
                    self._arm("wake", _next_occurrence(now, self._device_times()[1]))
                    return
                await self._async_restore(record)  # it is waking (or too close to cancel): start over
                record = None
                sleeps, wakes = self._device_times()
            else:
                landed = _parse_hhmm(attrs.get("sleeps_at")) == datetime.fromisoformat(
                    record["sleep_edge"]
                ).time()
                if landed:
                    if _in_window(now.time(), sleeps, wakes):
                        self.async_write_ha_state()  # already asleep on it
                        return
                    if now < datetime.fromisoformat(record["sleep_edge"]) + self._EDGE_MARGIN:
                        self.async_write_ha_state()  # the bedtime edge is still ahead: nothing to do
                        return
                    await self._async_restore(record)  # stale: it woke by schedule
                    record = None
                    sleeps, wakes = self._device_times()
                # else the bedtime PATCH never landed: move it again below
        if record is None and _in_window(now.time(), sleeps, wakes):
            self.async_write_ha_state()  # already asleep on its own schedule
            return
        edge = _next_minute(now)
        record = {
            "sleeps_at": (record or {}).get("sleeps_at") or f"{sleeps:%H:%M}",
            "phase": "sleeping",
            "edge": edge.isoformat(),
            "sleep_edge": edge.isoformat(),
        }
        self._store_record(record)
        await self._async_patch_schedule({"sleeps_at": edge.strftime("%H:%M")})
        self._arm("edge", edge)  # the bedtime edge; its callback arms the natural wake
        self.async_write_ha_state()

    async def _async_wake_now(self) -> None:
        now = self._now()
        record = self._record()
        sleeps, wakes = self._device_times()
        asleep = (
            sleeps is not None
            and wakes is not None
            and self._attrs().get("sleep_mode_on") is not False
            and _in_window(now.time(), sleeps, wakes)
        )
        if record is None:
            if asleep:
                raise HomeAssistantError(
                    f"The frame is asleep on its own schedule until {wakes:%H:%M}; "
                    "Sleeping can't wake it before that — change Wakes at instead."
                )
            self.async_write_ha_state()
            return
        if not asleep:
            await self._async_restore(record)  # it woke by schedule (or sleep mode went off)
            return
        if (
            record.get("phase") == "waking"
            and now < datetime.fromisoformat(record["edge"])
            and _parse_hhmm(self._attrs().get("wakes_at")) == self._minute(record["edge"])
        ):
            self.async_write_ha_state()  # already waking: the frame holds the wake edge
            return
        edge = _next_minute(now)
        record = {**record, "wakes_at": f"{wakes:%H:%M}", "phase": "waking", "edge": edge.isoformat()}
        self._store_record(record)
        await self._async_patch_schedule({"wakes_at": edge.strftime("%H:%M")})
        # The schedule goes back once the frame has seen the wake minute.
        self._arm("edge", edge + self._EDGE_MARGIN)
        self.async_write_ha_state()

    async def _async_restore(self, record: dict) -> None:
        """Put back only what the override moved and the user hasn't changed since."""
        attrs = self._attrs()
        patch: dict[str, str] = {}
        if _parse_hhmm(attrs.get("sleeps_at")) == self._minute(record["sleep_edge"]):
            patch["sleeps_at"] = record["sleeps_at"]
        if (
            record.get("phase") == "waking"
            and record.get("wakes_at")
            and _parse_hhmm(attrs.get("wakes_at")) == self._minute(record["edge"])
        ):
            patch["wakes_at"] = record["wakes_at"]
        if patch:
            await self._async_patch_schedule(patch)
        self._store_record(None)
        self._disarm("wake")  # the override is over; the next boundary is the edge timer's
        await self._async_write_and_refresh()
        now = self._now()
        sleeps, wakes = self._device_times()
        if sleeps is not None and wakes is not None:
            self._arm("edge", min(_next_occurrence(now, sleeps), _next_occurrence(now, wakes)))

    async def _async_set_sleeping(self, sleeping: bool) -> None:
        action = "start_sleep" if sleeping else "end_sleep"
        data = self.coordinator.data or {}
        device_id = data.get("device_id") or self.coordinator.device_id
        if not device_id:
            raise HomeAssistantError(
                "Skylight device_id not yet available — the first coordinator "
                "refresh hasn't completed"
            )
        try:
            await self._api.set_device_sleeping(self._frame_id, device_id, sleeping)
        except (SkylightAPIError, SkylightAuthError) as err:
            raise_write_error(
                err,
                auth_action="sleeping the frame" if sleeping else "waking the frame",
                api_message=f"Skylight rejected {action}: {err}",
            )
        await self.coordinator.async_request_refresh()


class SkylightBuddySwitch(SkylightBuddyEntity, SwitchEntity):
    """Buddy night light."""

    _attr_name = "Night light"
    _attr_icon = "mdi:weather-night"

    @property
    def is_on(self) -> bool | None:
        raw = self._raw_value
        return None if raw is None else bool(raw)

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._async_patch(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._async_patch(False)


class SkylightAlarmSwitch(SkylightBuddySwitch):
    """Enable/disable one Buddy alarm."""

    _attr_icon = "mdi:alarm"

    def __init__(self, coordinator, frame_id, device_id, alarm_id) -> None:
        super().__init__(coordinator, frame_id, device_id, "enabled", alarm_id)

    @property
    def name(self) -> str:
        return f"{self._alarm_label} alarm"

    @property
    def extra_state_attributes(self) -> dict:
        src = self._source or {}
        return {k: src.get(k) for k in ("time", "rrule", "fires_on", "sound",
                                        "volume", "snoozable")}
