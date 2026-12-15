"""Calendar entities: one aggregate 'All' + one per source_calendar."""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping
from dataclasses import replace as _dc_replace
from datetime import UTC, date, datetime, time, timedelta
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

from .api import SkylightAPIError, SkylightAuthError
from .const import DOMAIN
from .coordinator import SkylightCalendarCoordinator
from .errors import raise_write_error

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


# ── Repeating events ──────────────────────────────────────────────────
#
# Skylight returns a repeating event as ONE row per range — its first
# occurrence inside the requested range, plus the rule — and never expands
# it. Without the expansion below a weekly event shows once in a 74-day poll
# window. The occurrences are generated here, from the rule, for the view
# that asks. Bounded so a daily series cannot dominate a wide view.

_MAX_OCCURRENCES = 366
_WEEKDAYS = {"MO": 0, "TU": 1, "WE": 2, "TH": 3, "FR": 4, "SA": 5, "SU": 6}
_UNTIL_RE = re.compile(r"^(\d{8})(?:T(\d{6})(Z)?)?$")


def _rrule_body(attrs: Mapping[str, Any]) -> str | None:
    """The rule of a repeating event the way HA wants it: the bare RRULE body."""
    if not attrs.get("recurring"):
        return None
    lines = attrs.get("rrule")
    if isinstance(lines, str):
        lines = [lines]
    if not isinstance(lines, list):
        return None
    for line in lines:
        if not isinstance(line, str):
            continue
        body = line.strip()
        if body[:6].upper() == "RRULE:":
            body = body[6:]
        if body:
            return body
    return None


def _parse_rrule(rule: str | None) -> dict[str, Any] | None:
    """The RRULE subset Skylight's own UI produces, or None for anything else.

    Supported: FREQ DAILY/WEEKLY/MONTHLY/YEARLY, INTERVAL, weekly BYDAY,
    UNTIL (date or UTC datetime), WKST. UNTIL is inclusive. On an all-day
    series a datetime UNTIL is read as its own calendar date (a date encoded
    as midnight, whatever the zone); on a timed series an aware UNTIL is
    compared in the series' zone and a naive one as HA-local wall time
    (RFC 5545 requires UTC there, so a naive value is a generator's
    shorthand). Everything else — COUNT, BYMONTHDAY,
    ordinal weekdays, other frequencies — returns None, and the master row is
    shown unexpanded rather than on wrong days. COUNT is refused on purpose:
    the row is anchored at its first occurrence inside the polled range, not
    at the series' first, so a count cannot be honoured. A monthly series on
    the 31st skips the months that have no 31st.
    """
    if not isinstance(rule, str):
        return None
    parts: dict[str, str] = {}
    for kv in rule.strip().upper().split(";"):
        if not kv:
            continue
        key, sep, value = kv.partition("=")
        if not sep or not key:
            return None
        parts[key] = value
    freq = parts.get("FREQ")
    if freq not in {"DAILY", "WEEKLY", "MONTHLY", "YEARLY"}:
        return None
    if set(parts) - {"FREQ", "INTERVAL", "BYDAY", "UNTIL", "WKST"}:
        return None
    try:
        interval = int(parts.get("INTERVAL") or 1)
    except ValueError:
        return None
    if interval < 1:
        return None
    byday = [d for d in parts.get("BYDAY", "").split(",") if d]
    if byday and (freq != "WEEKLY" or any(d not in _WEEKDAYS for d in byday)):
        return None
    until: date | datetime | None = None
    if "UNTIL" in parts:
        m = _UNTIL_RE.fullmatch(parts["UNTIL"])
        if not m:
            return None
        try:
            day = date(int(m[1][:4]), int(m[1][4:6]), int(m[1][6:]))
        except ValueError:
            return None
        if m[2]:
            clock = time(int(m[2][:2]), int(m[2][2:4]), int(m[2][4:6]))
            until = datetime.combine(day, clock, tzinfo=UTC if m[3] else None)
        else:
            until = day
    return {
        "freq": freq,
        "interval": interval,
        "byday": byday,
        "until": until,
        "wkst": _WEEKDAYS.get(parts.get("WKST", "MO"), 0),
    }


def _day_matches(
    day: date, anchor: date, rule: Mapping[str, Any], weekdays: list[int]
) -> bool:
    freq, interval = rule["freq"], rule["interval"]
    if freq == "DAILY":
        return (day - anchor).days % interval == 0
    if freq == "WEEKLY":
        if weekdays and day.weekday() not in weekdays:
            return False
        week_start = anchor - timedelta(days=(anchor.weekday() - rule["wkst"]) % 7)
        return ((day - week_start).days // 7) % interval == 0
    if freq == "MONTHLY":
        months = (day.year - anchor.year) * 12 + (day.month - anchor.month)
        return day.day == anchor.day and months % interval == 0
    return (
        day.month == anchor.month
        and day.day == anchor.day
        and (day.year - anchor.year) % interval == 0
    )


def _occurrences(
    anchor_start: date | datetime,
    anchor_end: date | datetime,
    rule: Mapping[str, Any],
    window_end: date | datetime,
    not_before: date | datetime | None = None,
):
    """Yield ``(start, end)`` per occurrence from the anchor, starting before ``window_end``.

    The anchor is an occurrence itself; ``window_end`` is exclusive (an
    occurrence starting exactly there — an all-day one on a bare-date
    ``window_end`` included — is not produced). The local wall clock is
    stepped a day at a time and the tzinfo re-attached, so a series keeps its
    wall time across DST changes; the duration is preserved. Occurrences
    ending at or before ``not_before`` are skipped without counting against
    the cap, so a long-running daily series still fills a view far ahead of
    its anchor.
    """
    all_day = not isinstance(anchor_start, datetime)
    if all_day:
        wall, end_wall, tz = anchor_start, anchor_end, None
    else:
        local = dt_util.as_local(anchor_start)
        tz = local.tzinfo
        wall, end_wall = local.replace(tzinfo=None), dt_util.as_local(anchor_end).replace(tzinfo=None)
    duration = end_wall - wall
    # RFC 5545: WEEKLY without BYDAY repeats on the anchor's own weekday.
    weekdays = [_WEEKDAYS[d] for d in rule["byday"]] or (
        [wall.weekday()] if rule["freq"] == "WEEKLY" else []
    )
    until = rule["until"]
    until_wall: date | datetime | None = None
    if isinstance(until, datetime):
        if all_day:
            # Real generators (Outlook) write ...T000000Z for all-day events:
            # a date encoded as midnight. Take its own calendar date — moving
            # it into the host's zone first would shift it a day west of UTC.
            until_wall = until.date()
        else:
            until_wall = (until.astimezone(tz) if tz and until.tzinfo else until).replace(tzinfo=None) if until.tzinfo else until
    elif until is not None:
        # A bare-date UNTIL covers its whole day.
        until_wall = until if all_day else datetime.combine(until, time.max)
    window_end_dt = _as_datetime(window_end)
    not_before_dt = None if not_before is None else _as_datetime(not_before)
    produced = 0
    day = wall
    while produced < _MAX_OCCURRENCES:
        start = day if all_day else day.replace(tzinfo=tz)
        # Starting exactly at the view end is outside a strict-overlap view.
        if _as_datetime(start) >= window_end_dt:
            break
        if until_wall is not None and day > until_wall:
            break
        if _day_matches(day, wall, rule, weekdays):
            end = day + duration if all_day else (day + duration).replace(tzinfo=tz)
            if not_before_dt is not None and _as_datetime(end) <= not_before_dt:
                day += timedelta(days=1)
                continue
            yield start, end
            produced += 1
        day += timedelta(days=1)


def _expand_event(
    ev: CalendarEvent, rule: Mapping[str, Any], view_start: datetime, view_end: datetime
) -> list[CalendarEvent]:
    """Occurrences of a repeating event that overlap the view, earliest first.

    The anchor row keeps ``recurrence_id`` None — HA reads that as "the
    series" — and every later occurrence carries its own start as
    ``recurrence_id``, so HA can tell the two apart when the user edits one.
    """
    out: list[CalendarEvent] = []
    for start, end in _occurrences(ev.start, ev.end, rule, view_end, not_before=view_start):
        if _as_datetime(end) <= _as_datetime(view_start):
            continue
        if (start, end) == (ev.start, ev.end):
            # The anchor row itself (found by value: occurrences before the
            # view are skipped, so position says nothing).
            out.append(ev)
        else:
            out.append(_dc_replace(ev, start=start, end=end, recurrence_id=start.isoformat()))
        if len(out) >= _MAX_OCCURRENCES:
            break
    return out


def _next_occurrence(ev: CalendarEvent, rule: Mapping[str, Any], now: datetime) -> CalendarEvent | None:
    """The occurrence of a repeating event that is running or next."""
    horizon = _as_datetime(now) + timedelta(days=_MAX_OCCURRENCES)
    for start, end in _occurrences(ev.start, ev.end, rule, horizon, not_before=now):
        if _as_datetime(end) > _as_datetime(now):
            if (start, end) == (ev.start, ev.end):
                return ev
            return _dc_replace(ev, start=start, end=end, recurrence_id=start.isoformat())
    return None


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
        events.append(
            CalendarEvent(
                start=start,
                end=end,
                summary=attrs.get("summary") or "Skylight Event",
                description=attrs.get("description") or "",
                location=attrs.get("location") or "",
                # uid is what HA hands back on update/delete, so it has to be the
                # id Skylight addresses the event by.
                uid=str(ev.get("id")) if ev.get("id") is not None else None,
                # The rule of a repeating event, as a bare RRULE body (HA's form).
                rrule=_rrule_body(attrs),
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
        # ends in the future, so sorting by start puts it first. A repeating
        # event counts at its next occurrence, not at its anchor.
        upcoming: list[CalendarEvent] = []
        for e in self._all_events():
            rule = _parse_rrule(e.rrule) if e.rrule else None
            nxt = _next_occurrence(e, rule, now) if rule else (e if _as_datetime(e.end) > now else None)
            if nxt is not None:
                upcoming.append(nxt)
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
        # Repeating events fill the view from their rule; everything else is
        # already one row per event.
        expanded: list[CalendarEvent] = []
        for ev in events:
            rule = _parse_rrule(ev.rrule) if ev.rrule else None
            expanded.extend(_expand_event(ev, rule, start_date, end_date) if rule else [ev])
        events = expanded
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
        _recurrence_policy(recurrence_id, recurrence_range)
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
        _recurrence_policy(recurrence_id, recurrence_range)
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
        getattr(ev, "rrule", None) or "",
    )


def _recurrence_policy(
    recurrence_id: str | None, recurrence_range: str | None
) -> None:
    """What HA may do to a repeating event, given how Skylight stores one.

    Skylight keeps a repeating event as a single series with no per-occurrence
    exceptions, so every write is series-wide. "All events" is exactly that
    and is allowed; "this event only" and "this and following" are refused
    rather than silently changing every occurrence. An edit HA does not mark
    as recurring (the series row, or a client without recurrence support)
    keeps the series-wide behaviour it always had.
    """
    if recurrence_range == "ALL":
        return
    if recurrence_range == "THISANDFUTURE":
        raise HomeAssistantError(
            "Skylight can only change the whole series of a repeating event, "
            "not this and following occurrences."
        )
    if recurrence_range:
        raise HomeAssistantError(f"Unknown recurrence range: {recurrence_range}")
    if recurrence_id:
        raise HomeAssistantError(
            "Skylight stores a repeating event as a single series: changing "
            "one occurrence would change every occurrence. Choose 'All "
            "events' to change the series, or delete and recreate it."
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
