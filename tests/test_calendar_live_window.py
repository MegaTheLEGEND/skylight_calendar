"""Calendar views beyond the polled window are fetched live, merged, and never fail.

The calendar coordinator polls one frame-wide window (14 days back to 60 days
ahead). A HA calendar view outside it used to come back empty. Now the entity
asks the coordinator for the missing range: identical ranges inside one poll
interval are served from a short-lived cache, an API error degrades to the
polled events, and an auth failure is raised rather than hidden. The recorded
window only advances after a successful poll.

Run from the repository root: python -m unittest discover -s tests -v
"""
from __future__ import annotations

import ast
import asyncio
import dataclasses
import logging
import re
import time as _time_mod
import unittest
from datetime import UTC, date, datetime, timedelta, timezone
from datetime import time as dtime
from pathlib import Path
from types import MethodType
from types import SimpleNamespace as NS

ROOT = Path(__file__).resolve().parents[1] / "custom_components/skylight"
CAL = ROOT / "calendar.py"
COORD = ROOT / "coordinator.py"
MIDNIGHT = "T00:00:00.000-06:00"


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
    rrule: str | None = None


class HomeAssistantError(Exception):
    pass


class SkylightAuthError(Exception):
    pass


class SkylightAPIError(Exception):
    pass


class UpdateFailed(Exception):
    pass


def _parse_datetime(value):
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def _start_of_local_day(day):
    return datetime.combine(day, dtime.min)


def load():
    cal_tree = ast.parse(CAL.read_text(encoding="utf-8"))
    nodes = [n for n in cal_tree.body if isinstance(n, ast.FunctionDef)
             and n.name in {"_parse_wire_datetime", "_as_datetime", "_to_all_day", "_parse_events", "_unkeyed", "_rrule_body", "_parse_rrule", "_occurrences", "_day_matches", "_expand_event", "_next_occurrence"}]
    for cls in cal_tree.body:
        if isinstance(cls, ast.ClassDef) and cls.name == "_SkylightCalendarBase":
            nodes += [m for m in cls.body if isinstance(m, ast.AsyncFunctionDef)
                      and m.name in {"async_get_events", "_with_live_events"}]
    coord_tree = ast.parse(COORD.read_text(encoding="utf-8"))
    for cls in coord_tree.body:
        if isinstance(cls, ast.ClassDef) and cls.name == "SkylightCalendarCoordinator":
            nodes += [m for m in cls.body if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef))
                      and m.name in {"poll_window", "covers", "async_fetch_events", "_async_update_data",
                      "_prune_extra_windows", "_async_fetch_events_uncached"}]
    for node in cal_tree.body:
        if isinstance(node, ast.Assign) and any(isinstance(t_, ast.Name) and t_.id in {"_MAX_OCCURRENCES", "_WEEKDAYS", "_UNTIL_RE"} for t_ in node.targets):
            nodes.append(node)
    future = ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0)
    module = ast.fix_missing_locations(ast.Module(body=[future, *nodes], type_ignores=[]))
    scope = {
        "date": date, "datetime": datetime, "timedelta": timedelta, "time": _time_mod, "timezone": timezone,
        "re": re, "UTC": UTC, "_dc_replace": dataclasses.replace,
        "Mapping": dict, "Any": object, "HomeAssistant": object, "CalendarEvent": CalendarEvent,
        "HomeAssistantError": HomeAssistantError, "SkylightAuthError": SkylightAuthError,
        "SkylightAPIError": SkylightAPIError, "UpdateFailed": UpdateFailed, "CALENDAR_SCAN_INTERVAL": 300,
        "_LOGGER": logging.getLogger("offline"),
        "asyncio": asyncio,
        "dt_util": NS(parse_datetime=_parse_datetime, start_of_local_day=_start_of_local_day,
                      now=lambda: datetime(2030, 10, 11, 12, 0), as_local=lambda v: v),
    }
    exec(compile(module, str(CAL), "exec"), scope)
    return scope


def raw(*events):
    return {"data": [{"id": f"e{i}", "attributes": a} for i, a in enumerate(events)]}


def all_day(uid, start, end, summary):
    return CalendarEvent(start=date.fromisoformat(start), end=date.fromisoformat(end), summary=summary, uid=uid)


class FakeAPI:
    def __init__(self, live=None, error=None):
        self.live = live if live is not None else {}
        self.error = error
        self.calls = []

    async def get_calendar_events(self, frame_id, date_min, date_max, timezone="UTC"):
        self.calls.append((frame_id, date_min, date_max, timezone))
        if self.error is not None:
            raise self.error
        return self.live.get((date_min, date_max), {"data": []})

    async def get_source_calendars(self, frame_id):
        return {"data": [], "included": []}


class _FakeCoordinator:
    """Stand-in for SkylightCalendarCoordinator: the real methods are attached from the AST."""


class Rig:
    def __init__(self, api, window=(date(2030, 9, 27), date(2030, 12, 10))):
        self.scope = load()
        self.tasks = []
        coord = _FakeCoordinator()
        coord.api, coord.frame_id = api, "f1"
        coord.update_interval = timedelta(seconds=300)
        coord.hass = NS(config=NS(time_zone="America/Chicago"))
        coord._window, coord._extra_windows = window, {}
        coord._extra_window_failures, coord._inflight = {}, {}
        _FakeCoordinator.poll_window = self.scope["poll_window"]  # already a property object
        for name in ("covers", "async_fetch_events", "_async_update_data", "_prune_extra_windows",
                        "_async_fetch_events_uncached"):
            setattr(_FakeCoordinator, name, self.scope[name])

        async def refresh():
            return None

        coord.async_request_refresh = refresh
        self.coordinator = coord

    def entity(self, cached):
        def create_task(coro):  # plain def: records the request without running it
            self.tasks.append(coro)

        return NS(coordinator=self.coordinator, _source_filter=lambda: None, _source_key=lambda: None,
                  _all_events=lambda: list(cached), hass=NS(async_create_task=create_task),
                  async_get_events=None, _with_live_events=None)

    def bind(self, entity):
        entity.async_get_events = MethodType(self.scope["async_get_events"], entity)
        entity._with_live_events = MethodType(self.scope["_with_live_events"], entity)
        return entity


MAR = (date(2031, 3, 1), date(2031, 4, 1))  # far outside the poll window


class LiveWindowTests(unittest.TestCase):
    def test_view_inside_the_poll_window_never_calls_the_api(self):
        api = FakeAPI(); rig = Rig(api)
        ev = all_day("c1", "2030-10-11", "2030-10-12", "cached")
        out = asyncio.run(rig.bind(rig.entity([ev])).async_get_events(None, datetime(2030, 10, 11), datetime(2030, 10, 12)))
        self.assertEqual([e.summary for e in out], ["cached"])
        self.assertEqual(api.calls, [])

    def test_view_beyond_the_window_is_fetched_live_and_merged(self):
        api = FakeAPI(live={("2031-03-01", "2031-04-01"): raw(
            {"summary": "Far away", "all_day": True, "starts_at": "2031-03-15" + MIDNIGHT, "ends_at": "2031-03-16" + MIDNIGHT},
            {"summary": "Outside the ask", "all_day": True, "starts_at": "2031-04-20" + MIDNIGHT, "ends_at": "2031-04-21" + MIDNIGHT},
        )})
        rig = Rig(api)
        out = asyncio.run(rig.bind(rig.entity([])).async_get_events(None, datetime(2031, 3, 1), datetime(2031, 4, 1)))
        self.assertEqual(api.calls, [("f1", "2031-03-01", "2031-04-01", "America/Chicago")])
        self.assertEqual([(e.summary, e.start, e.end) for e in out], [("Far away", date(2031, 3, 15), date(2031, 3, 16))])

    def test_events_present_in_both_are_returned_once(self):
        api = FakeAPI(live={("2031-03-01", "2031-04-01"): raw(
            {"summary": "same", "all_day": True, "starts_at": "2031-03-15" + MIDNIGHT, "ends_at": "2031-03-16" + MIDNIGHT},
        )})
        # make the live record carry the cached event's uid
        api.live[("2031-03-01", "2031-04-01")]["data"][0]["id"] = "c1"
        rig = Rig(api)
        cached = [all_day("c1", "2031-03-15", "2031-03-16", "same")]
        out = asyncio.run(rig.bind(rig.entity(cached)).async_get_events(None, datetime(2031, 3, 1), datetime(2031, 4, 1)))
        self.assertEqual([e.uid for e in out], ["c1"])

    def test_api_error_degrades_to_the_polled_events(self):
        api = FakeAPI(error=SkylightAPIError("503")); rig = Rig(api)
        cached = [all_day("c1", "2031-03-15", "2031-03-16", "polled")]
        out = asyncio.run(rig.bind(rig.entity(cached)).async_get_events(None, datetime(2031, 3, 1), datetime(2031, 4, 1)))
        self.assertEqual([e.summary for e in out], ["polled"])
        self.assertEqual(rig.tasks, [])

    def test_auth_error_is_raised_and_a_refresh_is_requested(self):
        api = FakeAPI(error=SkylightAuthError("401")); rig = Rig(api)
        with self.assertRaises(HomeAssistantError):
            asyncio.run(rig.bind(rig.entity([all_day("c1", "2031-03-15", "2031-03-16", "polled")]))
                        .async_get_events(None, datetime(2031, 3, 1), datetime(2031, 4, 1)))
        self.assertEqual(len(rig.tasks), 1)

    def test_same_range_inside_one_poll_interval_is_fetched_once(self):
        api = FakeAPI(live={("2031-03-01", "2031-04-01"): raw()}); rig = Rig(api)
        e = rig.bind(rig.entity([]))
        for _ in range(3):
            asyncio.run(e.async_get_events(None, datetime(2031, 3, 1), datetime(2031, 4, 1)))
        self.assertEqual(len(api.calls), 1)
        self.assertEqual(rig.coordinator.covers(*MAR), False)
        self.assertEqual(rig.coordinator.poll_window, (date(2030, 9, 27), date(2030, 12, 10)))

    def test_no_successful_poll_yet_still_serves_a_view(self):
        api = FakeAPI(live={("2031-03-01", "2031-04-01"): raw()}); rig = Rig(api, window=None)
        self.assertFalse(rig.coordinator.covers(*MAR))
        asyncio.run(rig.bind(rig.entity([])).async_get_events(None, datetime(2031, 3, 1), datetime(2031, 4, 1)))
        self.assertEqual(len(api.calls), 1)


class PollWindowTests(unittest.TestCase):
    def test_window_advances_only_after_a_successful_poll(self):
        rig = Rig(FakeAPI(error=SkylightAPIError("boom")))
        with self.assertRaises(UpdateFailed):
            asyncio.run(rig.coordinator._async_update_data())
        self.assertEqual(rig.coordinator.poll_window, (date(2030, 9, 27), date(2030, 12, 10)))  # unchanged
        rig.coordinator.api = FakeAPI(live={("2030-09-27", "2030-12-10"): raw()})
        data = asyncio.run(rig.coordinator._async_update_data())
        self.assertIn("events", data)
        # dt_util.now() is stubbed to 2030-10-11 -> window is 09-27 .. 12-10, freshly recorded
        self.assertEqual(rig.coordinator.poll_window, (date(2030, 9, 27), date(2030, 12, 10)))
        self.assertTrue(rig.coordinator.covers(date(2030, 10, 1), date(2030, 11, 1)))
        self.assertFalse(rig.coordinator.covers(date(2030, 9, 1), date(2030, 10, 1)))
        self.assertFalse(rig.coordinator.covers(date(2030, 12, 1), date(2031, 1, 1)))


if __name__ == "__main__":
    unittest.main()
