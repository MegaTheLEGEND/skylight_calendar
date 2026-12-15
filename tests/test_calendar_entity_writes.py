"""Calendar entity write path: zero-length and backwards events are rejected.

Recent HA compares start/end pairs at its service and websocket boundary
(same type, consistent timezone, end after start), but the entity methods are
also reachable without that layer, and Skylight accepts `ends_at == starts_at`
(an all-day event stored as a single midnight) and even a backwards range
without complaint. The entity path therefore applies the same rules the
`skylight.create_event` action already applies through `_event_window`.

Run from the repository root: python -m unittest discover -s tests -v
"""
from __future__ import annotations

import ast
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace as NS
from zoneinfo import ZoneInfo

from test_write_error_translation import load_raise_write_error

SOURCE = Path(__file__).resolve().parents[1] / "custom_components/skylight/calendar.py"

CST = timezone(timedelta(hours=-6))


class HomeAssistantError(Exception):
    pass


class SkylightAPIError(Exception):
    pass


class SkylightAuthError(Exception):
    pass


def load_write_path():
    """Compile _wire_datetime, _to_skylight_fields and async_create_event without Home Assistant."""
    tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
    nodes = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in {"_wire_datetime", "_localize", "_to_skylight_fields"}]
    for cls in tree.body:
        if isinstance(cls, ast.ClassDef) and cls.name == "_SkylightCalendarBase":
            for item in cls.body:
                if isinstance(item, ast.AsyncFunctionDef) and item.name == "async_create_event":
                    nodes.append(item)
    future = ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0)
    module = ast.fix_missing_locations(ast.Module(body=[future, *nodes], type_ignores=[]))
    scope = {"date": date, "datetime": datetime, "Mapping": dict, "Any": object,
             "HomeAssistantError": HomeAssistantError, "SkylightAPIError": SkylightAPIError,
             "SkylightAuthError": SkylightAuthError,
             "raise_write_error": load_raise_write_error(HomeAssistantError),
             "dt_util": NS(as_local=lambda v: v.replace(tzinfo=ZoneInfo("America/Chicago")) if v.tzinfo is None else v)}
    exec(compile(module, str(SOURCE), "exec"), scope)
    return scope


class FieldMappingTests(unittest.TestCase):
    def setUp(self):
        self.scope = load_write_path()
        self.map = self.scope["_to_skylight_fields"]

    def test_valid_all_day_event(self):
        out = self.map({"summary": "Trip", "dtstart": date(2026, 12, 3), "dtend": date(2026, 12, 5)})
        self.assertEqual((out["starts_at"], out["ends_at"], out["all_day"]), ("2026-12-03", "2026-12-05", True))

    def test_valid_timed_event(self):
        out = self.map({"dtstart": datetime(2026, 12, 3, 15, tzinfo=CST), "dtend": datetime(2026, 12, 3, 16, tzinfo=CST)})
        self.assertEqual(out["starts_at"], "2026-12-03T15:00:00-06:00")
        self.assertFalse(out["all_day"])

    def test_zero_length_all_day_is_rejected(self):
        # Exactly what skylight.py --date X without --end-date produced on a live frame.
        with self.assertRaises(HomeAssistantError):
            self.map({"dtstart": date(2026, 12, 3), "dtend": date(2026, 12, 3)})

    def test_backwards_all_day_is_rejected(self):
        with self.assertRaises(HomeAssistantError):
            self.map({"dtstart": date(2026, 12, 5), "dtend": date(2026, 12, 3)})

    def test_zero_length_and_backwards_timed_are_rejected(self):
        with self.assertRaises(HomeAssistantError):
            self.map({"dtstart": datetime(2026, 12, 3, 15, tzinfo=CST), "dtend": datetime(2026, 12, 3, 15, tzinfo=CST)})
        with self.assertRaises(HomeAssistantError):
            self.map({"dtstart": datetime(2026, 12, 3, 16, tzinfo=CST), "dtend": datetime(2026, 12, 3, 15, tzinfo=CST)})

    def test_mixed_date_and_datetime_is_rejected(self):
        with self.assertRaises(HomeAssistantError):
            self.map({"dtstart": date(2026, 12, 3), "dtend": datetime(2026, 12, 3, 16, tzinfo=CST)})

    def test_partial_patch_is_not_range_checked(self):
        # calendar.edit_event may send only one bound; the other comes from the stored event.
        out = self.map({"dtstart": date(2026, 12, 3)})
        self.assertEqual((out["starts_at"], out["all_day"]), ("2026-12-03", True))
        self.assertEqual(self.map({"dtend": date(2026, 12, 3)})["ends_at"], "2026-12-03")

    def test_other_fields_unchanged(self):
        out = self.map({"summary": "S", "description": None, "location": "", "rrule": "FREQ=WEEKLY;BYDAY=SA",
                        "dtstart": date(2026, 12, 3), "dtend": date(2026, 12, 4)})
        self.assertEqual((out["description"], out["location"]), ("", ""))
        self.assertEqual(out["rrule"], ["RRULE:FREQ=WEEKLY;BYDAY=SA"])


class CreateEventTests(unittest.TestCase):
    def setUp(self):
        self.scope = load_write_path()
        self.calls = []
        calls = self.calls  # captured for the fake API class below

        class API:
            async def create_calendar_event(self, *a, **kw):
                calls.append((a, kw))

        self.entity = NS(coordinator=NS(api=API(), async_request_refresh=self._noop), _frame_id="f1",
                         _timezone=lambda: "America/Chicago")

    @staticmethod
    async def _noop():
        return None

    def test_zero_length_never_reaches_the_api(self):
        import asyncio
        with self.assertRaises(HomeAssistantError):
            asyncio.run(self.scope["async_create_event"](self.entity, dtstart=date(2026, 12, 3), dtend=date(2026, 12, 3), summary="x"))
        self.assertEqual(self.calls, [])

    def test_valid_event_reaches_the_api_with_exclusive_end(self):
        import asyncio
        asyncio.run(self.scope["async_create_event"](self.entity, dtstart=date(2026, 12, 3), dtend=date(2026, 12, 4), summary="x"))
        self.assertEqual(len(self.calls), 1)
        kw = self.calls[0][1]
        self.assertEqual((kw["starts_at"], kw["ends_at"], kw["all_day"]), ("2026-12-03", "2026-12-04", True))


if __name__ == "__main__":
    unittest.main()
