"""Switch platform: boolean Skylight device settings, and the sleeping switch.

Every switch here is state-first: ``is_on`` is a value the device reports, and
``turn_on`` / ``turn_off`` change it. The setting switches PATCH one attribute;
the sleeping switch posts the app's "Sleep now" / wake action instead.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, time, timedelta

import logging
from dataclasses import dataclass
from typing import Any

from homeassistant.components.switch import SwitchEntity, SwitchEntityDescription
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_call_later
from homeassistant.util import dt as dt_util

from .api import SkylightAPIError, SkylightAuthError
from .buddy import SkylightBuddyEntity, add_new_entities
from .const import DOMAIN, SLEEP_NOW_RECORD
from .entity import SkylightDeviceEntity
from .errors import raise_write_error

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

    @property
    def _uses_schedule(self) -> bool:
        # The role is a device attribute on the wire; the data key is a fallback.
        role = self._attrs().get("role") or (self.coordinator.data or {}).get("role")
        return self._entry is not None and role == "calendar"

    def _attrs(self) -> dict:
        return (self.coordinator.data or {}).get("attributes") or {}

    def _device_times(self) -> tuple[time | None, time | None]:
        attrs = self._attrs()
        return _parse_hhmm(attrs.get("sleeps_at")), _parse_hhmm(attrs.get("wakes_at"))

    @property
    def is_on(self) -> bool | None:
        if not self._uses_schedule:
            raw = self._raw_value
            return None if raw is None else bool(raw)
        return screen_asleep(self._attrs(), dt_util.now().time())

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
    def _record(self) -> dict | None:
        record = (getattr(self._entry, "options", None) or {}).get(SLEEP_NOW_RECORD)
        return dict(record) if isinstance(record, dict) else None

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

    def _later(self, at: datetime, action) -> None:
        """Run ``action`` shortly after ``at`` on the event loop.

        A plain callable handed to ``async_call_later`` runs in the executor,
        where writing entity state is refused — so it is marked as a callback,
        and an awaitable action becomes a task.
        """
        delay = max(0.0, (at - dt_util.now()).total_seconds()) + 5

        @callback
        def _fire(_now):
            result = action()
            if asyncio.iscoroutine(result):
                self.hass.async_create_task(result)

        async_call_later(self.hass, delay, _fire)

    def _write_state_at(self, at: datetime) -> None:
        """Write the state at an edge, and refresh so the entities that read the same schedule agree."""
        self._later(at, self._async_edge_write)

    async def _async_edge_write(self) -> None:
        self.async_write_ha_state()
        await self.coordinator.async_request_refresh()

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if self._uses_schedule:
            await self._async_recover()

    async def _async_recover(self) -> None:
        """Put the schedule back after anything interrupted an override.

        Called when the entity is added (a restart may have caught the frame
        mid-override) and at the edges an override depends on.
        """
        record = self._record()
        now = dt_util.now()
        if record is None:
            sleeps, wakes = self._device_times()
            if sleeps is not None and wakes is not None:
                self._write_state_at(min(_next_occurrence(now, sleeps), _next_occurrence(now, wakes)))
            return
        edge = datetime.fromisoformat(record["edge"])
        if record.get("phase") == "waking":
            if now >= edge + timedelta(seconds=15):
                await self._async_restore(record)
            else:
                self._later(edge + timedelta(seconds=15), self._async_recover)
            return
        sleeps, wakes = _parse_hhmm(record["sleeps_at"]), _parse_hhmm(record["wakes_at"])
        current_sleeps = _parse_hhmm(self._attrs().get("sleeps_at"))
        if current_sleeps is not None and _in_window(now.time(), current_sleeps, wakes):
            self._later(_next_occurrence(now, wakes), self._async_recover)
            return
        await self._async_restore(record)

    async def _async_sleep_now(self) -> None:
        attrs = self._attrs()
        if attrs.get("sleep_mode_on") is False:
            raise HomeAssistantError(
                "Sleep mode is off on this frame, so its schedule never sleeps "
                "the screen; turn on the Sleep mode switch first."
            )
        now = dt_util.now()
        sleeps, wakes = self._device_times()
        if sleeps is None or wakes is None:
            raise HomeAssistantError(
                "The frame's sleep schedule isn't known yet — the first refresh "
                "hasn't completed."
            )
        record = self._record()
        if record is None and _in_window(now.time(), sleeps, wakes):
            self.async_write_ha_state()  # already asleep on its own schedule
            return
        if record is not None and _parse_hhmm(self._attrs().get("sleeps_at")) == _parse_hhmm(
            record.get("edge", "")[11:16]
        ):
            self.async_write_ha_state()  # the override already landed; the edge will do the rest
            return
        edge = _next_minute(now)
        record = {
            "sleeps_at": (record or {}).get("sleeps_at") or f"{sleeps:%H:%M}",
            "wakes_at": (record or {}).get("wakes_at") or f"{wakes:%H:%M}",
            "phase": "sleeping",
            "edge": edge.isoformat(),
        }
        self._store_record(record)
        await self._async_patch_schedule({"sleeps_at": edge.strftime("%H:%M")})
        self._write_state_at(edge)
        self.async_write_ha_state()

    async def _async_wake_now(self) -> None:
        now = dt_util.now()
        record = self._record()
        sleeps, wakes = self._device_times()
        asleep = sleeps is not None and wakes is not None and _in_window(now.time(), sleeps, wakes)
        if record is None:
            if asleep and self._attrs().get("sleep_mode_on") is not False:
                raise HomeAssistantError(
                    f"The frame is asleep on its own schedule until {wakes:%H:%M}; "
                    "Sleeping can't wake it before that — change Wakes at instead."
                )
            self.async_write_ha_state()
            return
        if not asleep:
            await self._async_restore(record)  # it woke by schedule; put the schedule back
            return
        edge = _next_minute(now)
        record = {**record, "phase": "waking", "edge": edge.isoformat()}
        self._store_record(record)
        await self._async_patch_schedule({"wakes_at": edge.strftime("%H:%M")})
        # The frame needs to see the wake time before that minute passes, so
        # the schedule is put back shortly after the edge rather than now.
        # The call returns at once; the record carries the rest, so a restart
        # in between still ends with the schedule restored.
        self._later(edge + timedelta(seconds=15), self._async_recover)
        self.async_write_ha_state()

    async def _async_restore(self, record: dict) -> None:
        await self._async_patch_schedule(
            {"sleeps_at": record["sleeps_at"], "wakes_at": record["wakes_at"]}
        )
        self._store_record(None)
        self.async_write_ha_state()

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
