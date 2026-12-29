"""Calendar entities: one aggregate 'All' + one per source_calendar."""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping
from datetime import date, datetime, timedelta
from typing import Any

from homeassistant.components.calendar import (
    CalendarEntity,
    CalendarEntityFeature,
    CalendarEvent,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from .const import DOMAIN
from .coordinator import SkylightCalendarCoordinator
from .errors import raise_write_error
from .lib.skylight_api import SkylightAPIError, SkylightAuthError

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    data = hass.data[DOMAIN][entry.entry_id]
    coord: SkylightCalendarCoordinator = data["calendar_coordinator"]
    frame_id: str = data["frame_id"]
    frame_name: str = data["frame_name"]

    # Aggregate entity (backward-compatible with pre-refactor unique_id).
    entities: list[CalendarEntity] = [
        SkylightAggregateCalendar(coord, frame_id, frame_name),
    ]

    def _current_sources() -> dict[str, dict]:
        """The frame's source calendars by id, from a list that was fetched."""
        d = coord.data or {}
        return {
            str(sc.get("id")): sc
            for sc in d.get("source_calendars", []) or []
            if isinstance(sc, dict) and sc.get("id") is not None
        }

    # Initial per-source entities, tracked by source id so later polls can
    # mark one unavailable, bring it back, or refresh its name in place.
    per_source: dict[str, SkylightSourceCalendar] = {}
    for sid, sc in _current_sources().items():
        entity = SkylightSourceCalendar(coord, frame_id, frame_name, sid, sc.get("name") or sid)
        per_source[sid] = entity
        entities.append(entity)

    async_add_entities(entities)

    if (coord.data or {}).get("source_calendars_ok"):
        # Registry entries for sources that no longer exist are dropped at
        # setup (the entity itself went unavailable on an earlier poll).
        _remove_stale_source_entries(hass, entry, frame_id, set(per_source))

    @callback
    def _handle_update() -> None:
        data = coord.data or {}
        if not data.get("source_calendars_ok"):
            # Only a fetched list may retire or rename an entity: a failed
            # fetch looks like "no sources" and must change nothing.
            return
        current = _current_sources()
        new_entities: list[CalendarEntity] = []
        changed: list[SkylightSourceCalendar] = []
        for sid, sc in current.items():
            entity = per_source.get(sid)
            if entity is None:
                entity = SkylightSourceCalendar(
                    coord, frame_id, frame_name, sid, sc.get("name") or sid
                )
                per_source[sid] = entity
                new_entities.append(entity)
            elif entity.update_source(sc):
                changed.append(entity)
        for sid, entity in per_source.items():
            if sid not in current and not entity.source_missing:
                entity.mark_source_missing()
                changed.append(entity)
        if new_entities:
            async_add_entities(new_entities)
        for entity in changed:
            if entity.hass is not None:
                entity.async_write_ha_state()

    entry.async_on_unload(coord.async_add_listener(_handle_update))


def _remove_stale_source_entries(
    hass: HomeAssistant, entry: ConfigEntry, frame_id: str, live_ids: set[str]
) -> None:
    """Drop registry entries of source calendars that are no longer connected.

    A removed source's entity goes unavailable as soon as a poll notices; at
    the next setup its registry entry is removed here so the entity list does
    not collect ghosts. Safe for a source that comes back later: the
    unique_id is stable, so HA hands it the same entity again.
    """
    registry = er.async_get(hass)
    prefix = f"skylight_{frame_id}_calendar_source_"
    for reg_entry in er.async_entries_for_config_entry(registry, entry.entry_id):
        uid = reg_entry.unique_id or ""
        if uid.startswith(prefix) and uid[len(prefix):] not in live_ids:
            registry.async_remove(reg_entry.entity_id)


def _parse_wire_datetime(value: str) -> date | datetime:
    """Parse a Skylight wire datetime: a bare date is an all-day marker."""
    if len(value) == 10:
        return date.fromisoformat(value)
    if (parsed := dt_util.parse_datetime(value)) is not None:
        return parsed
    raise ValueError(f"Unparsable Skylight datetime: {value}")


def _as_datetime(value: date | datetime) -> datetime:
    """Normalise a CalendarEvent start/end (date or datetime) to a datetime."""
    if isinstance(value, datetime):
        return value
    return dt_util.start_of_local_day(value)


def _to_all_day(start: date | datetime, end: date | datetime) -> tuple[date, date]:
    """Collapse an all-day event to Home Assistant's date form.

    Skylight marks all-day events with ``all_day`` and expresses their bounds as
    midnights (``2026-12-20T00:00:00.000-06:00``), or as bare dates on some
    feeds. In both forms the end is *exclusive* — the midnight after the last
    day — which is exactly Home Assistant's convention, so no day is added.
    Skylight accepts ``ends_at == starts_at`` as a zero-length event; show it
    on its single day rather than as nothing.
    """
    start_day = start.date() if isinstance(start, datetime) else start
    end_day = end.date() if isinstance(end, datetime) else end
    if end_day <= start_day:
        end_day = start_day + timedelta(days=1)
    return start_day, end_day


def _parse_events(
    raw_events: dict, source_id: str | None = None, source_key: str | None = None
) -> list[CalendarEvent]:
    """Parse Skylight event feed → CalendarEvent list, optionally filtered by source calendar."""
    events: list[CalendarEvent] = []
    for ev in raw_events.get("data") or []:
        attrs = ev.get("attributes", {})
        if source_id is not None:
            rels = ev.get("relationships", {}) or {}
            sc_rel = rels.get("source_calendar", {}) or {}
            sc_data = sc_rel.get("data") or {}
            ev_source = str(sc_data.get("id") or attrs.get("source_calendar_id") or "")
            if ev_source:
                if ev_source != str(source_id):
                    continue
            elif source_key:
                # The frames API returns no source_calendar relationship on an event.
                # The only link back is calendar_event.calendar_id matching the
                # source calendar's source_id.
                if str(attrs.get("calendar_id") or "") != str(source_key):
                    continue
            else:
                continue
        starts = attrs.get("starts_at")
        ends = attrs.get("ends_at")
        if not starts or not ends:
            continue
        try:
            start = _parse_wire_datetime(starts)
            end = _parse_wire_datetime(ends)
        except ValueError:
            continue
        if attrs.get("all_day") or not isinstance(start, datetime):
            start, end = _to_all_day(start, end)
        uid = str(ev.get("id")) if ev.get("id") is not None else None
        # A row of a repeating event is marked with a recurrence_id, which makes
        # HA's calendar ask "this event / this and following / all events" before
        # an edit or delete; the write policy below then keeps the one choice
        # Skylight can honour. uid stays the occurrence id Skylight addresses.
        recurring = attrs.get("recurring") is True or bool(attrs.get("rrule"))
        events.append(
            CalendarEvent(
                start=start,
                end=end,
                summary=attrs.get("summary") or "Skylight Event",
                description=attrs.get("description") or "",
                location=attrs.get("location") or "",
                uid=uid,
                recurrence_id=uid if recurring and uid else None,
            )
        )
    return events


def _wire_datetime(value: date | datetime) -> str:
    """Serialise a HA start/end for Skylight (bare date ⇒ all-day event)."""
    return value.isoformat()


def _localize(value: date | datetime) -> date | datetime:
    """A naive datetime is Home Assistant local time, as ``dt_util.as_local`` reads it.

    Serialised bare it would carry no offset and Skylight would place it in
    the frame's own zone; with the offset it means what the caller wrote.
    Dates and aware datetimes pass through untouched.
    """
    if isinstance(value, datetime) and value.tzinfo is None:
        return dt_util.as_local(value)
    return value


def _to_skylight_fields(data: Mapping[str, Any]) -> dict:
    """Map HA calendar service fields onto Skylight's flat event body.

    HA passes ``dtstart``/``dtend``/``summary``/``description``/``location``/
    ``rrule``; only the keys actually present are translated, so the same mapper
    serves both create (all fields) and update (partial patch).
    """
    out: dict[str, Any] = {}
    start = data.get("dtstart")
    end = data.get("dtend")
    # Localise each side on its own: this mapper also serves partial patches,
    # and a lone naive dtstart must not go out without an offset either.
    start = _localize(start) if start is not None else None
    end = _localize(end) if end is not None else None
    if start is not None and end is not None:
        # HA validates create/edit pairs at its service and websocket boundary
        # (same type, consistent timezone, end after start), but these entity
        # methods are also reachable without that layer, and Skylight accepts a
        # zero-length or backwards event without complaint (an all-day event
        # with end == start is stored as a single midnight). Apply the same
        # rules skylight.create_event applies via _event_window.
        if isinstance(start, datetime) != isinstance(end, datetime):
            raise HomeAssistantError(
                "Start and end must both be dates (all-day) or both be date and time."
            )
        if end <= start:
            raise HomeAssistantError("The event has to end after it starts.")
    if "summary" in data:
        out["summary"] = data["summary"]
    if "description" in data:
        out["description"] = data["description"] or ""
    if "location" in data:
        out["location"] = data["location"] or ""
    if start is not None:
        out["starts_at"] = _wire_datetime(start)
        out["all_day"] = not isinstance(start, datetime)
    if end is not None:
        out["ends_at"] = _wire_datetime(end)
    if rrule := data.get("rrule"):
        # Skylight stores recurrence as a list of iCal lines while HA hands over a
        # bare rule body ("FREQ=WEEKLY;BYDAY=SA"), hence the prefix. The exact
        # shape Skylight wants here is inferred from its type definitions, not
        # observed against a live frame.
        out["rrule"] = [rrule if rrule.startswith("RRULE:") else f"RRULE:{rrule}"]
    return out


class _SkylightCalendarBase(
    CoordinatorEntity[SkylightCalendarCoordinator], CalendarEntity
):
    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: SkylightCalendarCoordinator,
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

    def _row_or_shape_repeating(self, uid: str) -> bool | None:
        """The row's own answer; for a row the poll has not seen, the uid's shape."""
        repeating = _row_repeating((self.coordinator.data or {}).get("events"), uid)
        if repeating is None and _occurrence_shaped(uid):
            return True
        return repeating

    def _source_filter(self) -> str | None:
        return None

    def _source_key(self) -> str | None:
        return None

    def _all_events(self) -> list[CalendarEvent]:
        raw = (self.coordinator.data or {}).get("events", {}) or {}
        return _parse_events(raw, self._source_filter(), self._source_key())

    @property
    def event(self) -> CalendarEvent | None:
        now = dt_util.now()
        # An event still running has the earliest start of everything that
        # ends in the future, so sorting by start puts it first. Skylight
        # already returns every occurrence of a repeating event as its own
        # row, so there is nothing to expand here.
        upcoming = [e for e in self._all_events() if _as_datetime(e.end) > now]
        upcoming.sort(key=lambda e: _as_datetime(e.start))
        return upcoming[0] if upcoming else None

    async def async_get_events(
        self,
        hass: HomeAssistant,
        start_date: datetime,
        end_date: datetime,
    ) -> list[CalendarEvent]:
        events = self._all_events()
        if not self.coordinator.covers(start_date.date(), end_date.date()):
            events = await self._with_live_events(events, start_date, end_date)
        # Strict overlap, with all-day events compared as local midnights, so a
        # bare-date event never hits a date/datetime comparison error.
        return [
            ev
            for ev in events
            if _as_datetime(ev.start) < end_date and _as_datetime(ev.end) > start_date
        ]

    async def _with_live_events(
        self, cached: list[CalendarEvent], start_date: datetime, end_date: datetime
    ) -> list[CalendarEvent]:
        """Add events fetched live for a view the poll window doesn't cover.

        A calendar view outside the polled range is allowed to be incomplete,
        never to fail: an API error degrades to the polled events with a log
        line. An authentication failure is not degraded - it is raised for the
        caller and a refresh is requested so the next poll reports it too.
        """
        try:
            raw = await self.coordinator.async_fetch_events(
                start_date.date(), end_date.date()
            )
        except SkylightAuthError as err:
            self.hass.async_create_task(self.coordinator.async_request_refresh())
            raise HomeAssistantError(
                "Skylight rejected the sign-in while fetching events; "
                "re-authenticate the Skylight integration."
            ) from err
        except SkylightAPIError as err:
            _LOGGER.warning(
                "Could not fetch %s to %s from Skylight (%s); showing the polled window only",
                start_date.date(),
                end_date.date(),
                err,
            )
            return cached
        seen = {ev.uid for ev in cached if ev.uid is not None}
        # A feed row without an id can't be matched by uid; match it by what
        # it says instead, or the same row shows twice when the polled and the
        # live window overlap.
        seen_unkeyed = {_unkeyed(ev) for ev in cached if ev.uid is None}
        merged = list(cached)
        for ev in _parse_events(raw, self._source_filter(), self._source_key()):
            if ev.uid is not None:
                if ev.uid in seen:
                    continue
                seen.add(ev.uid)
            else:
                key = _unkeyed(ev)
                if key in seen_unkeyed:
                    continue
                seen_unkeyed.add(key)
            merged.append(ev)
        return merged

    # ── Writes ──────────────────────────────────────────────────────────

    def _timezone(self) -> str:
        return getattr(self.hass.config, "time_zone", None) or "UTC"

    async def async_create_event(self, **kwargs: Any) -> None:
        fields = _to_skylight_fields(kwargs)
        starts_at = fields.get("starts_at")
        ends_at = fields.get("ends_at")
        if not starts_at or not ends_at:
            raise HomeAssistantError("A Skylight event needs both a start and an end.")
        try:
            await self.coordinator.api.create_calendar_event(
                self._frame_id,
                summary=fields.get("summary") or "Event",
                starts_at=starts_at,
                ends_at=ends_at,
                all_day=fields.get("all_day", False),
                description=fields.get("description"),
                location=fields.get("location"),
                rrule=fields.get("rrule"),
                timezone=self._timezone(),
            )
        except (SkylightAPIError, SkylightAuthError) as err:
            raise_write_error(
                err,
                auth_action="creating the event",
                api_message=f"Skylight rejected the new event: {err}",
            )
        await self.coordinator.async_request_refresh()

    async def async_update_event(
        self,
        uid: str,
        event: dict[str, Any],
        recurrence_id: str | None = None,
        recurrence_range: str | None = None,
    ) -> None:
        repeating = self._row_or_shape_repeating(uid)
        if repeating is None:
            repeating = bool(event.get("rrule"))
        _recurring_write_policy(recurrence_id, recurrence_range, repeating)
        attributes = _to_skylight_fields(event)
        if not attributes:
            return
        attributes["timezone"] = self._timezone()
        try:
            await self.coordinator.api.update_calendar_event(
                self._frame_id, uid, attributes
            )
        except (SkylightAPIError, SkylightAuthError) as err:
            raise_write_error(
                err,
                auth_action="updating the event",
                api_message=f"Skylight rejected the event update: {err}",
            )
        await self.coordinator.async_request_refresh()

    async def async_delete_event(
        self,
        uid: str,
        recurrence_id: str | None = None,
        recurrence_range: str | None = None,
    ) -> None:
        _recurring_write_policy(recurrence_id, recurrence_range, self._row_or_shape_repeating(uid))
        try:
            await self.coordinator.api.delete_calendar_event(self._frame_id, uid)
        except (SkylightAPIError, SkylightAuthError) as err:
            raise_write_error(
                err,
                auth_action="deleting the event",
                api_message=f"Skylight rejected the delete: {err}",
            )
        await self.coordinator.async_request_refresh()


def _unkeyed(ev: CalendarEvent) -> tuple:
    """Identity of an event that carries no uid: when it is and what it says."""
    return (
        _as_datetime(ev.start),
        _as_datetime(ev.end),
        ev.summary,
        getattr(ev, "description", None) or "",
        getattr(ev, "location", None) or "",
    )


def _row_repeating(raw_events: Mapping[str, Any] | None, uid: str) -> bool | None:
    """Whether the event ``uid`` addresses is part of a repeating event.

    Reads the rows themselves, because the client cannot be relied on to say
    so: HA's calendar sends a recurrence_id and a range for a repeating event,
    but a websocket client can send the uid alone (#81 — that deleted a whole
    series in 3.5.0). A row carrying the uid answers directly. A bare uid that
    no row carries is answered by its occurrences: record ids are unique, so a
    bare id that prefixes a polled occurrence id (``<uid>-<epoch>``) is that
    series' id. ``None`` when the polled rows say nothing (outside the window,
    or before the first poll); the caller then decides by
    :func:`_occurrence_shaped` and by what the client sent.
    """
    if uid is None or not isinstance(raw_events, dict):
        return None
    rows = [ev for ev in raw_events.get("data") or [] if isinstance(ev, dict)]
    uid = str(uid)
    for ev in rows:
        if str(ev.get("id")) == uid:
            return _flags_repeating(ev)
    prefix = uid + "-"
    if uid.isdigit() and any(str(ev.get("id")).startswith(prefix) and _flags_repeating(ev) for ev in rows):
        return True
    return None


def _flags_repeating(ev: Mapping[str, Any]) -> bool:
    attrs = ev.get("attributes") or {}
    return attrs.get("recurring") is True or bool(attrs.get("rrule"))


def _occurrence_shaped(uid: str) -> bool:
    """Whether ``uid`` has the shape of one occurrence of a repeating event.

    Wire-proven 2026-12-15: Skylight lists every occurrence of a repeating
    event under ``<series id>-<start epoch>`` and gives a one-off event a bare
    numeric id, so a uid of that shape addresses a repeating event even when
    the row itself is outside the polled window. Treating it as repeating can
    only over-refuse — the safe side of this policy.
    """
    return bool(_OCCURRENCE_UID_RE.fullmatch(str(uid)))


_OCCURRENCE_UID_RE = re.compile(r"\d+-\d+")


def _recurring_write_policy(
    recurrence_id: str | None, recurrence_range: str | None, repeating: bool | None = None
) -> None:
    """A repeating event can only be written as a whole.

    Wire-proven 2026-12-15: Skylight returns every occurrence of a repeating
    event as its own row with a composite id (``<master>-<epoch>``), and an
    edit or delete addressed at ONE of those ids changes or removes the
    WHOLE series. Rows of a repeating event carry a recurrence_id, so HA's
    calendar marks them as repeating and asks before an edit or delete — but
    its stock dialog offers only "Only this event" and "This and all future
    events" (frontend RecurrenceRange: "" and THISANDFUTURE; there is no
    "All events"), and neither can be kept honestly, so both are refused with
    the reason rather than silently changing every occurrence. A plain event
    has no recurrence_id and writes unchanged. ``ALL`` is honoured for
    websocket clients that send it explicitly (it is what the API does); HA's
    own dialog never does.

    ``repeating`` is what the ROWS say (see :func:`_row_repeating`): when the
    event is repeating the write is refused whatever the client sent, so a
    bare occurrence id cannot change a series by accident. When the rows are
    unknown (``None``) the uid's shape and the client's own words remain to go
    by. Outside this guard: a client that strips the id down to the bare
    series number for an event whose occurrences are not polled, or that sends
    ``ALL`` on purpose.
    """
    if recurrence_range == "ALL":
        return
    if repeating is True or recurrence_range or recurrence_id:
        raise HomeAssistantError(
            "Skylight changes a repeating event as a whole, so Home Assistant can't "
            "change just this occurrence or just the future ones. To change the "
            "whole repeating event, use the skylight.update_event or "
            "skylight.delete_event action with its event id, or the Skylight app."
        )


class SkylightAggregateCalendar(_SkylightCalendarBase):
    """Merged view of every source calendar (backward-compatible entity).

    This is the only entity that accepts new events: Skylight puts an event with
    no ``calendar_id`` on the frame's own calendar, whereas pinning one to a
    specific connected source needs account ids we don't read anywhere yet.
    """

    _attr_name = "Calendar"
    _attr_supported_features = (
        CalendarEntityFeature.CREATE_EVENT
        | CalendarEntityFeature.UPDATE_EVENT
        | CalendarEntityFeature.DELETE_EVENT
    )

    def __init__(self, coordinator, frame_id, frame_name):
        super().__init__(coordinator, frame_id, frame_name)
        self._attr_unique_id = f"skylight_{frame_id}_calendar"


class SkylightSourceCalendar(_SkylightCalendarBase):
    """Per-source-calendar entity (one per connected Google/Skylight calendar)."""

    def __init__(self, coordinator, frame_id, frame_name, source_id: str, source_name: str):
        super().__init__(coordinator, frame_id, frame_name)
        self._source_id = str(source_id)
        self._attr_name = source_name
        self._attr_unique_id = f"skylight_{frame_id}_calendar_source_{source_id}"
        self._source_missing = False

    @property
    def source_missing(self) -> bool:
        """The frame no longer lists this source calendar."""
        return self._source_missing

    @property
    def available(self) -> bool:
        # Unavailable, not removed, from the poll that notices: automations
        # and history keep their entity, and a returning source simply comes
        # back. The registry entry is dropped at the next setup.
        return super().available and not self._source_missing

    def update_source(self, source: Mapping[str, Any]) -> bool:
        """The source is still there: bring the entity back, refresh its label.

        Returns whether the entity's state needs rewriting.
        """
        was_missing = self._source_missing
        self._source_missing = False
        name = source.get("name") or self._source_id
        renamed = name != self._attr_name
        self._attr_name = name
        return was_missing or renamed

    def mark_source_missing(self) -> None:
        self._source_missing = True

    @property
    def supported_features(self) -> CalendarEntityFeature:
        """Edit and delete existing events, but only on writable sources.

        Read-only subscriptions (shared Google calendars, holiday feeds) reject
        writes at the source, so don't offer the affordance at all.
        """
        if not self._editable():
            return CalendarEntityFeature(0)
        return (
            CalendarEntityFeature.UPDATE_EVENT | CalendarEntityFeature.DELETE_EVENT
        )

    def _source_calendar(self) -> dict:
        for sc in (self.coordinator.data or {}).get("source_calendars", []) or []:
            if str(sc.get("id")) == self._source_id:
                return sc
        return {}

    def _editable(self) -> bool:
        return bool(self._source_calendar().get("editable"))

    def _source_filter(self) -> str | None:
        return self._source_id

    def _source_key(self) -> str | None:
        return self._source_calendar().get("source_id")
