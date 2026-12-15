"""Meal helpers tolerate odd-but-200 shapes — no raw traceback on the sensor OR the get_meals service path.

Found by the #67 review: a row whose `attributes` is not a dict, a relationship whose `data` is a string,
non-iterable `instances`, an `included` entry without an id — each raised AttributeError/TypeError/KeyError
from a shared helper, and the service path had no mapping to SkylightAPIError.
"""
from __future__ import annotations

import ast
import unittest
from datetime import date, timedelta
from pathlib import Path

from test_get_meals import CATEGORIES, MEALS, FakeAPI, load_scope
from test_service_authorization import HomeAssistantError

PKG = Path(__file__).resolve().parents[1] / "custom_components/skylight"
HELPERS = {"_meal_when", "_meal_entries", "_meal_dates", "_all_meal_rows", "_meal_category_id", "_enrich_meal", "_meal_included_maps", "_meal_slots", "_rel_id", "_attrs_of"}


def load_helpers() -> dict:
    scope: dict = {}
    for node in ast.parse((PKG / "sensor.py").read_text(encoding="utf-8")).body:
        if isinstance(node, ast.FunctionDef) and node.name in HELPERS:
            exec(compile(ast.Module(body=[node], type_ignores=[]), str(PKG / "sensor.py"), "exec"), scope)  # noqa: S102
    assert HELPERS <= set(scope), sorted(HELPERS - set(scope))
    return scope


class HelperShapeTests(unittest.TestCase):
    def setUp(self):
        self.h = load_helpers()

    def test_dates_from_odd_instances(self):
        dates = self.h["_meal_dates"]
        self.assertEqual(dates({"instances": 5, "date": "2027-01-02"}), ["2027-01-02"])
        self.assertEqual(dates({"instances": ["2027-01-02", None, {"x": 1}, 7]}), ["2027-01-02"])
        self.assertEqual(dates({"instances": "2027-01-02"}), [])  # a bare string is not a list of dates
        self.assertEqual(dates(None), [])
        self.assertEqual(dates("text"), [])

    def test_when_from_odd_attributes(self):
        when = self.h["_meal_when"]
        self.assertEqual(when(None), "")
        self.assertEqual(when("text"), "")
        self.assertEqual(when({"date": "2027-01-02"}), "2027-01-02")

    def test_category_id_from_odd_relationships(self):
        cat = self.h["_meal_category_id"]
        self.assertIsNone(cat({"relationships": "x"}))
        self.assertIsNone(cat({"relationships": None}))
        self.assertIsNone(cat({"relationships": {"meal_category": "x"}}))
        self.assertIsNone(cat({"relationships": {"meal_category": {"data": "1234567"}}}))
        self.assertIsNone(cat({"relationships": {"meal_category": {"data": ["1234567"]}}}))
        self.assertIsNone(cat({"relationships": {"meal_category": {"data": None}}}))
        self.assertEqual(cat({"relationships": {"meal_category": {"data": {"id": "1234567"}}}}), "1234567")
        self.assertIsNone(cat("not a dict"))

    def test_enrich_from_odd_rows(self):
        enrich = self.h["_enrich_meal"]
        base = enrich({"id": "1", "attributes": None, "relationships": None}, {}, {})
        self.assertEqual(base["id"], "1")
        self.assertIsNone(base["category_id"])
        enrich({"id": "1", "attributes": "text", "relationships": {"meal_recipe": {"data": ["x"]}}}, {}, {})
        cats, recipes = self.h["_meal_included_maps"]({"meals_included": [
            {"type": "meal_category"},  # no id
            {"type": "meal_category", "id": "1234567", "attributes": None},
            {"type": "meal_recipe", "id": "7654321", "attributes": "text"},
            "junk",
        ]})
        self.assertEqual(set(cats), {"1234567"})
        self.assertEqual(set(recipes), {"7654321"})
        row = enrich({"id": "1", "attributes": {}, "relationships": {
            "meal_category": {"data": {"id": "1234567"}}, "meal_recipe": {"data": {"id": "7654321"}}}}, cats, recipes)
        self.assertEqual(row["category"], "Other")
        self.assertIsNone(row["recipe_title"])

    def test_slots_from_odd_categories(self):
        slots = self.h["_meal_slots"]
        self.assertEqual(slots({"meal_categories": "x"}), [])
        self.assertEqual(slots({"meal_categories": {"data": "x"}}), [])
        self.assertEqual(slots({"meal_categories": {"data": [{"id": "1", "attributes": "x"}, "junk"]}}), [])
        self.assertEqual(slots({"meal_categories": None}), [])

    def test_rows_from_odd_meals(self):
        rows = self.h["_all_meal_rows"]
        out = rows({"meals": {"data": [{"id": "1", "attributes": None}, "x", {"attributes": {"instances": "x"}}, {"id": "2", "attributes": {"instances": ["2027-03-03"]}}]}}, "2027-01-01", "2027-12-31")
        self.assertEqual([m["id"] for m, _ in out], ["2"])
        self.assertEqual(rows({"meals": "text"}, "2027-01-01", "2027-12-31"), [])
        self.assertEqual(rows({"meals": {"data": "text"}}, "2027-01-01", "2027-12-31"), [])


class ServiceShapeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.get_meals = load_scope()["_get_meals"]

    async def test_odd_rows_never_traceback_on_the_service_path(self):
        payload = {"data": [
            {"id": "1", "attributes": None, "relationships": None},
            {"id": "2", "attributes": "text"},
            {"id": "3", "attributes": {"instances": 5, "summary": "Odd"}, "relationships": {"meal_category": {"data": "1234567"}}},
            {"id": "4", "attributes": {"instances": ["2026-12-15"], "summary": "Fine"}, "relationships": {"meal_category": {"data": {"id": "1234567"}}}},
        ], "included": [{"type": "meal_category"}, {"type": "meal_recipe", "id": "7654321", "attributes": None}, "junk"]}
        out = await self.get_meals(FakeAPI(payload, categories={"data": "x"}), "f", {"start": date(2026, 12, 1), "end": date(2026, 12, 31)})
        self.assertEqual([m["id"] for m in out["meals"]], ["4"])
        self.assertEqual(out["by_date"], {"2026-12-15": 1})

    async def test_a_non_dict_categories_payload_degrades_without_a_traceback(self):
        for categories in ("x", None, ["a"], {"data": "x"}, {"data": [{"id": "1", "attributes": "x"}]}):
            with self.subTest(categories=categories):
                out = await self.get_meals(FakeAPI(MEALS, categories=categories), "f", {"start": date(2026, 12, 12), "end": date(2026, 12, 18)})
                self.assertEqual(len(out["meals"]), 3)
                # the enabled slots still count; the disabled one reads as whatever the frame still told us
                # only what `included` still labels is known: Dinner is in it, the rest read as Other
                self.assertEqual(out["by_slot"].get("Dinner"), 1)
                self.assertEqual(sum(out["by_slot"].values()), 3)

    async def test_a_disabled_slot_reads_consistently(self):
        api = FakeAPI(MEALS, CATEGORIES)
        out = await self.get_meals(api, "f", {"start": date(2026, 12, 14), "end": date(2026, 12, 14)})
        snack = out["meals"][0]
        self.assertEqual((snack["slot"], snack["category"]), ("Snack", "Snack"))

    async def test_a_range_over_a_year_is_refused_before_any_request(self):
        api = FakeAPI(MEALS)
        with self.assertRaises(HomeAssistantError) as ctx:
            await self.get_meals(api, "f", {"start": date(2026, 1, 1), "end": date(2026, 1, 1) + timedelta(days=400)})
        self.assertIn("year", str(ctx.exception))
        self.assertEqual(api.calls, [])

    async def test_a_year_exactly_is_allowed(self):
        api = FakeAPI(MEALS)
        await self.get_meals(api, "f", {"start": date(2026, 1, 1), "end": date(2026, 1, 1) + timedelta(days=366)})
        self.assertEqual(len(api.calls), 2)


class InventoryTests(unittest.TestCase):
    def test_get_meals_is_removed_on_unload(self):
        from test_service_authorization import load_exact_nodes

        scope = load_exact_nodes()
        self.assertIn("get_meals", scope["_ALL_SERVICES"])


if __name__ == "__main__":
    unittest.main()
