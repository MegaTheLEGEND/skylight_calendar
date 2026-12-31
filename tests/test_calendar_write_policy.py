"""F8 — naive-datetime write policy and the uid-None duplicate merge in live reads."""
from __future__ import annotations

import asyncio
import unittest
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace as NS
from zoneinfo import ZoneInfo

from test_calendar_entity_writes import HomeAssistantError, load_write_path
from test_calendar_live_window import Rig, all_day

CHICAGO = ZoneInfo("America/Chicago")


class NaiveDatetimePolicyTests(unittest.TestCase):
    """A naive dtstart/dtend is read as Home Assistant local time, like HA's own dt_util.as_local.

    HA's calendar services hand over aware datetimes, but these entity methods
    are also reachable without that layer. Without a policy the naive value is
    serialised without an offset and Skylight reads it in the frame's zone.
    """

    def setUp(self):
        self.scope = load_write_path()
        self.scope["dt_util"] = NS(as_local=lambda v: v.replace(tzinfo=CHICAGO) if v.tzinfo is None else v)
        self.map = self.scope["_to_skylight_fields"]

    def test_naive_datetimes_are_sent_with_the_local_offset(self):
        out = self.map({"dtstart": datetime(2026, 12, 20, 18, 0), "dtend": datetime(2026, 12, 20, 19, 0)})
        self.assertEqual(out["starts_at"], "2026-12-20T18:00:00-06:00")
        self.assertEqual(out["ends_at"], "2026-12-20T19:00:00-06:00")
        self.assertFalse(out["all_day"])

    def test_aware_datetimes_are_left_alone(self):
        aware = datetime(2026, 12, 20, 19, 0, tzinfo=UTC)
        out = self.map({"dtstart": aware, "dtend": aware + timedelta(hours=1)})
        self.assertEqual(out["starts_at"], "2026-12-20T19:00:00+00:00")

    def test_dates_stay_dates(self):
        out = self.map({"dtstart": date(2026, 12, 20), "dtend": date(2026, 12, 21)})
        self.assertEqual((out["starts_at"], out["ends_at"], out["all_day"]), ("2026-12-20", "2026-12-21", True))

    def test_naive_mixed_with_aware_is_refused(self):
        with self.assertRaises(HomeAssistantError):
            self.map({"dtstart": datetime(2026, 12, 20, 18, 0), "dtend": datetime(2026, 12, 20, 19, 0, tzinfo=UTC)})


class UnidentifiedEventMergeTests(unittest.TestCase):
    """Events without an id (a feed row with no id) must not duplicate across polled + live data."""

    def test_live_rows_without_an_id_are_not_appended_twice(self):
        rig = Rig(api=None)
        cached = [
            all_day("1", "2030-10-11", "2030-10-12", "Picked up"),
            all_day(None, "2030-10-11", "2030-10-12", "No-id row"),
        ]
        live = {"data": [
            {"id": "2", "attributes": {"starts_at": "2030-10-11", "ends_at": "2030-10-12", "all_day": True, "summary": "Fresh"}},
            {"attributes": {"starts_at": "2030-10-11", "ends_at": "2030-10-12", "all_day": True, "summary": "No-id row"}},
            {"attributes": {"starts_at": "2030-10-11", "ends_at": "2030-10-12", "all_day": True, "summary": "Another no-id"}},
        ]}

        async def fetch(start, end):
            return live

        rig.coordinator.async_fetch_events = fetch
        entity = rig.bind(rig.entity(cached))
        import asyncio

        merged = asyncio.run(entity._with_live_events(list(cached), datetime(2030, 10, 1), datetime(2030, 11, 1)))
        summaries = sorted(e.summary for e in merged)
        self.assertEqual(summaries, ["Another no-id", "Fresh", "No-id row", "Picked up"])

    def test_identified_events_still_merge_by_uid(self):
        rig = Rig(api=None)
        cached = [all_day("1", "2030-10-11", "2030-10-12", "Same uid, cached copy")]
        live = {"data": [{"id": "1", "attributes": {"starts_at": "2030-10-11", "ends_at": "2030-10-12", "all_day": True, "summary": "Same uid, live copy"}}]}

        async def fetch(start, end):
            return live

        rig.coordinator.async_fetch_events = fetch
        entity = rig.bind(rig.entity(cached))
        import asyncio

        merged = asyncio.run(entity._with_live_events(list(cached), datetime(2030, 10, 1), datetime(2030, 11, 1)))
        self.assertEqual([e.summary for e in merged], ["Same uid, cached copy"])




# wire shapes: one row per occurrence; a repeating row carries recurring/rrule (#81)
REPEATING = {"id": "12345-1797951600", "attributes": {"summary": "Book club", "recurring": True, "rrule": ["RRULE:FREQ=WEEKLY;BYDAY=WE"], "starts_at": "2026-12-23T19:30:00.000-06:00", "ends_at": "2026-12-23T20:30:00.000-06:00"}}
PLAIN = {"id": "12345", "attributes": {"summary": "Dentist", "recurring": False, "starts_at": "2026-12-23T09:00:00.000-06:00", "ends_at": "2026-12-23T10:00:00.000-06:00"}}


class RecurringWritePolicyTests(unittest.TestCase):
    """L9 (Devin, 2026-12-15): rows of a repeating event carry a recurrence_id, so HA's calendar marks them
    as repeating and asks before an edit or delete. The stock dialog offers only "Only this event"
    (recurrence_range "") and "This and all future events" ("THISANDFUTURE") — there is NO "All events" — and
    Skylight applies any write to the WHOLE series, so both are refused with the reason before anything
    reaches the wire. "ALL" is honoured only for websocket clients that send it explicitly."""

    def setUp(self):
        import ast

        from test_calendar_entity_writes import (
            SOURCE,
            SkylightAPIError,
            SkylightAuthError,
            load_raise_write_error,
        )

        tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
        nodes = [n for n in tree.body if (isinstance(n, ast.FunctionDef) and n.name in {"_recurring_write_policy", "_row_repeating", "_flags_repeating", "_occurrence_shaped", "_to_skylight_fields", "_wire_datetime", "_localize"}) or (isinstance(n, ast.Assign) and any(isinstance(tg, ast.Name) and tg.id == "_OCCURRENCE_UID_RE" for tg in n.targets))]
        for cls in tree.body:
            if isinstance(cls, ast.ClassDef) and cls.name == "_SkylightCalendarBase":
                nodes += [m for m in cls.body if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef)) and m.name in {"async_update_event", "async_delete_event", "_row_or_shape_repeating"}]
        future = ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0)
        scope = {"date": date, "datetime": datetime, "Mapping": dict, "Any": object, "HomeAssistantError": HomeAssistantError, "re": __import__("re"),
                 "SkylightAPIError": SkylightAPIError, "SkylightAuthError": SkylightAuthError,
                 "raise_write_error": load_raise_write_error(HomeAssistantError),
                 "dt_util": NS(as_local=lambda v: v.replace(tzinfo=CHICAGO) if v.tzinfo is None else v)}
        exec(compile(ast.fix_missing_locations(ast.Module(body=[future, *nodes], type_ignores=[])), str(SOURCE), "exec"), scope)  # noqa: S102
        self.scope = scope
        self.calls = []

        async def update(fid, uid, attrs):
            self.calls.append(("update", uid, attrs))

        async def delete(fid, uid):
            self.calls.append(("delete", uid))

        async def refresh():
            self.calls.append(("refresh",))

        self.entity = NS(_frame_id="111", _timezone=lambda: "America/Chicago",
                         coordinator=NS(api=NS(update_calendar_event=update, delete_calendar_event=delete), async_request_refresh=refresh, data={}))
        # the base's row-or-shape lookup is a method; bind it to the namespace entity
        self.entity._row_or_shape_repeating = lambda uid: scope["_row_or_shape_repeating"](self.entity, uid)

    def rows(self, *rows):
        self.entity.coordinator.data = {"events": {"data": list(rows)}}


    def test_all_events_is_honoured_on_both_paths(self):
        # not reachable from HA's stock dialog; kept for websocket clients that send it:
        # the write lands on the series (any occurrence id works)
        import asyncio

        asyncio.run(self.scope["async_update_event"](self.entity, "12345-1797951600", {"summary": "x"}, recurrence_id="12345-1797951600", recurrence_range="ALL"))
        asyncio.run(self.scope["async_delete_event"](self.entity, "12345-1797951600", recurrence_range="ALL"))
        self.assertEqual([c[0] for c in self.calls], ["update", "refresh", "delete", "refresh"])

    def test_this_and_following_is_refused_with_the_reason_before_the_wire(self):
        import asyncio

        for call in (lambda: self.scope["async_update_event"](self.entity, "12345-1797951600", {"summary": "x"}, recurrence_id="12345-1797951600", recurrence_range="THISANDFUTURE"),
                     lambda: self.scope["async_delete_event"](self.entity, "12345-1797951600", recurrence_id="12345-1797951600", recurrence_range="THISANDFUTURE")):
            with self.assertRaises(HomeAssistantError) as ctx:
                asyncio.run(call())
            self.assertIn("whole", str(ctx.exception))
            self.assertIn("skylight.update_event", str(ctx.exception))
        self.assertEqual(self.calls, [])

    def test_the_stock_dialog_payloads_are_refused_on_both_paths(self):
        # what HA's stock dialog really sends (frontend RecurrenceRange "" / THISANDFUTURE;
        # core keeps the empty range string and passes recurrence_id through empty_as_none)
        import asyncio

        for rng in ("", "THISANDFUTURE"):
            with self.subTest(range=rng), self.assertRaises(HomeAssistantError):
                asyncio.run(self.scope["async_update_event"](self.entity, "12345-1797951600", {"summary": "x"}, recurrence_id="12345-1797951600", recurrence_range=rng))
            with self.subTest(range=rng), self.assertRaises(HomeAssistantError):
                asyncio.run(self.scope["async_delete_event"](self.entity, "12345-1797951600", recurrence_id="12345-1797951600", recurrence_range=rng))
        self.assertEqual(self.calls, [])

    def test_the_stock_dialog_payload_for_a_plain_event_writes(self):
        # a plain row: recurrence_id None, range "" — must write unchanged
        import asyncio

        asyncio.run(self.scope["async_update_event"](self.entity, "12345", {"summary": "x"}, recurrence_id=None, recurrence_range=""))
        asyncio.run(self.scope["async_delete_event"](self.entity, "12345", recurrence_id=None, recurrence_range=""))
        self.assertEqual([c[0] for c in self.calls], ["update", "refresh", "delete", "refresh"])

    def test_this_event_only_is_refused_on_both_paths(self):
        # HA sends the occurrence's recurrence_id with no range for "this event only"
        import asyncio

        with self.assertRaises(HomeAssistantError):
            asyncio.run(self.scope["async_update_event"](self.entity, "12345-1797951600", {"summary": "x"}, recurrence_id="12345-1797951600"))
        with self.assertRaises(HomeAssistantError):
            asyncio.run(self.scope["async_delete_event"](self.entity, "12345-1797951600", recurrence_id="12345-1797951600"))
        self.assertEqual(self.calls, [])

    def test_a_plain_event_writes_unchanged(self):
        import asyncio

        asyncio.run(self.scope["async_update_event"](self.entity, "12345", {"summary": "x"}))
        asyncio.run(self.scope["async_delete_event"](self.entity, "12345"))
        self.assertEqual([c[0] for c in self.calls], ["update", "refresh", "delete", "refresh"])

    # ── #81: the row decides, not the client ──────────────────────────────────────
    def test_a_websocket_delete_with_only_a_uid_on_a_repeating_row_is_refused(self):
        # the exact command that deleted a whole series from 3.5.0: no recurrence_range, no recurrence_id
        self.rows(REPEATING, PLAIN)
        with self.assertRaises(HomeAssistantError) as ctx:
            asyncio.run(self.scope["async_delete_event"](self.entity, "12345-1797951600"))
        self.assertIn("whole", str(ctx.exception))
        self.assertEqual(self.calls, [])

    def test_a_websocket_update_with_only_a_uid_on_a_repeating_row_is_refused(self):
        self.rows(REPEATING, PLAIN)
        with self.assertRaises(HomeAssistantError):
            asyncio.run(self.scope["async_update_event"](self.entity, "12345-1797951600", {"summary": "x"}))
        self.assertEqual(self.calls, [])

    def test_a_websocket_delete_with_only_a_uid_on_a_plain_row_still_writes(self):
        self.rows(REPEATING, PLAIN)
        asyncio.run(self.scope["async_delete_event"](self.entity, "12345"))
        self.assertEqual([c[0] for c in self.calls], ["delete", "refresh"])

    def test_an_unknown_uid_with_an_rrule_in_the_event_object_is_refused(self):
        # a row outside the polled window: the event object the client sends is the only evidence
        self.rows(PLAIN)
        with self.assertRaises(HomeAssistantError):
            asyncio.run(self.scope["async_update_event"](self.entity, "99999-1797951600", {"summary": "x", "rrule": ["RRULE:FREQ=DAILY"]}))
        self.assertEqual(self.calls, [])

    def test_an_unknown_plain_uid_with_no_evidence_writes_as_before(self):
        # a bare id is a one-off event by the wire's own convention; nothing says repeating
        self.rows(PLAIN)
        asyncio.run(self.scope["async_update_event"](self.entity, "99999", {"summary": "x"}))
        asyncio.run(self.scope["async_delete_event"](self.entity, "99999"))
        self.assertEqual([c[0] for c in self.calls], ["update", "refresh", "delete", "refresh"])

    def test_an_occurrence_shaped_uid_outside_the_window_is_refused(self):
        # the row is not polled (the calendar polls two weeks back to two months ahead);
        # the uid's shape <series>-<epoch> is what Skylight gives occurrences of a repeating event
        self.rows(PLAIN)
        for call in (lambda: self.scope["async_delete_event"](self.entity, "99999-1797951600"),
                     lambda: self.scope["async_update_event"](self.entity, "99999-1797951600", {"summary": "x"})):
            with self.assertRaises(HomeAssistantError) as ctx:
                asyncio.run(call())
            self.assertIn("whole", str(ctx.exception))
        self.assertEqual(self.calls, [])

    def test_no_polled_rows_at_all_still_refuses_an_occurrence_shaped_uid(self):
        self.entity.coordinator.data = None
        with self.assertRaises(HomeAssistantError):
            asyncio.run(self.scope["async_delete_event"](self.entity, "12345-1797951600"))
        self.assertEqual(self.calls, [])

    def test_the_shape_helper(self):
        f = self.scope["_occurrence_shaped"]
        self.assertTrue(f("12345-1797951600"))
        self.assertTrue(f("15852135990-1797951600"))
        self.assertFalse(f("12345"))
        self.assertFalse(f("abc-123"))
        self.assertFalse(f("123-abc"))
        self.assertFalse(f("123-456-789"))  # a three-segment numeric id is not a calendar occurrence id
        self.assertFalse(f(""))
        self.assertFalse(f(None))

    def test_the_row_lookup(self):
        rows = {"data": [REPEATING, PLAIN, {"id": "777", "attributes": {"recurring": False, "rrule": ["RRULE:FREQ=DAILY"]}}, {"id": 888, "attributes": {}}, {"id": None, "attributes": {"recurring": True}}]}
        f = self.scope["_row_repeating"]
        self.assertIs(f(rows, "12345-1797951600"), True)
        self.assertIs(f(rows, "12345"), False)
        self.assertIs(f(rows, "777"), True)  # an rrule alone marks a repeating row
        self.assertIs(f(rows, "888"), False)
        self.assertIs(f(rows, "nope"), None)
        self.assertIs(f(None, "12345"), None)
        self.assertIs(f({}, "12345"), None)
        self.assertIs(f(rows, None), None)
        # order-flipped: a plain row whose id is a prefix of the uid comes first (mutant S3b)
        self.rows(PLAIN, REPEATING)
        self.assertIs(f({"data": [PLAIN, REPEATING]}, "12345-1797951600"), True)
        with self.assertRaises(HomeAssistantError):
            asyncio.run(self.scope["async_delete_event"](self.entity, "12345-1797951600"))
        self.assertEqual(self.calls, [])

    def test_a_bare_series_id_is_refused_while_an_occurrence_is_polled(self):
        # a client that strips the occurrence id down to the series number; record ids are
        # unique, so a bare id prefixing a polled repeating occurrence is that series
        # (PLAIN's own id is 12345 in the other fixtures — here nothing carries the bare id)
        self.rows(REPEATING, {"id": "67890", "attributes": {"summary": "Dentist", "recurring": False}})
        self.assertIs(self.entity._row_or_shape_repeating("12345"), True)
        for call in (lambda: self.scope["async_delete_event"](self.entity, "12345"),
                     lambda: self.scope["async_update_event"](self.entity, "12345", {"summary": "x"})):
            with self.assertRaises(HomeAssistantError) as ctx:
                asyncio.run(call())
            self.assertIn("whole", str(ctx.exception))
        self.assertEqual(self.calls, [])

    def test_a_bare_id_prefixing_a_plain_rows_id_is_not_a_series(self):
        # "1234" prefixes "12345" but no occurrence id "12345-…": the plain event writes
        self.rows(PLAIN)
        self.assertIs(self.entity._row_or_shape_repeating("1234"), None)
        asyncio.run(self.scope["async_delete_event"](self.entity, "1234"))
        self.assertEqual([c[0] for c in self.calls], ["delete", "refresh"])

    def test_the_polled_row_wins_over_the_shapes(self):
        # a polled occurrence-shaped row whose flags say plain writes; the shape only speaks
        # for rows the poll has not seen (precedence pinned: mutant S12)
        odd = {"id": "555-1700000000", "attributes": {"summary": "Odd", "recurring": False, "starts_at": "2026-12-23T09:00:00.000-06:00", "ends_at": "2026-12-23T10:00:00.000-06:00"}}
        self.rows(odd, PLAIN)
        self.assertIs(self.entity._row_or_shape_repeating("555-1700000000"), False)
        asyncio.run(self.scope["async_delete_event"](self.entity, "555-1700000000"))
        self.assertEqual([c[0] for c in self.calls], ["delete", "refresh"])
        self.assertIs(self.entity._row_or_shape_repeating("99999-1797951600"), True)  # unknown, shaped
        self.assertIs(self.entity._row_or_shape_repeating("99999"), None)  # unknown, bare
        self.rows(REPEATING)
        self.assertIs(self.entity._row_or_shape_repeating("12345-1797951600"), True)  # the row answers

    def test_the_real_module_keeps_both_entities_on_the_guard(self):
        # the AST rigs above bind the lookup by hand; load the real calendar.py (Home Assistant stubbed)
        # so a subclass override that skips the lookup cannot pass unnoticed
        import importlib.util
        import re as _re
        import sys
        import types

        from test_calendar_entity_writes import SOURCE

        ha = types.ModuleType("homeassistant")
        mods = {}
        for sub in ("components", "components.calendar", "config_entries", "core", "exceptions", "helpers", "helpers.entity_registry",
                    "helpers.device_registry", "helpers.entity_platform", "helpers.update_coordinator", "util", "util.dt"):
            m = types.ModuleType(f"homeassistant.{sub}")
            m.__path__ = []
            parent, _, leaf = sub.rpartition(".")
            setattr(mods[parent] if parent else ha, leaf or sub, m)
            mods[sub] = m
            sys.modules[f"homeassistant.{sub}"] = m
        sys.modules["homeassistant"] = ha
        ha.__path__ = []
        mods["components.calendar"].CalendarEntity = type("CalendarEntity", (), {})
        mods["components.calendar"].CalendarEntityFeature = type("CalendarEntityFeature", (), {"CREATE_EVENT": 1, "UPDATE_EVENT": 2, "DELETE_EVENT": 4})
        mods["components.calendar"].CalendarEvent = type("CalendarEvent", (), {"__init__": lambda self, **kw: self.__dict__.update(kw)})
        mods["config_entries"].ConfigEntry = type("ConfigEntry", (), {})
        mods["config_entries"].ConfigEntryAuthFailed = type("ConfigEntryAuthFailed", (Exception,), {})
        mods["core"].HomeAssistant = type("HomeAssistant", (), {})
        mods["core"].callback = lambda fn: fn
        mods["exceptions"].HomeAssistantError = HomeAssistantError
        mods["helpers.entity_registry"] = types.SimpleNamespace()
        mods["helpers.device_registry"].DeviceInfo = lambda **kw: types.SimpleNamespace(**kw)
        mods["helpers.entity_platform"].AddEntitiesCallback = object
        mods["helpers.update_coordinator"].CoordinatorEntity = type("CoordinatorEntity", (), {"__class_getitem__": classmethod(lambda cls, item: cls)})
        mods["helpers.update_coordinator"].DataUpdateCoordinator = type("DataUpdateCoordinator", (), {"__class_getitem__": classmethod(lambda cls, item: cls)})
        mods["helpers.update_coordinator"].UpdateFailed = type("UpdateFailed", (Exception,), {})
        mods["util.dt"].now = lambda: datetime.now(UTC)
        mods["util.dt"].as_local = lambda v: v
        mods["util.dt"].parse_datetime = lambda v: None
        mods["util.dt"].start_of_local_day = lambda v: v
        mods["util.dt"].get_default_time_zone = lambda: CHICAGO
        pkg = types.ModuleType("_skylight_cal_real")
        pkg.__path__ = [str(SOURCE.parent)]
        sys.modules["_skylight_cal_real"] = pkg
        for name in ("const", "errors", "coordinator", "calendar"):  # the wire constants come from the pinned skylight_api now
            spec = importlib.util.spec_from_file_location(f"_skylight_cal_real.{name}", SOURCE.parent / f"{name}.py")
            module = importlib.util.module_from_spec(spec)
            sys.modules[f"_skylight_cal_real.{name}"] = module
            spec.loader.exec_module(module)
        cal = sys.modules["_skylight_cal_real.calendar"]
        for cls in (cal.SkylightAggregateCalendar, cal.SkylightSourceCalendar):
            for meth in ("async_update_event", "async_delete_event", "_row_or_shape_repeating"):
                self.assertIs(getattr(cls, meth), getattr(cal._SkylightCalendarBase, meth), f"{cls.__name__}.{meth}")
        self.assertIsInstance(cal._OCCURRENCE_UID_RE, _re.Pattern)

    def test_the_bare_series_inference_is_narrow(self):
        # only a numeric bare id that prefixes a POLLED REPEATING occurrence id with the dash counts as a series
        odd_plain = {"id": "555-1700000000", "attributes": {"summary": "Odd", "recurring": False}}
        self.rows(odd_plain)
        self.assertIs(self.entity._row_or_shape_repeating("555"), None)  # its only "occurrence" is a plain row
        self.rows(REPEATING, PLAIN)
        self.assertIs(self.entity._row_or_shape_repeating("1234"), None)  # no dash: 1234 is not a prefix of a series
        asyncio.run(self.scope["async_delete_event"](self.entity, "1234"))
        self.assertIn(("delete", "1234"), self.calls)
        self.rows({"id": "abc-1", "attributes": {"summary": "Letters", "recurring": True}})
        self.assertIs(self.entity._row_or_shape_repeating("abc"), None)  # a non-numeric bare id is no series id

    def test_the_refusal_names_no_body_or_id(self):
        import asyncio

        with self.assertRaises(HomeAssistantError) as ctx:
            asyncio.run(self.scope["async_delete_event"](self.entity, "12345-1797951600", recurrence_id="12345-1797951600"))
        self.assertNotIn("1797951600", str(ctx.exception))


class UnkeyedTextTests(unittest.TestCase):
    def test_id_less_rows_at_the_same_time_that_differ_in_text_are_both_kept(self):
        # review round 5: the only content-distinguishing test went with the F6 revert
        rig = Rig(api=None)
        cached = [all_day(None, "2030-10-11", "2030-10-12", "Same text")]
        cached[0].description = "cached copy"
        live = {"data": [{"attributes": {"starts_at": "2030-10-11", "ends_at": "2030-10-12", "all_day": True, "summary": "Same text", "description": "live copy"}}]}

        async def fetch(start, end):
            return live

        rig.coordinator.async_fetch_events = fetch
        entity = rig.bind(rig.entity(cached))
        import asyncio

        merged = asyncio.run(entity._with_live_events(list(cached), datetime(2030, 10, 1), datetime(2030, 11, 1)))
        self.assertEqual(sorted(e.description for e in merged), ["cached copy", "live copy"])


if __name__ == "__main__":
    unittest.main()
