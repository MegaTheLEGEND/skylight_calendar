"""Todo platform: HA Todo entities per Skylight list AND per family member's chore queue."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from datetime import date, datetime
from typing import Any

from homeassistant.components.todo import (
    TodoItem,
    TodoItemStatus,
    TodoListEntity,
    TodoListEntityFeature,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from .chore_ids import split_chore_uid
from .const import CHORE_COMPLETE_STATUSES, DOMAIN
from .coordinator import SkylightListsCoordinator, SkylightSensorCoordinator
from .errors import raise_write_error
from .lib.skylight_api import SkylightAPI, SkylightAPIError, SkylightAuthError

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    data = hass.data[DOMAIN][entry.entry_id]
    lists_coord: SkylightListsCoordinator = data["lists_coordinator"]
    sensor_coord: SkylightSensorCoordinator = data["sensor_coordinator"]
    api: SkylightAPI = data["api"]
    frame_id: str = data["frame_id"]
    frame_name: str = data["frame_name"]

    entities: list[TodoListEntity] = []

    # 1) One entity per Skylight list, tracked by id so later polls can mark
    #    one unavailable, bring it back, or refresh its name in place.
    per_list: dict[str, SkylightTodoList] = {}
    for list_id, list_data in (lists_coord.data or {}).items():
        entity = SkylightTodoList(
            lists_coord, api, frame_id, frame_name, list_id, list_data["name"]
        )
        per_list[list_id] = entity
        entities.append(entity)

    # 2) One entity per family member: their chore queue (completeable from HA).
    for cat_id, label in _profile_categories(sensor_coord.data or {}):
        entities.append(
            SkylightMemberChoreTodo(
                sensor_coord, api, frame_id, frame_name, cat_id, label
            )
        )

    async_add_entities(entities)

    # Registry entries of lists that were deleted while the integration was
    # not loaded are dropped here; a list deleted under a running integration
    # goes unavailable on the next poll (below) and is dropped at the next
    # setup. Only a poll that fetched EVERY list's items may retire anything:
    # a list whose items fetch failed is absent from the data without being
    # gone, and removing its entry would discard the user's name, icon, area
    # and aliases (a returning list gets a fresh entity id; customisations
    # are not restored).
    if lists_coord.lists_ok:
        _remove_stale_list_entries(hass, entry, frame_id, set(per_list))

    @callback
    def _handle_lists_update() -> None:
        current = lists_coord.data or {}
        changed: list[SkylightTodoList] = []
        new_entities: list[TodoListEntity] = []
        for lid, ldata in current.items():
            entity = per_list.get(lid)
            if entity is None:
                entity = SkylightTodoList(
                    lists_coord, api, frame_id, frame_name, lid, ldata["name"]
                )
                per_list[lid] = entity
                new_entities.append(entity)
            elif entity.update_source(ldata):
                changed.append(entity)
        if lists_coord.lists_ok:
            for lid, entity in per_list.items():
                if lid not in current and not entity.list_missing:
                    entity.mark_list_missing()
                    changed.append(entity)
        if new_entities:
            async_add_entities(new_entities)
        for entity in changed:
            if entity.hass is not None:
                entity.async_write_ha_state()

    entry.async_on_unload(lists_coord.async_add_listener(_handle_lists_update))


def _remove_stale_list_entries(
    hass: HomeAssistant, entry: ConfigEntry, frame_id: str, live_ids: set[str]
) -> None:
    """Drop registry entries of lists that no longer exist (the per-member chore lists are untouched)."""
    registry = er.async_get(hass)
    prefix = f"skylight_{frame_id}_list_"
    for reg_entry in er.async_entries_for_config_entry(registry, entry.entry_id):
        uid = reg_entry.unique_id or ""
        if uid.startswith(prefix) and uid[len(prefix):] not in live_ids:
            registry.async_remove(reg_entry.entity_id)


def _profile_categories(data: dict) -> list[tuple[str, str]]:
    cats = (data.get("categories") or {}).get("data", [])
    out: list[tuple[str, str]] = []
    for c in cats:
        attrs = c.get("attributes", {})
        if not attrs.get("linked_to_profile"):
            continue
        label = attrs.get("label", "")
        if "@" in label:
            continue
        out.append((str(c.get("id")), label))
    return out


def _list_item_status(status: TodoItemStatus | None) -> str:
    """HA todo status → the ``pending``/``completed`` a *list item* uses.

    Deliberately not shared with chores: a chore's finished state is the literal
    ``complete``, and it's set through a separate endpoint rather than as a
    field. Merging the two is what made ticking a chore silently do nothing.
    """
    return "completed" if status == TodoItemStatus.COMPLETED else "pending"


def _chore_is_complete(attrs: dict) -> bool:
    """Whether a chore counts as done.

    Checks the completion timestamps as well as ``status`` on purpose. A filled
    ``completed_on`` / ``completed_at`` is unambiguous, and it covers the case
    where the chore *list* feed represents completion differently from the
    completions response — recurring chores expand into per-occurrence records
    (note the ``group``/``series`` fields), so an occurrence may well carry the
    date without the parent's status changing.
    """
    if str(attrs.get("status") or "") in CHORE_COMPLETE_STATUSES:
        return True
    return bool(attrs.get("completed_on") or attrs.get("completed_at"))


def _chore_start(due: date | datetime | None) -> str | None:
    """Map a HA due date onto a chore's ``start``.

    Skylight chores are day-scoped, so a due *datetime* loses its time component.
    An item with no due date is an undated chore: Skylight's create route takes
    ``start: null`` for it and the dated chores feed returns it with ``start``
    null (verified on the wire, 2026-12-22). ``None`` out therefore means "no
    date", never "today".
    """
    if isinstance(due, datetime):
        return due.date().isoformat()
    if isinstance(due, date):
        return due.isoformat()
    return None


def _cached_start(attrs: Mapping[str, Any]) -> object:
    """The day the item's due date is rendered from — the same chain ``todo_items`` uses."""
    return attrs.get("start") or attrs.get("date") or attrs.get("due_date")


def _same_day(a: object, b: object) -> bool:
    """Whether two chore ``start`` values name the same day (``None`` = undated)."""
    left = str(a)[:10] if a else None
    right = str(b)[:10] if b else None
    return left == right


class SkylightTodoList(CoordinatorEntity[SkylightListsCoordinator], TodoListEntity):
    _attr_has_entity_name = True
    _attr_supported_features = (
        TodoListEntityFeature.CREATE_TODO_ITEM
        | TodoListEntityFeature.UPDATE_TODO_ITEM
        | TodoListEntityFeature.DELETE_TODO_ITEM
    )

    def __init__(
        self,
        coordinator: SkylightListsCoordinator,
        api: SkylightAPI,
        frame_id: str,
        frame_name: str,
        list_id: str,
        list_name: str,
    ) -> None:
        super().__init__(coordinator)
        self._api = api
        self._frame_id = frame_id
        self.list_id = list_id
        self._attr_name = list_name
        self._attr_unique_id = f"skylight_{frame_id}_list_{list_id}"
        self._list_missing = False
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, frame_id)},
            name=frame_name,
            manufacturer="Skylight",
            model="Calendar Frame",
        )

    @property
    def list_missing(self) -> bool:
        """The frame no longer has this list."""
        return self._list_missing

    @property
    def available(self) -> bool:
        # Unavailable, not removed, from the poll that notices: automations and
        # history keep their entity, and a list that comes back reuses it.
        return super().available and not self._list_missing

    def update_source(self, data: Mapping[str, Any]) -> bool:
        """The list is still there: bring the entity back, refresh its name."""
        was_missing = self._list_missing
        self._list_missing = False
        name = (data or {}).get("name") or self._attr_name
        renamed = name != self._attr_name
        self._attr_name = name
        return was_missing or renamed

    def mark_list_missing(self) -> None:
        self._list_missing = True

    @property
    def todo_items(self) -> list[TodoItem] | None:
        list_data = (self.coordinator.data or {}).get(self.list_id)
        if list_data is None:
            return None
        items: list[TodoItem] = []
        for it in list_data["items"]:
            status = (
                TodoItemStatus.COMPLETED
                if it["status"] == "completed"
                else TodoItemStatus.NEEDS_ACTION
            )
            items.append(TodoItem(summary=it["name"], uid=it["id"], status=status))
        return items

    async def async_create_todo_item(self, item: TodoItem) -> None:
        try:
            await self._api.add_list_item(self._frame_id, self.list_id, item.summary or "")
        except (SkylightAPIError, SkylightAuthError) as err:
            raise_write_error(
                err,
                auth_action="adding the to-do item",
                api_message=f"Skylight rejected the to-do item: {err}",
            )
        await self.coordinator.async_request_refresh()

    async def async_update_todo_item(self, item: TodoItem) -> None:
        attrs: dict = {}
        if item.summary is not None:
            attrs["label"] = item.summary
        if item.status is not None:
            attrs["status"] = _list_item_status(item.status)
        if attrs and item.uid:
            try:
                await self._api.update_list_item(
                    self._frame_id, self.list_id, item.uid, attrs
                )
            except (SkylightAPIError, SkylightAuthError) as err:
                raise_write_error(
                    err,
                    auth_action="updating the to-do item",
                    api_message=f"Skylight rejected the to-do item update: {err}",
                )
            await self.coordinator.async_request_refresh()

    async def async_delete_todo_items(self, uids: list[str]) -> None:
        try:
            for uid in uids:
                await self._api.delete_list_item(self._frame_id, self.list_id, uid)
        except (SkylightAPIError, SkylightAuthError) as err:
            raise_write_error(
                err,
                auth_action="deleting the to-do item",
                api_message=f"Skylight rejected the to-do item delete: {err}",
            )
        await self.coordinator.async_request_refresh()


class SkylightMemberChoreTodo(
    CoordinatorEntity[SkylightSensorCoordinator], TodoListEntity
):
    """A single family member's chore queue as a HA Todo entity.

    Full CRUD: chores created here are assigned to this member's category, and
    completing one round-trips to the frame plus the rewards ledger. A chore's
    due date maps onto its ``start`` day.
    """

    _attr_has_entity_name = True
    _attr_supported_features = (
        TodoListEntityFeature.CREATE_TODO_ITEM
        | TodoListEntityFeature.UPDATE_TODO_ITEM
        | TodoListEntityFeature.DELETE_TODO_ITEM
        | TodoListEntityFeature.SET_DUE_DATE_ON_ITEM
        | TodoListEntityFeature.SET_DESCRIPTION_ON_ITEM
    )

    def __init__(
        self,
        coordinator: SkylightSensorCoordinator,
        api: SkylightAPI,
        frame_id: str,
        frame_name: str,
        category_id: str,
        label: str,
    ) -> None:
        super().__init__(coordinator)
        self._api = api
        self._frame_id = frame_id
        self._category_id = str(category_id)
        self._attr_name = f"{label} chores"
        self._attr_unique_id = f"skylight_{frame_id}_chore_todo_{category_id}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, frame_id)},
            name=frame_name,
            manufacturer="Skylight",
            model="Calendar Frame",
        )

    def _member_chores(self) -> list[dict]:
        raw = (self.coordinator.data or {}).get("chores")
        if raw is None:
            return []
        entries = raw if isinstance(raw, list) else raw.get("data", []) or []
        out = []
        for c in entries:
            rel = (c.get("relationships", {}) or {}).get("category", {}) or {}
            data = rel.get("data") or {}
            assignee = str(data.get("id") or c.get("attributes", {}).get("category_id") or "")
            if assignee == self._category_id:
                out.append(c)
        return out

    @property
    def todo_items(self) -> list[TodoItem] | None:
        result: list[TodoItem] = []
        for c in self._member_chores():
            attrs = c.get("attributes", {}) if isinstance(c, dict) else {}
            summary = attrs.get("summary") or attrs.get("name") or "Chore"
            status = (
                TodoItemStatus.COMPLETED
                if _chore_is_complete(attrs)
                else TodoItemStatus.NEEDS_ACTION
            )
            uid = str(c.get("id"))
            due_raw = (
                attrs.get("start")
                or attrs.get("date")
                or attrs.get("due_date")
                or ""
            )
            due: date | datetime | None = None
            if isinstance(due_raw, str) and len(due_raw) >= 10:
                try:
                    due = date.fromisoformat(due_raw[:10])
                except ValueError:
                    due = None
            result.append(
                TodoItem(
                    summary=summary,
                    uid=uid,
                    status=status,
                    due=due,
                    description=attrs.get("description") or None,
                )
            )
        return result

    async def async_create_todo_item(self, item: TodoItem) -> None:
        # Skylight's create route takes no status, so a new chore always starts
        # pending — completing it is a second call the user makes from the list.
        try:
            await self._api.create_chores(
                self._frame_id,
                summary=item.summary or "Chore",
                start=_chore_start(item.due),
                category_ids=[self._category_id],
                description=item.description,
            )
        except (SkylightAPIError, SkylightAuthError) as err:
            raise_write_error(
                err,
                auth_action="adding the chore",
                api_message=f"Skylight rejected the new chore: {err}",
            )
        await self._refresh_after_write()

    def _chore_attributes(self, uid: str) -> dict:
        for c in self._member_chores():
            if str(c.get("id")) == str(uid):
                return c.get("attributes", {}) or {}
        return {}

    def _apply_to_snapshot(self, uid: str, attributes: dict | None, *, removed: bool = False) -> None:
        """Fold a successful write into the coordinator's cached rows.

        Home Assistant batches ``async_request_refresh`` (10 s) and Skylight's
        chores feed can omit a row for several seconds after it is written, so a
        poll right after a write is either stale or briefly wrong — and for that
        long Home Assistant's own view of the item, which the next
        ``todo.update_item`` is merged onto and which an update is compared
        against, would not show the write: a cleared date read as "unchanged",
        a renamed item was not findable by its new name. The cached view is
        therefore updated here, and the poll reconciles it later.
        """
        raw = (self.coordinator.data or {}).get("chores")
        rows = raw if isinstance(raw, list) else (raw.get("data") if isinstance(raw, dict) else None)
        if not rows:
            return
        series = split_chore_uid(uid).series
        for index in range(len(rows) - 1, -1, -1):
            row = rows[index]
            if not isinstance(row, dict):
                continue
            row_id = str(row.get("id"))
            if row_id != str(uid) and not (removed and (row_id == series or row_id.startswith(series + "-"))):
                continue
            if removed:
                rows.pop(index)
            elif attributes:
                attrs = row.get("attributes")
                attrs = attrs if isinstance(attrs, dict) else {}
                attrs.update(attributes)
                row["attributes"] = attrs
                break
        self.async_write_ha_state()

    async def _refresh_after_write(self) -> None:
        """Ask for the poll that reconciles the cached view with Skylight."""
        await self.coordinator.async_request_refresh()

    async def async_update_todo_item(self, item: TodoItem) -> None:
        if not item.uid:
            return

        chore_id, instance_date, instance_time = split_chore_uid(item.uid)
        attrs = self._chore_attributes(item.uid)

        # HA merges an update onto the existing item and passes ``None`` for a
        # field the call explicitly cleared (``todo.update_item`` with
        # ``due_date: null`` / ``description: null``), so a field is sent only
        # when it differs from what Skylight holds: that is what makes a clear a
        # clear, and keeps a rename from re-sending the date it did not touch.
        attributes: dict = {}
        if item.summary is not None and item.summary != attrs.get("summary"):
            attributes["summary"] = item.summary
        if not _same_day(_chore_start(item.due), _cached_start(attrs)):
            attributes["start"] = _chore_start(item.due)
        if (item.description or None) != (attrs.get("description") or None):
            attributes["description"] = item.description
        if attributes:
            try:
                await self._api.update_chore(self._frame_id, chore_id, attributes)
            except (SkylightAPIError, SkylightAuthError) as err:
                raise_write_error(
                    err,
                    auth_action="updating the chore",
                    api_message=f"Skylight rejected the chore update: {err}",
                )

        # Completion lives on its own sub-resource, so only touch it when the
        # tick actually changed: HA re-sends the whole item on any edit, and
        # clearing an already-incomplete chore isn't necessarily a no-op.
        if item.status is not None:
            want_complete = item.status == TodoItemStatus.COMPLETED
            if want_complete != _chore_is_complete(attrs):
                # Which occurrence is being ticked comes from the composite UID:
                # its date, plus its time of day for a timed chore (#18). Both
                # are None for a bare-UID chore, and the API requires them to be
                # absent then, even when start is set — the composite UID format
                # is the sole signal that they're needed.
                if want_complete:
                    # The frame files completions by calendar day, so use HA's
                    # local date rather than UTC.
                    try:
                        await self._api.complete_chore(
                            self._frame_id,
                            chore_id,
                            dt_util.now().date().isoformat(),
                            instance_date,
                            instance_time=instance_time,
                        )
                    except (SkylightAPIError, SkylightAuthError) as err:
                        raise_write_error(
                            err,
                            auth_action="completing the chore",
                            api_message=f"Skylight rejected the chore completion: {err}",
                        )
                else:
                    try:
                        await self._api.uncomplete_chore(
                            self._frame_id,
                            chore_id,
                            instance_date,
                            instance_time=instance_time,
                        )
                    except (SkylightAPIError, SkylightAuthError) as err:
                        raise_write_error(
                            err,
                            auth_action="updating the chore",
                            api_message=f"Skylight rejected the chore update: {err}",
                        )

        self._apply_to_snapshot(item.uid, attributes)
        await self._refresh_after_write()

    async def async_delete_todo_items(self, uids: list[str]) -> None:
        try:
            for uid in uids:
                await self._api.delete_chore(self._frame_id, split_chore_uid(uid).series)
                self._apply_to_snapshot(uid, None, removed=True)
        except (SkylightAPIError, SkylightAuthError) as err:
            raise_write_error(
                err,
                auth_action="deleting the chore",
                api_message=f"Skylight rejected the chore delete: {err}",
            )
        await self._refresh_after_write()
