"""skylight.get_rewards lists rewards with the IDs skylight.redeem_reward needs.

Run from the repository root: python -m unittest discover -s tests -v
"""
from __future__ import annotations

import asyncio
from datetime import datetime
from types import SimpleNamespace as NS
import unittest
from zoneinfo import ZoneInfo

from test_service_authorization import load_exact_nodes

TZ = ZoneInfo("America/Chicago")
NOW = datetime(2026, 12, 6, 12, 0, tzinfo=TZ)


def reward(rid, name, points, category, redeemed_at=None, respawn=False, shape="category"):
    rel = (
        {"category": {"data": {"id": category, "type": "category"}}}
        if shape == "category"
        else {"categories": {"data": [{"id": category, "type": "category"}]}}
    )
    return {
        "id": rid,
        "attributes": {"name": name, "point_value": points, "emoji_icon": "⭐",
                       "redeemed_at": redeemed_at, "respawn_on_redemption": respawn},
        "relationships": rel,
    }


class FakeAPI:
    def __init__(self):
        self.windows = []

    async def get_categories(self, frame_id):
        return {"data": [
            {"id": "11", "attributes": {"label": "Amelia", "linked_to_profile": True}},
            {"id": "12", "attributes": {"label": "Zachariah", "linked_to_profile": True}},
        ]}

    async def get_rewards(self, frame_id, redeemed_at_min=None, redeemed_at_max=None):
        self.windows.append((redeemed_at_min, redeemed_at_max))
        return {"data": [
            reward(3, "Trampoline", 1000, "12"),
            reward(1, "Ice Cream", 10, "12", respawn=True),
            reward(2, "Ice Cream", 10, "11", respawn=True, shape="categories"),
            reward(4, "Lego", 100, "11", redeemed_at="2026-12-01T10:00:00-06:00"),
        ]}


class GetRewardsTests(unittest.TestCase):
    def setUp(self):
        self.scope = load_exact_nodes()
        self.scope["dt_util"] = NS(now=lambda: NOW, get_default_time_zone=lambda: TZ)
        self.api = FakeAPI()

    def act(self, **data):
        return asyncio.run(self.scope["_get_rewards"](self.api, "f1", data))["rewards"]

    def test_lists_open_rewards_by_member_then_cost(self):
        out = self.act()
        self.assertEqual([(r["who"], r["name"]) for r in out],
                         [("Amelia", "Ice Cream"), ("Zachariah", "Ice Cream"), ("Zachariah", "Trampoline")])
        self.assertEqual(out[0], {
            "reward_id": "2", "name": "Ice Cream", "point_value": 10, "emoji": "⭐", "description": "",
            "category_id": "11", "who": "Amelia", "redeemed": False, "redeemed_at": None,
            "stays_available": True,
        })
        self.assertEqual(self.api.windows, [(None, None)])

    def test_filters_by_member_prefix_and_name(self):
        self.assertEqual([r["reward_id"] for r in self.act(who="zach")], ["1", "3"])
        self.assertEqual([r["reward_id"] for r in self.act(query="tramp")], ["3"])

    def test_include_redeemed_asks_for_the_last_30_days(self):
        out = self.act(include_redeemed=True)
        self.assertIn(("4", True), [(r["reward_id"], r["redeemed"]) for r in out])
        start, end = self.api.windows[-1]
        self.assertEqual(end, NOW.isoformat())
        self.assertEqual(datetime.fromisoformat(end) - datetime.fromisoformat(start),
                         self.scope["REDEEMED_WINDOW"])

    def test_registered_as_response_only_action(self):
        self.assertIn("get_rewards", self.scope["_ALL_SERVICES"])
        self.assertNotIn("get_rewards", {name for name, *_ in self.scope["_WRITE_SERVICES"]})


if __name__ == "__main__":
    unittest.main()
