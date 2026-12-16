"""Calendar entity: all-day events and date/datetime range handling.

Skylight marks all-day events with an explicit ``all_day`` flag and expresses
their bounds as midnights with an offset (``2026-12-20T00:00:00.000-06:00``) —
recorded from a live frame for both Google-synced and Skylight-native events.
The end is *exclusive* (the midnight after the last day), the same convention
Home Assistant uses. Parsing those as plain datetimes rendered every birthday,
bill and anniversary as a midnight-to-midnight *timed* block. The entity also
has to mix ``date`` and ``datetime`` events in one comparison without a
TypeError.

Run from the repository root: python -m unittest discover -s tests -v
"""
from __future__ import annotations

import ast
import dataclasses
import unittest
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace as NS

SOURCE = Path(__file__).resolve().parents[1] / "custom_components/skylight/calendar.py"


@dataclasses.dataclass
class CalendarEvent:
    """Stand-in for homeassistant.components.calendar.CalendarEvent (a dataclass there too)."""

    start: object
    end: object
    summary: str
    description: str | None = None
    location: str | None = None
    uid: str | None = None
    recurrence_id: str | None = None


def _parse_datetime(value: str):
    """Mirror dt_util.parse_datetime: aware ISO datetimes only, else None."""
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def _start_of_local_day(day: date) -> datetime:
    return datetime.combine(day, time.min)


NOW = datetime(2030, 10, 11, 12, 0, 0)  # naive on purpose: same clock as the stubs above


def load_calendar_nodes():
    """Compile the parsing helpers and the two read methods without Home Assistant."""
    tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
    wanted_functions = {"_parse_wire_datetime", "_as_datetime", "_to_all_day", "_parse_events"}
    wanted_methods = {"event", "async_get_events"}
    nodes = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in wanted_functions:
            nodes.append(node)
        elif isinstance(node, ast.ClassDef) and node.name == "_SkylightCalendarBase":
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name in wanted_methods:
                    item.decorator_list = []  # call them as plain functions on a fake self
                    nodes.append(item)
    future = ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0)
    module = ast.fix_missing_locations(ast.Module(body=[future, *nodes], type_ignores=[]))
    scope = {
        "date": date, "datetime": datetime, "timedelta": timedelta, "time": time,
        "Mapping": dict, "Any": object, "HomeAssistant": object,
        "CalendarEvent": CalendarEvent, "timezone": timezone,
        "dt_util": NS(parse_datetime=_parse_datetime, start_of_local_day=_start_of_local_day, now=lambda: NOW, as_local=lambda v: v),
    }
    exec(compile(module, str(SOURCE), "exec"), scope)
    return scope


def feed(*events):
    return {"data": [{"id": f"e{i}", "attributes": attrs} for i, attrs in enumerate(events)]}


# Wire shapes recorded from a live frame (frame timezone America/Chicago).
MIDNIGHT = "T00:00:00.000-06:00"


class ParseTests(unittest.TestCase):
    def setUp(self):
        self.scope = load_calendar_nodes()
        self.parse = self.scope["_parse_events"]

    def test_all_day_midnight_timestamps_become_dates(self):
        # A one-day native event exactly as the API returns it.
        [ev] = self.parse(feed({"summary": "Anniversary", "all_day": True,
                                "starts_at": "2026-12-20" + MIDNIGHT, "ends_at": "2026-12-21" + MIDNIGHT}))
        self.assertEqual((ev.start, ev.end), (date(2026, 12, 20), date(2026, 12, 21)))
        self.assertEqual(ev.uid, "e0")

    def test_multi_day_all_day_end_is_exclusive_and_not_extended(self):
        # Advent: Dec 1-24 on the frame; the API's end is Dec 25 midnight.
        [ev] = self.parse(feed({"summary": "Advent 2026", "all_day": True,
                                "starts_at": "2026-12-01" + MIDNIGHT, "ends_at": "2026-12-25" + MIDNIGHT}))
        self.assertEqual((ev.start, ev.end), (date(2026, 12, 1), date(2026, 12, 25)))

    def test_zero_length_all_day_shows_one_day(self):
        # The API accepts ends_at == starts_at; render it on its single day.
        [ev] = self.parse(feed({"all_day": True, "starts_at": "2026-12-22" + MIDNIGHT, "ends_at": "2026-12-22" + MIDNIGHT}))
        self.assertEqual((ev.start, ev.end), (date(2026, 12, 22), date(2026, 12, 23)))

    def test_bare_dates_are_all_day_and_exclusive(self):
        # Some feeds carry bare dates; same exclusive convention.
        [a] = self.parse(feed({"all_day": True, "starts_at": "2026-12-01", "ends_at": "2026-12-02"}))
        self.assertEqual((a.start, a.end), (date(2026, 12, 1), date(2026, 12, 2)))
        [b] = self.parse(feed({"starts_at": "2026-12-01", "ends_at": "2026-12-01"}))  # no flag at all
        self.assertEqual((b.start, b.end), (date(2026, 12, 1), date(2026, 12, 2)))

    def test_timed_events_are_untouched(self):
        [ev] = self.parse(feed({"all_day": False, "starts_at": "2026-12-10T15:00:00.000-06:00", "ends_at": "2026-12-10T16:00:00.000-06:00"}))
        six = timezone(timedelta(hours=-6))
        self.assertEqual((ev.start, ev.end), (datetime(2026, 12, 10, 15, 0, tzinfo=six), datetime(2026, 12, 10, 16, 0, tzinfo=six)))

    def test_multi_day_timed_event_stays_timed(self):
        # "Broken Bow Girls Trip": spans days, all_day false — must stay a datetime pair.
        [ev] = self.parse(feed({"all_day": False, "starts_at": "2027-01-22T19:30:00.000-06:00", "ends_at": "2027-01-24T20:30:00.000-06:00"}))
        self.assertIsInstance(ev.start, datetime)
        self.assertIsInstance(ev.end, datetime)

    def test_midnight_values_without_the_flag_stay_timed(self):
        # Only all_day (or a bare date) makes an event all-day — never the clock value.
        [ev] = self.parse(feed({"all_day": False, "starts_at": "2026-12-20" + MIDNIGHT, "ends_at": "2026-12-21" + MIDNIGHT}))
        self.assertIsInstance(ev.start, datetime)

    def test_unparsable_and_naive_values_are_skipped(self):
        out = self.parse(feed(
            {"all_day": True, "starts_at": "not-a-date", "ends_at": "2026-12-12"},
            {"all_day": False, "starts_at": "2026-12-10T09:00:00", "ends_at": "2026-12-10T10:00:00"},  # no offset
            {"starts_at": None, "ends_at": "2026-12-12"},
        ))
        self.assertEqual(out, [])

    def test_source_filtering_still_applies(self):
        raw = {"data": [
            {"id": 1, "attributes": {"all_day": True, "starts_at": "2026-12-01", "ends_at": "2026-12-02"},
             "relationships": {"source_calendar": {"data": {"id": "9001"}}}},
            {"id": 2, "attributes": {"all_day": True, "starts_at": "2026-12-01", "ends_at": "2026-12-02", "calendar_id": "https://x/cal"},
             "relationships": {}},
            {"id": 3, "attributes": {"all_day": True, "starts_at": "2026-12-01", "ends_at": "2026-12-02"}},
        ]}
        self.assertEqual([e.uid for e in self.parse(raw)], ["1", "2", "3"])
        self.assertEqual([e.uid for e in self.parse(raw, source_id="9001")], ["1"])
        self.assertEqual([e.uid for e in self.parse(raw, source_id="zzz", source_key="https://x/cal")], ["2"])

    def test_wire_parser(self):
        f = self.scope["_parse_wire_datetime"]
        self.assertEqual(f("2026-12-20"), date(2026, 12, 20))
        self.assertIsInstance(f("2026-12-20T00:00:00.000-06:00"), datetime)
        with self.assertRaises(ValueError):
            f("nope-nope-no")


class RangeTests(unittest.TestCase):
    def setUp(self):
        self.scope = load_calendar_nodes()

    def entity(self, events):
        # Views inside the poll window take the cached path; see test_calendar_live_window.
        return NS(_all_events=lambda: events, coordinator=NS(covers=lambda start, end: True))

    def test_get_events_includes_all_day_events(self):
        ev = CalendarEvent(start=date(2030, 10, 11), end=date(2030, 10, 12), summary="all day")
        out = asyncio_run(self.scope["async_get_events"](
            self.entity([ev]), None, datetime(2030, 10, 11), datetime(2030, 10, 12)))
        self.assertEqual(out, [ev])
        # A window that ends where the all-day event begins does not include it.
        out = asyncio_run(self.scope["async_get_events"](
            self.entity([ev]), None, datetime(2030, 10, 10), datetime(2030, 10, 11)))
        self.assertEqual(out, [])

    def test_get_events_is_strict_overlap_with_mixed_types(self):
        all_day = CalendarEvent(start=date(2030, 10, 11), end=date(2030, 10, 12), summary="all day")
        before = CalendarEvent(start=datetime(2030, 10, 10, 8), end=datetime(2030, 10, 11), summary="ends at window start")
        after = CalendarEvent(start=datetime(2030, 10, 12), end=datetime(2030, 10, 12, 1), summary="starts at window end")
        inside = CalendarEvent(start=datetime(2030, 10, 11, 9), end=datetime(2030, 10, 11, 10), summary="inside")
        out = asyncio_run(self.scope["async_get_events"](
            self.entity([before, all_day, after, inside]), None, datetime(2030, 10, 11), datetime(2030, 10, 12)))
        self.assertEqual([e.summary for e in out], ["all day", "inside"])

    def test_event_prefers_running_then_earliest_upcoming(self):
        running = CalendarEvent(start=datetime(2030, 10, 11, 9), end=datetime(2030, 10, 11, 23), summary="running")
        all_day = CalendarEvent(start=date(2030, 10, 10), end=date(2030, 10, 12), summary="all day, still running")
        later = CalendarEvent(start=datetime(2030, 10, 11, 15), end=datetime(2030, 10, 11, 16), summary="later today")
        self.assertEqual(self.scope["event"](self.entity([later, running, all_day])).summary, "all day, still running")
        self.assertEqual(self.scope["event"](self.entity([later])).summary, "later today")
        self.assertIsNone(self.scope["event"](self.entity([])))

    def test_event_ignores_rows_that_already_ended(self):
        # review round 5: the end>now filter was unpinned — no fixture had a past row
        over = CalendarEvent(start=datetime(2030, 10, 10, 9), end=datetime(2030, 10, 10, 10), summary="already over")
        later = CalendarEvent(start=datetime(2030, 10, 11, 15), end=datetime(2030, 10, 11, 16), summary="later today")
        self.assertEqual(self.scope["event"](self.entity([over, later])).summary, "later today")
        self.assertIsNone(self.scope["event"](self.entity([over])))


def asyncio_run(coro):
    import asyncio
    return asyncio.run(coro)


if __name__ == "__main__":
    unittest.main()



class RecurringRowTests(unittest.TestCase):
    """A row of a repeating event is marked with a recurrence_id so HA's calendar asks which
    events to change (L9). The wire marks such rows with recurring/rrule; the uid stays the
    composite occurrence id, which is what Skylight addresses (and writes series-wide)."""

    def parse(self, attrs):
        scope = load_calendar_nodes()
        rows = scope["_parse_events"]({"data": [{"id": attrs.pop("id", "12345-1797951600"), "attributes": dict({"summary": "REPRO", "starts_at": "2030-10-11T09:00:00-05:00", "ends_at": "2030-10-11T09:15:00-05:00"}, **attrs)}]})
        return rows[0]

    def test_a_recurring_row_carries_a_recurrence_id_equal_to_its_uid(self):
        for marks in ({"recurring": True}, {"rrule": ["RRULE:FREQ=WEEKLY"]}, {"recurring": True, "rrule": ["RRULE:FREQ=WEEKLY;BYDAY=MO"]}):
            ev = self.parse(dict(marks))
            self.assertEqual(ev.recurrence_id, "12345-1797951600", marks)
            self.assertEqual(ev.uid, "12345-1797951600")

    def test_a_plain_row_has_no_recurrence_id(self):
        ev = self.parse({})
        self.assertIsNone(ev.recurrence_id)

    def test_recurring_false_with_a_rule_is_still_marked(self):
        # defensive: the rule is the stronger signal
        ev = self.parse({"recurring": False, "rrule": ["RRULE:FREQ=DAILY"]})
        self.assertEqual(ev.recurrence_id, "12345-1797951600")
