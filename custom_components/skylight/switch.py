"""Switch platform: boolean Skylight device settings, and the sleeping switch.

Every switch here is state-first: ``is_on`` is a value the device reports, and
``turn_on`` / ``turn_off`` change it. The setting switches PATCH one attribute;
the sleeping switch posts the app's "Sleep now" / wake action instead.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from homeassistant.components.switch import SwitchEntity, SwitchEntityDescription
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .api import SkylightAPIError, SkylightAuthError
from .buddy import SkylightBuddyEntity, add_new_entities
from .const import DOMAIN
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
                data["frame_coordinator"], data["api"], data["frame_id"], data["frame_name"]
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


class SkylightSleepingSwitch(SkylightDeviceEntity, SwitchEntity):
    """Sleep the screen now, or wake it — the app's "Sleep now".

    Distinct from the ``sleep_mode_on`` switch, which arms the schedule. State
    is the device's ``currently_sleeping``; turning on posts ``start_sleep``
    and turning off ``end_sleep``, always explicitly — never inferred from the
    last polled state, which can lag a natural wake (the schedule, a tap on the
    frame) by up to one Frame-settings poll. The coordinator is refreshed
    after the write so the state converges sooner.
    """

    _attr_name = "Sleeping"
    # Not mdi:sleep: that is the Sleep mode (schedule) switch's icon, and the
    # two sit next to each other on the device page.
    _attr_icon = "mdi:power-sleep"

    def __init__(self, coordinator, api, frame_id, frame_name) -> None:
        super().__init__(coordinator, api, frame_id, frame_name, "currently_sleeping")

    @property
    def is_on(self) -> bool | None:
        raw = self._raw_value
        return None if raw is None else bool(raw)

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._async_set_sleeping(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._async_set_sleeping(False)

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
