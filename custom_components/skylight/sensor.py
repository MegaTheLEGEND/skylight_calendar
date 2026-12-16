"""Sensor entities: chores/meals + per-member breakdowns, per-slot meals, star totals."""

from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any

from homeassistant.components.sensor import SensorEntity, SensorEntityDescription
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from .const import DOMAIN
from .coordinator import SkylightSensorCoordinator
from .entity import SkylightDeviceEntity

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    data = hass.data[DOMAIN][entry.entry_id]
    coord: SkylightSensorCoordinator = data["sensor_coordinator"]
    frame_id: str = data["frame_id"]
    frame_name: str = data["frame_name"]

    entities: list[SensorEntity] = [
        SkylightChoresTodaySensor(coord, frame_id, frame_name),
        SkylightAllChoresSensor(coord, frame_id, frame_name),
        SkylightAllMealsSensor(coord, frame_id, frame_name),
        SkylightMealsTodaySensor(coord, frame_id, frame_name),
    ]

    # Per-member profile categories → chores + rewards sensors.
    for cat_id, label in _profile_categories(coord.data or {}):
        entities.append(
            SkylightRewardPointsSensor(coord, frame_id, frame_name, cat_id, label)
        )
        entities.append(
            SkylightMemberChoresSensor(coord, frame_id, frame_name, cat_id, label)
        )

    # Per-slot meal sensors (Breakfast/Lunch/Dinner/Snack) — always present so cards work
    # even when no meal is planned for a slot. The IDs are the frame's own; if the
    # frame's categories could not be fetched before setup there is nothing to create
    # yet, and a reload once Skylight answers adds them.
    for cat_id, label in _meal_slots(coord.data or {}):
        entities.append(
            SkylightMealSlotSensor(coord, frame_id, frame_name, cat_id, label)
        )

    # Task Box — reusable chore-template pool
    entities.append(SkylightTaskBoxSensor(coord, frame_id, frame_name))

    # Device settings we can read but not safely write (see DEVICE_DIAGNOSTICS).
    entities.extend(
        SkylightDeviceDiagnostic(
            data["frame_coordinator"],
            data["api"],
            frame_id,
            frame_name,
            description,
        )
        for description in DEVICE_DIAGNOSTICS
    )

    async_add_entities(entities)


# Read-only on purpose. These are all writable on the device, but each is an
# enum whose full option set we've only ever seen one value of ("screen_off",
# "off", 0, null). Publishing a select built from a guessed option list would
# hand users controls that 4xx; surfacing the current value costs nothing and is
# honest. Promote any of these to a select once a capture shows the real options.
DEVICE_DIAGNOSTICS: tuple[SensorEntityDescription, ...] = (
    SensorEntityDescription(
        key="sleep_mode",
        name="Sleep mode behaviour",
        icon="mdi:power-sleep",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SensorEntityDescription(
        key="nightlight_color",
        name="Night light colour",
        icon="mdi:palette",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SensorEntityDescription(
        key="sleep_sound",
        name="Sleep sound",
        icon="mdi:music-note",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SensorEntityDescription(
        key="slideshow_style",
        name="Slideshow style",
        icon="mdi:image-multiple",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SensorEntityDescription(
        key="timezone",
        name="Frame timezone",
        icon="mdi:earth",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
)


# Settings whose ``null`` means "none selected", not "unknown": the frame
# reports no sleep sound as null, and HA's "unknown" reads like a failure
# where the Skylight app shows "Off". Only keys listed here map that way.
_NULL_MEANS_OFF: frozenset[str] = frozenset({"sleep_sound"})


class SkylightDeviceDiagnostic(SkylightDeviceEntity, SensorEntity):
    """A device setting surfaced read-only."""

    def __init__(
        self, coordinator, api, frame_id, frame_name, description
    ) -> None:
        super().__init__(
            coordinator,
            api,
            frame_id,
            frame_name,
            description.key,
            # Namespaced: "sleep_mode" as a device key would otherwise collide
            # with the sleep_mode_on switch's unique_id. HA scopes uniqueness by
            # domain so it would work, but two entities sharing an id string is
            # a trap for anyone reading the registry later.
            unique_suffix=f"setting_{description.key}",
        )
        self.entity_description = description

    @property
    def native_value(self) -> str | None:
        raw = self._raw_value
        if raw is None:
            return "off" if self.entity_description.key in _NULL_MEANS_OFF else None
        return str(raw)


def _category_label_map(data: dict) -> dict[str, str]:
    """category_id -> label lookup covering all categories (profiles + calendar buckets)."""
    cats = (data.get("categories") or {}).get("data", [])
    return {
        str(c.get("id")): c.get("attributes", {}).get("label", "")
        for c in cats
    }


def _enrich_chore(c: dict, cat_map: dict[str, str]) -> dict[str, Any]:
    """Full detail record for a chore — for Lovelace/automation templates."""
    attrs = c.get("attributes", {}) if isinstance(c, dict) else {}
    rrules = attrs.get("recurrence_set") or []
    rrule = rrules[0] if rrules else None
    cat_id = _chore_assignee_id(c)
    return {
        "id": c.get("id"),
        "summary": attrs.get("summary") or attrs.get("name"),
        "description": attrs.get("description"),
        "emoji": attrs.get("emoji_icon"),
        "status": attrs.get("status"),
        "reward_points": attrs.get("reward_points"),
        "start_date": _chore_when(attrs),
        "start_time": attrs.get("start_time"),
        "completed_on": attrs.get("completed_on"),
        "completed_at": attrs.get("completed_at"),
        "recurring": attrs.get("recurring"),
        "recurrence_rrule": rrule,
        "routine": attrs.get("routine"),
        "up_for_grabs": attrs.get("up_for_grabs"),
        "timer_seconds": attrs.get("timer_seconds"),
        "assignee_id": cat_id,
        "assignee": cat_map.get(str(cat_id)) if cat_id else None,
    }


def _meal_included_maps(data: dict) -> tuple[dict[str, dict], dict[str, dict]]:
    """Return (meal_category_by_id, meal_recipe_by_id) from included payload.

    Entries that are not objects or carry no id are skipped: an odd member
    must not take the whole collection down.
    """
    inc = (data or {}).get("meals_included")
    inc = [i for i in inc if isinstance(i, dict) and i.get("id") is not None] if isinstance(inc, list) else []
    cats = {str(i["id"]): i for i in inc if i.get("type") == "meal_category"}
    recipes = {str(i["id"]): i for i in inc if i.get("type") == "meal_recipe"}
    return cats, recipes


def _rel_id(rels: object, name: str) -> object:
    """The id a JSON:API relationship points at, or None for any odd shape."""
    if not isinstance(rels, dict):
        return None
    rel = rels.get(name)
    if not isinstance(rel, dict):
        return None
    data = rel.get("data")
    if not isinstance(data, dict):
        return None
    return data.get("id")


def _attrs_of(obj: object) -> dict:
    """``obj['attributes']`` when that is an object, else an empty dict."""
    if not isinstance(obj, dict):
        return {}
    attrs = obj.get("attributes")
    return attrs if isinstance(attrs, dict) else {}


def _enrich_meal(
    m: dict,
    cats: dict[str, dict],
    recipes: dict[str, dict],
    slot_names: dict[str, str] | None = None,
) -> dict[str, Any]:
    attrs = _attrs_of(m)
    rels = m.get("relationships") if isinstance(m, dict) else None
    cat_id = _rel_id(rels, "meal_category")
    recipe_id = _rel_id(rels, "meal_recipe")
    cat_label = None
    recipe_title = None
    recipe_desc = None
    if cat_id and str(cat_id) in cats:
        cat_label = _attrs_of(cats[str(cat_id)]).get("label")
    if recipe_id and str(recipe_id) in recipes:
        r_attrs = _attrs_of(recipes[str(recipe_id)])
        recipe_title = r_attrs.get("summary")
        recipe_desc = r_attrs.get("description")
    return {
        "id": m.get("id"),
        "summary": attrs.get("summary"),
        "description": attrs.get("description"),
        "note": attrs.get("note"),
        "date": _meal_when(attrs),
        "category_id": cat_id,
        "category": cat_label
        or (slot_names or {}).get(str(cat_id or ""), "Other"),
        "recipe_id": recipe_id,
        "recipe_title": recipe_title,
        "recipe_description": recipe_desc,
        "recurring": attrs.get("recurring"),
        "recurrence_rrule": attrs.get("rrule"),
        "instances": attrs.get("instances"),
    }


def _profile_categories(data: dict) -> list[tuple[str, str]]:
    """Extract (category_id, label) for family-member profiles only."""
    cats = (data.get("categories") or {}).get("data", [])
    out: list[tuple[str, str]] = []
    for c in cats:
        attrs = c.get("attributes", {})
        if not attrs.get("linked_to_profile"):
            continue
        label = attrs.get("label", "")
        if "@" in label:  # skip Google-calendar sub-category entries
            continue
        out.append((str(c.get("id")), label))
    return out


def _chore_entries(data: dict) -> list[dict]:
    raw = (data or {}).get("chores")
    if raw is None:
        return []
    return raw if isinstance(raw, list) else raw.get("data", []) or []


def _meal_entries(data: dict) -> list[dict]:
    raw = (data or {}).get("meals") if isinstance(data, dict) else None
    if raw is None:
        return []
    if isinstance(raw, list):
        return raw
    if not isinstance(raw, dict):
        return []
    rows = raw.get("data")
    return rows if isinstance(rows, list) else []


def _meal_slots(data: dict) -> list[tuple[str, str]]:
    """The frame's meal slots as ``(category_id, label)``, in the frame's order.

    Skylight assigns different category IDs per account, so the slots come from
    the frame itself (``get_meal_categories``, cached by the coordinator).
    There is deliberately no fallback: hard-coded IDs would be one household's,
    dead sensors in every other home. When the list can't be fetched the
    result is empty — no slot sensors at setup (reload the integration once
    Skylight answers), and meal rows fall back to the label ``Other``.

    A slot the household switched off in the Skylight app (``enabled: false``
    on its category) gets no sensor either; only an explicit ``False``
    disables, a missing flag counts as enabled.
    """
    raw = (data or {}).get("meal_categories")
    rows: list[tuple[int, str, str]] = []
    if isinstance(raw, dict):
        for cat in raw.get("data", []) or []:
            if not isinstance(cat, dict):
                continue
            cid = str(cat.get("id") or "")
            attrs = _attrs_of(cat)
            label = str(attrs.get("label") or "").strip()
            if cid and label and attrs.get("enabled") is not False:
                position = attrs.get("position")
                rows.append((position if isinstance(position, int) else 99, cid, label))
    if not rows:
        return []
    rows.sort()
    return [(cid, label) for _, cid, label in rows]


def _meal_slot_names(data: dict) -> dict[str, str]:
    """``{category_id: label}`` for the frame's meal slots."""
    return dict(_meal_slots(data))


def _chore_assignee_id(c: dict) -> str | None:
    attrs = c.get("attributes", {}) if isinstance(c, dict) else {}
    rel = (c.get("relationships", {}) or {}).get("category", {}) or {}
    data = rel.get("data") or {}
    return str(data.get("id") or attrs.get("category_id") or "") or None


def _chore_when(attrs: dict) -> str:
    return (
        attrs.get("start")
        or attrs.get("date")
        or attrs.get("due_date")
        or ""
    )


def _meal_when(attrs: dict) -> str:
    """Legacy single-date field. Prefer `_meal_scheduled_for_today` for filtering."""
    if not isinstance(attrs, dict):
        return ""
    return attrs.get("date") or attrs.get("starts_at") or ""


def _meal_scheduled_for_today(attrs: dict, today: str) -> bool:
    """Skylight schedules recurring meals via `instances: [ISO-date, ...]`.

    Falls back to the legacy `date`/`starts_at` field for non-recurring meals.
    """
    instances = attrs.get("instances") or []
    if today in instances:
        return True
    when = _meal_when(attrs)
    return isinstance(when, str) and when.startswith(today)


def _meal_dates(attrs: dict) -> list[str]:
    """Every date a meal occurs on, ISO ``YYYY-MM-DD``, deduped and sorted.

    Skylight schedules meals via ``instances: [ISO-date, ...]`` — one-off
    planned meals get a single-element list. Fall back to the legacy
    ``date``/``starts_at`` field for payloads without instances.
    """
    raw = attrs.get("instances") if isinstance(attrs, dict) else None
    # Only string entries count: a number or an object in the list is not a date.
    instances = [i[:10] for i in raw if isinstance(i, str)] if isinstance(raw, list) else []
    if instances:
        return sorted(set(instances))
    when = _meal_when(attrs)
    return [when[:10]] if when else []


def _all_meal_rows(
    data: dict, start: str, end: str
) -> list[tuple[dict, list[str]]]:
    """``(meal, in-window dates)`` for every meal occurring on at least one
    day between ``start`` and ``end`` (inclusive). Meals without any
    occurrence date are skipped, consistent with the today sensors.
    """
    rows: list[tuple[dict, list[str]]] = []
    for m in _meal_entries(data or {}):
        attrs = _attrs_of(m)
        dates = [d for d in _meal_dates(attrs) if start <= d <= end]
        if dates:
            rows.append((m, dates))
    return rows


def _meal_category_id(m: dict) -> str | None:
    cid = _rel_id(m.get("relationships") if isinstance(m, dict) else None, "meal_category")
    return str(cid) if cid is not None and str(cid) else None


def _status_breakdown(items: list[dict]) -> dict[str, int]:
    """Aggregate {status: count} across a chore/list."""
    out: dict[str, int] = {}
    for it in items:
        attrs = it.get("attributes", {}) if isinstance(it, dict) else {}
        s = attrs.get("status") or "unknown"
        out[s] = out.get(s, 0) + 1
    return out


def _pick(*values):
    """First non-None value. A legitimate 0 (e.g. a zero star balance) must
    not fall through an ``or`` chain to the next fallback."""
    for value in values:
        if value is not None:
            return value
    return None


class _SkylightBaseSensor(CoordinatorEntity[SkylightSensorCoordinator], SensorEntity):
    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: SkylightSensorCoordinator,
        frame_id: str,
        frame_name: str,
    ) -> None:
        super().__init__(coordinator)
        self._frame_id = frame_id
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, frame_id)},
            name=frame_name,
            manufacturer="Skylight",
            model="Calendar Frame",
        )


class SkylightChoresTodaySensor(_SkylightBaseSensor):
    _attr_name = "Chores today"
    _attr_icon = "mdi:broom"

    def __init__(self, coordinator, frame_id, frame_name):
        super().__init__(coordinator, frame_id, frame_name)
        self._attr_unique_id = f"skylight_{frame_id}_chores_today"

    def _today_chores(self) -> list[dict]:
        today = dt_util.now().date().isoformat()
        out = []
        for c in _chore_entries(self.coordinator.data or {}):
            attrs = c.get("attributes", {}) if isinstance(c, dict) else {}
            due = _chore_when(attrs)
            if isinstance(due, str) and due.startswith(today):
                out.append(c)
        return out

    @property
    def native_value(self) -> int:
        return len(self._today_chores())

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        chores = self._today_chores()
        cat_map = _category_label_map(self.coordinator.data or {})
        return {
            "chores": [_enrich_chore(c, cat_map) for c in chores],
            "by_status": _status_breakdown(chores),
        }


class SkylightAllChoresSensor(_SkylightBaseSensor):
    """Every chore in the coordinator's cached window (today through +7 days),
    unfiltered by date.

    Unlike ``Chores today``, this also surfaces chores whose ``start`` date has
    already passed — the underlying ``get_chores`` call always asks Skylight
    for ``include_late=true``, so overdue-but-incomplete chores are already in
    ``coordinator.data``, just filtered out by the "today" sensors' own
    date check. That matters most for up-for-grabs chores: they carry no
    single assignee, so there is no per-member sensor or todo entity that
    would otherwise surface them once their date is in the past.
    """

    _attr_name = "All chores"
    _attr_icon = "mdi:clipboard-list"

    def __init__(self, coordinator, frame_id, frame_name):
        super().__init__(coordinator, frame_id, frame_name)
        self._attr_unique_id = f"skylight_{frame_id}_all_chores"

    @property
    def native_value(self) -> int:
        return len(_chore_entries(self.coordinator.data or {}))

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        chores = _chore_entries(self.coordinator.data or {})
        cat_map = _category_label_map(self.coordinator.data or {})
        return {
            "chores": [_enrich_chore(c, cat_map) for c in chores],
            "by_status": _status_breakdown(chores),
        }


class SkylightMemberChoresSensor(_SkylightBaseSensor):
    """Chores today for a single family member."""

    _attr_icon = "mdi:broom"

    def __init__(self, coordinator, frame_id, frame_name, category_id: str, label: str):
        super().__init__(coordinator, frame_id, frame_name)
        self._category_id = str(category_id)
        self._attr_name = f"{label} chores today"
        self._attr_unique_id = f"skylight_{frame_id}_chores_today_{category_id}"

    def _member_chores(self) -> list[dict]:
        today = dt_util.now().date().isoformat()
        out = []
        for c in _chore_entries(self.coordinator.data or {}):
            attrs = c.get("attributes", {}) if isinstance(c, dict) else {}
            if not _chore_when(attrs).startswith(today):
                continue
            if _chore_assignee_id(c) != self._category_id:
                continue
            out.append(c)
        return out

    @property
    def native_value(self) -> int:
        return len(self._member_chores())

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        chores = self._member_chores()
        cat_map = _category_label_map(self.coordinator.data or {})
        return {
            "chores": [_enrich_chore(c, cat_map) for c in chores],
            "by_status": _status_breakdown(chores),
        }


class SkylightAllMealsSensor(_SkylightBaseSensor):
    """Every meal in the coordinator's cached window (today through +7 days),
    unfiltered by date — the meal-planning counterpart of ``All chores``.

    Skylight returns planned meals for the whole requested window: one-off
    meals carry a single-element ``instances`` list, so future dinners are
    already in ``coordinator.data`` and only the today sensors' own date
    check hides them. Meals without any occurrence date are skipped,
    consistent with the today sensors.
    """

    _attr_name = "All meals"
    _attr_icon = "mdi:silverware-fork-knife"

    def __init__(self, coordinator, frame_id, frame_name):
        super().__init__(coordinator, frame_id, frame_name)
        self._attr_unique_id = f"skylight_{frame_id}_all_meals"

    def _rows(self) -> list[tuple[dict, list[str]]]:
        now = dt_util.now().date()
        return _all_meal_rows(
            self.coordinator.data or {},
            now.isoformat(),
            (now + timedelta(days=7)).isoformat(),
        )

    @property
    def native_value(self) -> int:
        return len(self._rows())

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        rows = self._rows()
        cats, recipes = _meal_included_maps(self.coordinator.data or {})
        slot_names = _meal_slot_names(self.coordinator.data or {})
        by_slot: dict[str, int] = {label: 0 for label in slot_names.values()}
        by_date: dict[str, int] = {}
        meals: list[dict[str, Any]] = []
        for m, dates in rows:
            slot = slot_names.get(_meal_category_id(m) or "", "Other")
            by_slot[slot] = by_slot.get(slot, 0) + 1
            for d in dates:
                by_date[d] = by_date.get(d, 0) + 1
            entry = _enrich_meal(m, cats, recipes, slot_names)
            entry["dates"] = dates
            meals.append(entry)
        return {
            "meals": meals,
            "by_slot": by_slot,
            "by_date": dict(sorted(by_date.items())),
        }


class SkylightMealsTodaySensor(_SkylightBaseSensor):
    _attr_name = "Meals today"
    _attr_icon = "mdi:silverware-fork-knife"

    def __init__(self, coordinator, frame_id, frame_name):
        super().__init__(coordinator, frame_id, frame_name)
        self._attr_unique_id = f"skylight_{frame_id}_meals_today"

    def _today_meals(self) -> list[dict]:
        today = dt_util.now().date().isoformat()
        out = []
        for m in _meal_entries(self.coordinator.data or {}):
            attrs = m.get("attributes", {}) if isinstance(m, dict) else {}
            if _meal_scheduled_for_today(attrs, today):
                out.append(m)
        return out

    @property
    def native_value(self) -> int:
        return len(self._today_meals())

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        meals = self._today_meals()
        cats, recipes = _meal_included_maps(self.coordinator.data or {})
        slot_names = _meal_slot_names(self.coordinator.data or {})
        by_slot: dict[str, int] = {label: 0 for label in slot_names.values()}
        for m in meals:
            cat_id = _meal_category_id(m)
            slot = slot_names.get(cat_id or "", "Other")
            by_slot[slot] = by_slot.get(slot, 0) + 1
        return {
            "meals": [_enrich_meal(m, cats, recipes, slot_names) for m in meals],
            "by_slot": by_slot,
        }


class SkylightMealSlotSensor(_SkylightBaseSensor):
    """One entity per meal slot (Breakfast/Lunch/Dinner/Snack)."""

    _attr_icon = "mdi:silverware-fork-knife"

    def __init__(self, coordinator, frame_id, frame_name, category_id: str, label: str):
        super().__init__(coordinator, frame_id, frame_name)
        self._category_id = str(category_id)
        self._slot_label = label
        self._attr_name = f"{label} today"
        self._attr_unique_id = f"skylight_{frame_id}_meal_slot_{category_id}"

    def _slot_meals(self) -> list[dict]:
        today = dt_util.now().date().isoformat()
        out = []
        for m in _meal_entries(self.coordinator.data or {}):
            attrs = m.get("attributes", {}) if isinstance(m, dict) else {}
            if not _meal_scheduled_for_today(attrs, today):
                continue
            if _meal_category_id(m) != self._category_id:
                continue
            out.append(m)
        return out

    @property
    def native_value(self) -> str:
        meals = self._slot_meals()
        if not meals:
            return "none"
        cats, recipes = _meal_included_maps(self.coordinator.data or {})
        summaries = []
        for m in meals:
            enriched = _enrich_meal(m, cats, recipes)
            # Prefer recipe title when it's meaningfully different from the summary.
            title = enriched.get("recipe_title") or enriched.get("summary") or "?"
            summaries.append(title)
        return ", ".join(summaries)[:255]

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        meals = self._slot_meals()
        cats, recipes = _meal_included_maps(self.coordinator.data or {})
        slot_names = _meal_slot_names(self.coordinator.data or {})
        return {
            # The frame's own ID for this slot — what `meal_category_id` wants
            # in `plan_meal` and `create_recipe`. IDs differ per account.
            "category_id": self._category_id,
            "count": len(meals),
            "meals": [_enrich_meal(m, cats, recipes, slot_names) for m in meals],
        }


class SkylightTaskBoxSensor(_SkylightBaseSensor):
    """Reusable chore-template items — the frame's Task Box.

    State is the item count. `extra_state_attributes.items` lists every
    template with summary, emoji, reward_points, and routine flag — the pool
    the frame pulls from when adding an ad-hoc chore from its touchscreen.
    """

    _attr_name = "Task box"
    _attr_icon = "mdi:clipboard-list-outline"

    def __init__(self, coordinator, frame_id, frame_name):
        super().__init__(coordinator, frame_id, frame_name)
        self._attr_unique_id = f"skylight_{frame_id}_task_box"

    def _items(self) -> list[dict]:
        raw = (self.coordinator.data or {}).get("task_box")
        if raw is None:
            return []
        entries = raw if isinstance(raw, list) else raw.get("data", [])
        return [e for e in entries if isinstance(e, dict)]

    @property
    def native_value(self) -> int:
        return len(self._items())

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {
            "items": [
                {
                    "id": e.get("id"),
                    "summary": e.get("attributes", {}).get("summary"),
                    "emoji": e.get("attributes", {}).get("emoji_icon"),
                    "reward_points": e.get("attributes", {}).get("reward_points"),
                    "routine": e.get("attributes", {}).get("routine"),
                }
                for e in self._items()
            ]
        }


class SkylightRewardPointsSensor(_SkylightBaseSensor):
    _attr_icon = "mdi:star-circle"
    _attr_native_unit_of_measurement = "★"

    def __init__(
        self,
        coordinator: SkylightSensorCoordinator,
        frame_id: str,
        frame_name: str,
        category_id: str,
        label: str,
    ) -> None:
        super().__init__(coordinator, frame_id, frame_name)
        self._category_id = category_id
        self._attr_name = f"{label} stars"
        self._attr_unique_id = f"skylight_{frame_id}_stars_{category_id}"

    @property
    def native_value(self) -> int | None:
        rp = (self.coordinator.data or {}).get("reward_points")
        if rp is None:
            return None
        entries = rp if isinstance(rp, list) else rp.get("data", [])
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            if str(entry.get("category_id")) == str(self._category_id):
                return _pick(entry.get("current_point_balance"), entry.get("balance"))
            attrs = entry.get("attributes", {})
            rel = (entry.get("relationships", {}) or {}).get("category", {}) or {}
            data = rel.get("data") or {}
            if str(data.get("id")) == str(self._category_id):
                return _pick(
                    attrs.get("current_point_balance"),
                    attrs.get("balance"),
                    attrs.get("points"),
                )
        return None
