"""Binary sensor platform: read-only frame state."""

from __future__ import annotations

import logging

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
    BinarySensorEntityDescription,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from .const import DOMAIN
from .coordinator import SkylightFrameCoordinator
from .entity import SkylightDeviceEntity
from .switch import screen_asleep

_LOGGER = logging.getLogger(__name__)


BINARY_SENSORS: tuple[BinarySensorEntityDescription, ...] = (
    BinarySensorEntityDescription(
        key="currently_sleeping",
        name="Screen asleep",
        icon="mdi:sleep",
    ),
    BinarySensorEntityDescription(
        key="activated",
        name="Activated",
        device_class=BinarySensorDeviceClass.CONNECTIVITY,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    data = hass.data[DOMAIN][entry.entry_id]
    async_add_entities(
        [
            SkylightCalendarPlusBinarySensor(
                data["frame_coordinator"], data["frame_id"], data["frame_name"]
            )
        ]
    )
    async_add_entities(
        SkylightDeviceBinarySensor(
            data["frame_coordinator"],
            data["api"],
            data["frame_id"],
            data["frame_name"],
            description,
        )
        for description in BINARY_SENSORS
    )


class SkylightCalendarPlusBinarySensor(
    CoordinatorEntity[SkylightFrameCoordinator], BinarySensorEntity
):
    """Whether the frame has Skylight Calendar Plus, as the frame payload reports it.

    Observed, not controllable: a diagnostic binary sensor (docs/design.md,
    rung 1). Skylight gates star removal on Plus; this entity lets an
    automation check before trying. Unknown until the first poll that could
    read it, and unknown (not off) when the frame is missing from the
    account's frames.
    """

    _attr_has_entity_name = True
    _attr_name = "Calendar Plus"
    _attr_icon = "mdi:star-cog"
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(
        self,
        coordinator: SkylightFrameCoordinator,
        frame_id: str,
        frame_name: str,
    ) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"skylight_{frame_id}_calendar_plus"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, frame_id)},
            name=frame_name,
            manufacturer="Skylight",
            model="Calendar Frame",
        )

    @property
    def is_on(self) -> bool | None:
        plus = (self.coordinator.data or {}).get("plus")
        return None if plus is None else bool(plus.get("active"))

    @property
    def extra_state_attributes(self) -> dict[str, object]:
        plus = (self.coordinator.data or {}).get("plus") or {}
        return {
            "trialing": plus.get("trialing"),
            "trial_expires_at": plus.get("trial_expires_at"),
            "trial_offers": plus.get("trial_offers") or [],
        }


class SkylightDeviceBinarySensor(SkylightDeviceEntity, BinarySensorEntity):
    """Device state the frame reports.

    ``currently_sleeping`` ("Screen asleep") is distinct from the
    ``sleep_mode_on`` switch: that switch is whether the schedule is armed,
    this is whether the screen is off right now. The ``SkylightSleepingSwitch``
    exposes the same state and can act on it, so per docs/design.md (principle
    1) "Screen asleep" is redundant: it stays only so existing automations keep
    working — deprecated, to be removed in a future major release.
    """

    def __init__(
        self, coordinator, api, frame_id, frame_name, description
    ) -> None:
        super().__init__(coordinator, api, frame_id, frame_name, description.key)
        self.entity_description = description

    @property
    def is_on(self) -> bool | None:
        data = self.coordinator.data or {}
        attrs = data.get("attributes") or {}
        if self._key == "currently_sleeping" and (attrs.get("role") or data.get("role")) == "calendar":
            # The flag is not the screen on a Calendar frame (#85); agree with
            # the Sleeping switch, which reads the schedule and the clock.
            return screen_asleep(attrs, dt_util.now().time())
        raw = self._raw_value
        return None if raw is None else bool(raw)
