"""skylight.add_stars and skylight.remove_stars.

Both send the app's "Give stars" call, POST /api/frames/{frame}/reward_points
with the members' category IDs and a signed points delta. Removing stars sends
a negative delta. Recipients come from names (who) or category IDs, never both.

Offline: real source AST nodes and voluptuous validation, no live vendor calls.
Run from the repository root: python -m unittest discover -s tests -v
"""
from __future__ import annotations

import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import voluptuous as vol
from test_chore_completion import api_client, load_schema, service_fields


class StarsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.scope, self.schema = load_schema("ADJUST_STARS_SCHEMA", {"_has_star_recipients"})
        self.people = {"data": [
            {"id": "67890", "attributes": {"label": "Alex", "linked_to_profile": True}},
            {"id": "67891", "attributes": {"label": "Alex's Calendar", "linked_to_profile": False}},
            {"id": "67892", "attributes": {"label": "Sam", "linked_to_profile": True}},
        ]}

    def api(self):
        return NS(
            get_categories=AsyncMock(return_value=self.people),
            adjust_reward_points=AsyncMock(),
            # star removal checks Calendar Plus first (F9)
            get_plus_access=AsyncMock(return_value={"data": {"subscriptions": [{"id": "fake-sub", "attributes": {"status": "active", "plus_type": "cal_plus"}}], "bundle_entitlement": {"available": False}}}),
        )

    async def test_add_stars_by_name(self):
        api = self.api()
        await self.scope["_add_stars"](api, "111", self.schema({"stars": 3, "who": ["alex", "Sam"]}))
        api.adjust_reward_points.assert_awaited_once_with("111", ["67890", "67892"], 3)

    async def test_remove_stars_sends_negative_points(self):
        api = self.api()
        await self.scope["_remove_stars"](api, "111", self.schema({"stars": "2", "who": "Alex"}))
        api.adjust_reward_points.assert_awaited_once_with("111", ["67890"], -2)

    async def test_category_ids_skip_name_lookup(self):
        api = self.api()
        await self.scope["_remove_stars"](api, "111", self.schema({"stars": 1, "category_ids": ["67892"]}))
        api.get_categories.assert_not_awaited()
        api.adjust_reward_points.assert_awaited_once_with("111", ["67892"], -1)

    async def test_unknown_name_is_an_error(self):
        api = self.api()
        with self.assertRaises(self.scope["HomeAssistantError"]):
            await self.scope["_add_stars"](api, "111", self.schema({"stars": 1, "who": ["Pat"]}))
        api.adjust_reward_points.assert_not_awaited()

    def test_schema_requires_exactly_one_recipient_kind(self):
        for bad in (
            {"stars": 1},
            {"stars": 1, "who": ["Alex"], "category_ids": ["67890"]},
            {"stars": 1, "who": [" "]},
            {"stars": 0, "who": ["Alex"]},
            {"stars": -2, "who": ["Alex"]},
        ):
            with self.subTest(data=bad), self.assertRaises(vol.Invalid):
                self.schema(bad)

    async def test_real_client_wire_payload(self):
        api = api_client()
        await api.adjust_reward_points("111", [67890, "67892"], -2)
        api._request.assert_awaited_once_with(
            "POST", "/api/frames/111/reward_points",
            json_body={"category_ids": ["67890", "67892"], "points": -2},
        )

    def test_services_yaml_fields(self):
        for name in ("add_stars", "remove_stars"):
            with self.subTest(service=name):
                self.assertEqual(set(service_fields(name)), {"stars", "who", "category_ids", "frame_id"})


if __name__ == "__main__":
    unittest.main()
