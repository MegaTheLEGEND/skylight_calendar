"""F6 — repeating events: client-side occurrence expansion and an explicit write policy.

Skylight returns a repeating event as ONE row per range: the first occurrence
inside the requested range, plus the rule (``rrule``). Without expansion the
calendar shows a weekly event once in a 74-day poll window. The real module
is loaded by AST with stub Home Assistant pieces, like the other calendar tests.
"""
from __future__ import annotations

import ast
import asyncio
import re
import unittest
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace as NS
from zoneinfo import ZoneInfo

PKG = Path(__file__).resolve().parents[1] / "custom_components/skylight"
CHICAGO = ZoneInfo("America/Chicago")


@dataclass
class CalendarEvent:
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


def _parse_datetime(value):
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def _start_of_local_day(day):
    # HA's start_of_local_day is aware; so is dt_util.now()
    return datetime.combine(day, time.min, tzinfo=CHICAGO)


def load():
    tree = ast.parse((PKG / "calendar.py").read_text(encoding="utf-8"))
    names = {"_parse_rrule", "_occurrences", "_day_matches", "_expand_event", "_next_occurrence", "_rrule_body", "_parse_wire_datetime",
             "_as_datetime", "_to_all_day", "_parse_events", "_recurrence_policy", "_to_skylight_fields", "_wire_datetime", "_localize"}
    nodes = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in names]
    nodes += [n for n in tree.body if isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and t.id in {"_MAX_OCCURRENCES", "_WEEKDAYS", "_UNTIL_RE"} for t in n.targets)]
    for cls in tree.body:
        if isinstance(cls, ast.ClassDef) and cls.name == "_SkylightCalendarBase":
            nodes += [m for m in cls.body if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef)) and m.name in {"async_get_events", "async_update_event", "async_delete_event", "_with_live_events"}]
            prop = next(m for m in cls.body if isinstance(m, ast.FunctionDef) and m.name == "event")
            nodes.append(prop)
    future = ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0)
    scope = {
        "date": date, "datetime": datetime, "timedelta": timedelta, "time": time, "timezone": timezone, "UTC": UTC, "re": re, "Mapping": dict, "Any": object, "CalendarEvent": CalendarEvent,
        "HomeAssistantError": HomeAssistantError, "SkylightAuthError": SkylightAuthError, "SkylightAPIError": SkylightAPIError,
        "_LOGGER": __import__("logging").getLogger("offline"), "_unkeyed": lambda ev: (ev.start, ev.end, ev.summary), "_dc_replace": replace,
        "raise_write_error": lambda err, **kw: (_ for _ in ()).throw(err),
        "dt_util": NS(parse_datetime=_parse_datetime, start_of_local_day=_start_of_local_day, now=lambda: datetime(2027, 1, 20, 12, 0, tzinfo=CHICAGO), as_local=lambda v: v),
    }
    exec(compile(ast.fix_missing_locations(ast.Module(body=[future, *nodes], type_ignores=[])), str(PKG / "calendar.py"), "exec"), scope)  # noqa: S102
    return scope


def weekly(anchor_day="2027-01-18", **extra):
    """A Skylight master row: a Monday weekly series anchored at its first in-range occurrence."""
    attrs = {"starts_at": f"{anchor_day}T08:30:00.000-06:00", "ends_at": f"{anchor_day}T09:00:00.000-06:00", "summary": "Swim", "recurring": True, "rrule": ["RRULE:FREQ=WEEKLY;BYDAY=MO"]}
    attrs.update(extra)
    return {"id": "900", "attributes": attrs}


def entity(scope, events):
    ent = NS(coordinator=NS(data={"events": {"data": []}}, covers=lambda a, b: True), _source_filter=lambda: None, _source_key=lambda: None,
             _all_events=lambda: list(events), hass=NS(async_create_task=lambda t: None), _frame_id="111")
    ent.async_get_events = scope["async_get_events"].__get__(ent)
    # the real `event` is a property; evaluate it for this stub instance
    ent.event = scope["event"].fget(ent)
    return ent


class RuleParsingTests(unittest.TestCase):
    def setUp(self):
        self.scope = load()
        self.parse = self.scope["_parse_rrule"]

    def test_supported_rules(self):
        self.assertEqual(self.parse("FREQ=WEEKLY;BYDAY=MO,WE")["byday"], ["MO", "WE"])
        self.assertEqual(self.parse("FREQ=WEEKLY;WKST=SU;UNTIL=20270529T045959Z;INTERVAL=1;BYDAY=MO,TU,WE,TH,FR")["interval"], 1)
        self.assertEqual(self.parse("FREQ=DAILY;INTERVAL=3")["freq"], "DAILY")
        self.assertEqual(self.parse("FREQ=MONTHLY;WKST=SU")["freq"], "MONTHLY")
        self.assertEqual(self.parse("FREQ=YEARLY")["freq"], "YEARLY")

    def test_unsupported_rules_are_none_never_an_exception(self):
        for rule in ("FREQ=HOURLY", "FREQ=WEEKLY;COUNT=10", "FREQ=MONTHLY;BYMONTHDAY=13", "FREQ=MONTHLY;BYDAY=2TU", "FREQ=WEEKLY;BYDAY=XX", "FREQ=WEEKLY;INTERVAL=0", "", "garbage", "FREQ=WEEKLY;UNTIL=nonsense"):
            with self.subTest(rule=rule):
                self.assertIsNone(self.parse(rule))
        self.assertIsNone(self.parse(None))

    def test_until_forms(self):
        self.assertEqual(self.parse("FREQ=WEEKLY;UNTIL=20270529")["until"], date(2027, 5, 29))
        self.assertEqual(self.parse("FREQ=WEEKLY;UNTIL=20270529T045959Z")["until"], datetime(2027, 5, 29, 4, 59, 59, tzinfo=UTC))


class OccurrenceTests(unittest.TestCase):
    def setUp(self):
        self.scope = load()
        self.occ = lambda *a: list(self.scope["_occurrences"](*a))

    def test_weekly_by_day_within_the_window(self):
        rule = self.scope["_parse_rrule"]("FREQ=WEEKLY;BYDAY=MO,WE")
        anchor = datetime(2027, 1, 18, 8, 30, tzinfo=CHICAGO)
        got = [s for s, _ in self.occ(anchor, anchor + timedelta(minutes=30), rule, datetime(2027, 2, 1, tzinfo=CHICAGO))]
        self.assertEqual([s.strftime("%a %Y-%m-%d") for s in got], ["Mon 2027-01-18", "Wed 2027-01-20", "Mon 2027-01-25", "Wed 2027-01-27"])

    def test_interval_two_weeks(self):
        rule = self.scope["_parse_rrule"]("FREQ=WEEKLY;WKST=SU;INTERVAL=2;BYDAY=TU")
        anchor = datetime(2027, 1, 19, 8, 30, tzinfo=CHICAGO)  # a Tuesday
        got = [s for s, _ in self.occ(anchor, anchor + timedelta(minutes=30), rule, datetime(2027, 3, 1, tzinfo=CHICAGO))]
        self.assertEqual(len(got), 3, got)

    def test_until_stops_the_series(self):
        rule = self.scope["_parse_rrule"]("FREQ=WEEKLY;BYDAY=MO;UNTIL=20270201")
        anchor = datetime(2027, 1, 18, 8, 30, tzinfo=CHICAGO)
        got = [s for s, _ in self.occ(anchor, anchor + timedelta(minutes=30), rule, datetime(2027, 3, 1, tzinfo=CHICAGO))]
        # UNTIL is inclusive: a bare date covers that whole day (Feb 1 is a Monday)
        self.assertEqual([s.day for s in got], [18, 25, 1])

    def test_daily_monthly_yearly(self):
        anchor = datetime(2027, 1, 18, 8, 30, tzinfo=CHICAGO)
        daily = self.scope["_parse_rrule"]("FREQ=DAILY;INTERVAL=3")
        self.assertEqual(len(self.occ(anchor, anchor, daily, datetime(2027, 1, 28, tzinfo=CHICAGO))), 4)
        monthly = self.scope["_parse_rrule"]("FREQ=MONTHLY;WKST=SU")
        self.assertEqual([s.strftime("%m-%d") for s, _ in self.occ(anchor, anchor, monthly, datetime(2027, 4, 1, tzinfo=CHICAGO))], ["01-18", "02-18", "03-18"])
        yearly = self.scope["_parse_rrule"]("FREQ=YEARLY")
        self.assertEqual(len(self.occ(anchor, anchor, yearly, datetime(2030, 1, 1, tzinfo=CHICAGO))), 3)

    def test_wall_time_survives_dst(self):
        rule = self.scope["_parse_rrule"]("FREQ=DAILY")
        anchor = datetime(2027, 3, 13, 8, 30, tzinfo=CHICAGO)  # before the 2027-03-14 DST change
        got = [s for s, _ in self.occ(anchor, anchor, rule, datetime(2027, 3, 17, tzinfo=CHICAGO))]
        self.assertEqual([s.strftime("%m-%d %H:%M %Z") for s in got], ["03-13 08:30 CST", "03-14 08:30 CDT", "03-15 08:30 CDT", "03-16 08:30 CDT"])

    def test_all_day_dates(self):
        rule = self.scope["_parse_rrule"]("FREQ=WEEKLY;BYDAY=SA")
        got = self.occ(date(2027, 1, 16), date(2027, 1, 17), rule, datetime(2027, 2, 1, tzinfo=CHICAGO))
        self.assertEqual([(s, e) for s, e in got], [(date(2027, 1, 16), date(2027, 1, 17)), (date(2027, 1, 23), date(2027, 1, 24)), (date(2027, 1, 30), date(2027, 1, 31))])

    def test_bounded_by_the_occurrence_cap(self):
        rule = self.scope["_parse_rrule"]("FREQ=DAILY")
        anchor = datetime(2027, 1, 1, 8, 0, tzinfo=CHICAGO)
        got = list(self.occ(anchor, anchor, rule, datetime(2035, 1, 1, tzinfo=CHICAGO)))
        self.assertEqual(len(got), self.scope["_MAX_OCCURRENCES"])


class ParseTests(unittest.TestCase):
    def test_recurring_rows_carry_the_bare_rule(self):
        scope = load()
        rows = {"data": [weekly(), {"id": "1", "attributes": {"starts_at": "2027-01-18T08:30:00.000-06:00", "ends_at": "2027-01-18T09:00:00.000-06:00", "summary": "Once", "recurring": False, "rrule": ["RRULE:FREQ=DAILY"]}}]}
        evs = scope["_parse_events"](rows)
        self.assertEqual([e.rrule for e in evs], ["FREQ=WEEKLY;BYDAY=MO", None])


class ViewTests(unittest.TestCase):
    def setUp(self):
        self.scope = load()

    def view(self, events, start, end):
        ent = entity(self.scope, events)
        return asyncio.run(ent.async_get_events(None, start, end))

    def master(self, row):
        return self.scope["_parse_events"]({"data": [row]})[0]

    def test_a_weekly_series_fills_the_view(self):
        master = self.master(weekly("2027-01-04"))  # anchored two Mondays before the view
        out = self.view([master], datetime(2027, 1, 18, tzinfo=CHICAGO), datetime(2027, 2, 8, tzinfo=CHICAGO))
        self.assertEqual([e.start.strftime("%m-%d") for e in out], ["01-18", "01-25", "02-01"])
        self.assertTrue(all(e.rrule == "FREQ=WEEKLY;BYDAY=MO" for e in out))
        self.assertTrue(all(e.recurrence_id for e in out))  # every visible row is an occurrence

    def test_the_anchor_row_keeps_recurrence_id_none_when_it_is_in_view(self):
        master = self.master(weekly("2027-01-18"))
        out = self.view([master], datetime(2027, 1, 18, tzinfo=CHICAGO), datetime(2027, 2, 8, tzinfo=CHICAGO))
        self.assertIsNone(out[0].recurrence_id)
        self.assertIsNotNone(out[1].recurrence_id)

    def test_an_unsupported_rule_leaves_the_master_row(self):
        master = self.master(weekly("2027-01-18", rrule=["RRULE:FREQ=WEEKLY;COUNT=10"]))
        out = self.view([master], datetime(2027, 1, 18, tzinfo=CHICAGO), datetime(2027, 2, 8, tzinfo=CHICAGO))
        self.assertEqual(len(out), 1)

    def test_non_recurring_events_are_untouched(self):
        once = self.master({"id": "1", "attributes": {"starts_at": "2027-01-20T08:30:00.000-06:00", "ends_at": "2027-01-20T09:00:00.000-06:00", "summary": "Once"}})
        out = self.view([once], datetime(2027, 1, 18, tzinfo=CHICAGO), datetime(2027, 2, 8, tzinfo=CHICAGO))
        self.assertEqual(len(out), 1)
        self.assertIsNone(out[0].recurrence_id)

    def test_next_event_is_the_next_occurrence(self):
        master = self.master(weekly("2027-01-04"))  # "now" in the stub is Wed 2027-01-20 12:00
        ent = entity(self.scope, [master])
        self.assertEqual(ent.event.start.strftime("%m-%d"), "01-25")

    def test_all_day_series(self):
        master = CalendarEvent(start=date(2027, 1, 16), end=date(2027, 1, 17), summary="Bin day", uid="5", rrule="FREQ=WEEKLY;BYDAY=SA")
        out = self.view([master], datetime(2027, 1, 18, tzinfo=CHICAGO), datetime(2027, 2, 8, tzinfo=CHICAGO))
        self.assertEqual([e.start for e in out], [date(2027, 1, 23), date(2027, 1, 30), date(2027, 2, 6)])


class WritePolicyTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.scope = load()
        self.calls = []

        async def update(frame_id, uid, attrs):
            self.calls.append(("update", uid, attrs))

        async def delete(frame_id, uid):
            self.calls.append(("delete", uid))

        self.coord = NS(api=NS(update_calendar_event=update, delete_calendar_event=delete), async_request_refresh=self.refresh)
        self.ent = NS(coordinator=self.coord, _frame_id="111", hass=NS(config=NS(time_zone="America/Chicago")), _timezone=lambda: "America/Chicago")
        self.ent.async_update_event = self.scope["async_update_event"].__get__(self.ent)
        self.ent.async_delete_event = self.scope["async_delete_event"].__get__(self.ent)

    async def refresh(self):
        self.calls.append(("refresh",))

    async def test_all_events_applies_to_the_series(self):
        await self.ent.async_update_event("900", {"summary": "Swim club"}, recurrence_id="2027-01-25T08:30:00-06:00", recurrence_range="ALL")
        await self.ent.async_delete_event("900", recurrence_id="2027-01-25T08:30:00-06:00", recurrence_range="ALL")
        self.assertEqual([c[0] for c in self.calls if c[0] != "refresh"], ["update", "delete"])

    async def test_this_and_following_is_refused(self):
        for call in (lambda: self.ent.async_update_event("900", {"summary": "x"}, recurrence_id="2027-01-25T08:30:00-06:00", recurrence_range="THISANDFUTURE"), lambda: self.ent.async_delete_event("900", recurrence_range="THISANDFUTURE")):
            with self.assertRaises(HomeAssistantError) as ctx:
                await call()
            self.assertIn("whole series", str(ctx.exception))
        self.assertEqual(self.calls, [])

    async def test_a_single_occurrence_edit_is_refused_not_silently_series_wide(self):
        with self.assertRaises(HomeAssistantError) as ctx:
            await self.ent.async_update_event("900", {"summary": "x"}, recurrence_id="2027-01-25T08:30:00-06:00")
        self.assertIn("every occurrence", str(ctx.exception))
        with self.assertRaises(HomeAssistantError):
            await self.ent.async_delete_event("900", recurrence_id="2027-01-25T08:30:00-06:00")
        self.assertEqual(self.calls, [])

    async def test_a_plain_edit_still_updates_the_series(self):
        await self.ent.async_update_event("900", {"summary": "Swim"})
        self.assertEqual(self.calls[0], ("update", "900", {"summary": "Swim", "timezone": "America/Chicago"}))


if __name__ == "__main__":
    unittest.main()
