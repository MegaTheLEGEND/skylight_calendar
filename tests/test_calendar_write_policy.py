"""F8 — naive-datetime write policy and the uid-None duplicate merge in live reads."""
from __future__ import annotations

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

    def test_id_less_rows_differing_only_in_their_rule_are_both_kept(self):
        rig = Rig(api=None)
        cached = [all_day(None, "2030-10-11", "2030-10-12", "Same text")]
        cached[0].rrule = None
        live = {"data": [{"attributes": {"starts_at": "2030-10-11", "ends_at": "2030-10-12", "all_day": True, "summary": "Same text", "recurring": True, "rrule": ["RRULE:FREQ=WEEKLY;BYDAY=SA"]}}]}

        async def fetch(start, end):
            return live

        rig.coordinator.async_fetch_events = fetch
        entity = rig.bind(rig.entity(cached))
        import asyncio

        merged = asyncio.run(entity._with_live_events(list(cached), datetime(2030, 10, 1), datetime(2030, 11, 1)))
        self.assertEqual(len(merged), 2)
        self.assertEqual(sorted(str(e.rrule) for e in merged), ["FREQ=WEEKLY;BYDAY=SA", "None"])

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


if __name__ == "__main__":
    unittest.main()
