"""skylight.create_event builds the right Skylight body.

Run from the repository root: python -m unittest discover -s tests -v
"""
from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta
from types import SimpleNamespace as NS
import unittest
from zoneinfo import ZoneInfo

from test_service_authorization import HomeAssistantError, load_exact_nodes

TZ = ZoneInfo("America/Chicago")


class FakeAPI:
    def __init__(self):
        self.calls = []

    async def get_categories(self, frame_id):
        return {"data": [
            {"id": "11", "attributes": {"label": "Amelia", "linked_to_profile": True}},
            {"id": "12", "attributes": {"label": "Zachariah", "linked_to_profile": True}},
            {"id": "13", "attributes": {"label": "US Holidays", "linked_to_profile": False}},
        ]}

    async def create_calendar_event(self, frame_id, **kwargs):
        self.calls.append((frame_id, kwargs))
        return {}

    async def update_calendar_event(self, frame_id, event_id, attributes):
        self.calls.append((frame_id, {"event_id": event_id, **attributes}))
        return {}

    async def delete_calendar_event(self, frame_id, event_id):
        self.calls.append((frame_id, {"deleted": event_id}))

    async def get_calendar_events(self, frame_id, date_min, date_max, timezone="UTC"):
        self.window = (date_min, date_max)
        return {"data": [
            {"id": 2, "attributes": {"summary": "Zach dentist", "starts_at": "2026-12-10T15:00:00-06:00",
                                     "ends_at": "2026-12-10T16:00:00-06:00", "all_day": False, "category_ids": [12]}},
            {"id": 1, "attributes": {"summary": "Amelia - School closed", "starts_at": "2026-12-01",
                                     "ends_at": "2026-12-02", "all_day": True},
             "relationships": {"categories": {"data": [{"id": "11", "type": "category"}]}}},
        ]}


class CreateEventTests(unittest.TestCase):
    def setUp(self):
        self.scope = load_exact_nodes()
        self.scope.update(datetime=datetime, timedelta=timedelta,
                          dt_util=NS(get_default_time_zone=lambda: TZ))
        self.api = FakeAPI()

    def run_action(self, **data):
        asyncio.run(self.scope["_create_event"](self.api, "f1", data))
        return self.api.calls[-1][1]

    def test_registered(self):
        names = {name for name, *_ in self.scope["_WRITE_SERVICES"]}
        self.assertIn("create_event", names)

    def test_timed_event_defaults_to_one_hour_in_local_zone(self):
        body = self.run_action(summary="Dentist", start=datetime(2026, 12, 10, 15), assignees=["amelia"])
        self.assertEqual(body["starts_at"], "2026-12-10T15:00:00-06:00")
        self.assertEqual(body["ends_at"], "2026-12-10T16:00:00-06:00")
        self.assertFalse(body["all_day"])
        self.assertEqual(body["category_ids"], ["11"])
        self.assertEqual(body["timezone"], "America/Chicago")

    def test_all_day_event_for_two_people(self):
        body = self.run_action(summary="Winter break", start=date(2026, 12, 17),
                               end=date(2027, 1, 4), assignees=["Zach", "Amelia"])
        self.assertTrue(body["all_day"])
        self.assertEqual((body["starts_at"], body["ends_at"]), ("2026-12-17", "2027-01-04"))
        self.assertEqual(body["category_ids"], ["12", "11"])

    def test_unassigned_event_sends_no_categories(self):
        body = self.run_action(summary="Trash", start=date(2026, 12, 1))
        self.assertIsNone(body["category_ids"])
        self.assertEqual(body["ends_at"], "2026-12-02")

    def test_rejects_mixed_types_and_backwards_ranges(self):
        with self.assertRaises(HomeAssistantError):
            self.run_action(summary="x", start=date(2026, 12, 1), end=datetime(2026, 12, 1, 9))
        with self.assertRaises(HomeAssistantError):
            self.run_action(summary="x", start=datetime(2026, 12, 1, 9), end=datetime(2026, 12, 1, 8))

    def test_schema_tries_date_before_datetime(self):
        # cv.datetime accepts "2026-12-02" as midnight, which would turn an
        # all-day event into a one-hour timed one. cv.date must win for bare dates.
        from pathlib import Path
        src = (Path(__file__).resolve().parents[1] / "custom_components/skylight/__init__.py").read_text()
        self.assertIn('vol.Required("start"): vol.Any(cv.date, cv.datetime)', src)
        self.assertIn('vol.Optional("end"): vol.Any(cv.date, cv.datetime)', src)

    def act(self, name, **data):
        return asyncio.run(self.scope[name](self.api, "f1", data))

    def test_update_reassigns_and_moves(self):
        self.act("_update_event", event_id="9", start=date(2026, 12, 16), assignees=["Amelia"])
        body = self.api.calls[-1][1]
        self.assertEqual(body["event_id"], "9")
        self.assertEqual((body["starts_at"], body["ends_at"], body["all_day"]), ("2026-12-16", "2026-12-17", True))
        self.assertEqual(body["category_ids"], ["11"])
        self.assertNotIn("summary", body)

    def test_update_only_sends_supplied_fields(self):
        self.act("_update_event", event_id="9", summary="Dentist (moved)")
        body = self.api.calls[-1][1]
        self.assertEqual(set(body), {"event_id", "summary", "timezone"})

    def test_update_empty_assignees_unassigns(self):
        self.act("_update_event", event_id="9", assignees=[])
        self.assertEqual(self.api.calls[-1][1]["category_ids"], [])

    def test_update_rejects_nothing_and_end_alone(self):
        with self.assertRaises(HomeAssistantError):
            self.act("_update_event", event_id="9")
        with self.assertRaises(HomeAssistantError):
            self.act("_update_event", event_id="9", end=date(2026, 12, 2))

    def test_delete(self):
        self.act("_delete_event", event_id="9")
        self.assertEqual(self.api.calls[-1][1], {"deleted": "9"})

    def test_get_events_names_members_and_filters(self):
        self.scope["dt_util"] = NS(get_default_time_zone=lambda: TZ, now=lambda: datetime(2026, 12, 1, tzinfo=TZ))
        out = self.act("_get_events", start=date(2026, 12, 1), end=date(2026, 12, 31))
        self.assertEqual([e["event_id"] for e in out["events"]], ["1", "2"])
        self.assertEqual(out["events"][0]["assignees"], ["Amelia"])
        self.assertEqual(out["events"][1]["assignees"], ["Zachariah"])
        self.assertTrue(out["events"][0]["all_day"])
        self.assertEqual(self.api.window, ("2026-12-01", "2027-01-01"))
        out = self.act("_get_events", start=date(2026, 12, 1), query="dentist")
        self.assertEqual([e["summary"] for e in out["events"]], ["Zach dentist"])

    def test_event_category_ids_shapes(self):
        f = self.scope["_event_category_ids"]
        self.assertEqual(f({"attributes": {"category_ids": [1, 2]}}), ["1", "2"])
        self.assertEqual(f({"attributes": {"categories": [{"id": 3}]}}), ["3"])
        self.assertEqual(f({"relationships": {"category": {"data": {"id": "4"}}}}), ["4"])
        self.assertEqual(f({"relationships": {"categories": {"data": [{"id": "5"}]}}}), ["5"])
        self.assertEqual(f({"attributes": {}, "id": 9}), [])

    def test_unknown_name_is_an_error(self):
        with self.assertRaises(HomeAssistantError):
            self.run_action(summary="x", start=date(2026, 12, 1), assignees=["Robbie"])


if __name__ == "__main__":
    unittest.main()
