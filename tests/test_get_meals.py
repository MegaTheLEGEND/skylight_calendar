"""F4 — ``skylight.get_meals``: a ranged read of planned meals (response service).

The ``all_meals`` sensor stays the fixed-window summary; this service answers
"what's planned between these two dates" with the same row shape the sensor
exposes, so templates written against one work against the other.

Methods are loaded from the real source by AST, as the rest of the suite does.
"""

from __future__ import annotations

import ast
import unittest
from collections.abc import Mapping
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace as NS
from typing import Any

from test_api_http import load_api_module
from test_service_authorization import HomeAssistantError

PKG = Path(__file__).resolve().parents[1] / "custom_components/skylight"
SENSOR_HELPERS = {
    "_meal_when", "_meal_entries", "_meal_dates", "_all_meal_rows",
    "_meal_category_id", "_enrich_meal", "_meal_included_maps", "_meal_slots", "_rel_id", "_attrs_of",
}


def load_scope() -> dict:
    scope: dict = {}
    tree = ast.parse((PKG / "sensor.py").read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name in SENSOR_HELPERS:
            exec(compile(ast.Module(body=[node], type_ignores=[]), str(PKG / "sensor.py"), "exec"), scope)  # noqa: S102
    missing = SENSOR_HELPERS - set(scope)
    assert not missing, f"sensor helpers missing: {sorted(missing)}"
    api = load_api_module()
    scope.update(
        _data_rows=api._data_rows, SkylightAPIError=api.SkylightAPIError, _GET_MEALS_MAX_DAYS=366,
        HomeAssistantError=HomeAssistantError,
        dt_util=NS(now=lambda: datetime(2026, 12, 15, 12, 0), get_default_time_zone=lambda: "UTC"),
        date=date, timedelta=timedelta, Mapping=Mapping, Any=Any,
    )
    init = ast.parse((PKG / "__init__.py").read_text(encoding="utf-8"))
    for node in init.body:
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "_get_meals":
            exec(compile(ast.Module(body=[node], type_ignores=[]), str(PKG / "__init__.py"), "exec"), scope)  # noqa: S102
    assert "_get_meals" in scope, "_get_meals missing from __init__.py"
    return scope


class FakeAPI:
    def __init__(self, meals: Any, categories: Any | None = None):
        self.meals = meals
        self.categories = categories if categories is not None else CATEGORIES
        self.calls: list[tuple] = []

    async def get_meals(self, frame_id: str, date_min: str, date_max: str) -> dict:
        self.calls.append(("meals", frame_id, date_min, date_max))
        return self.meals

    async def get_meal_categories(self, frame_id: str) -> dict:
        self.calls.append(("categories", frame_id))
        return self.categories


CATEGORIES = {"data": [
    {"id": "1234567", "attributes": {"label": "Dinner", "enabled": True, "position": 2}},
    {"id": "1234568", "attributes": {"label": "Breakfast", "enabled": True, "position": 0}},
    {"id": "1234569", "attributes": {"label": "Snack", "enabled": False, "position": 3}},
]}

MEALS = {
    "data": [
        {"id": "1", "attributes": {"summary": "Pasta", "instances": ["2026-12-15"]},
         "relationships": {"meal_category": {"data": {"id": "1234567"}}, "meal_recipe": {"data": {"id": "7654321"}}}},
        {"id": "2", "attributes": {"summary": "Oats", "instances": ["2026-12-16", "2026-12-13"]},
         "relationships": {"meal_category": {"data": {"id": "1234568"}}}},
        {"id": "3", "attributes": {"summary": "Turkey", "instances": ["2026-12-25"]},
         "relationships": {"meal_category": {"data": {"id": "1234567"}}}},
        {"id": "4", "attributes": {"summary": "Chips", "instances": ["2026-12-14"]},
         "relationships": {"meal_category": {"data": {"id": "1234569"}}}},
    ],
    "included": [
        {"type": "meal_category", "id": "1234567", "attributes": {"label": "Dinner"}},
        {"type": "meal_recipe", "id": "7654321", "attributes": {"summary": "Pasta", "description": "Boil 10 min"}},
    ],
}


class GetMealsHandlerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.get_meals = load_scope()["_get_meals"]

    async def test_rows_in_the_requested_range_with_slot_recipe_and_counts(self):
        api = FakeAPI(MEALS)
        out = await self.get_meals(api, "frame-1", {"start": date(2026, 12, 12), "end": date(2026, 12, 18)})
        self.assertEqual(api.calls[0], ("meals", "frame-1", "2026-12-12", "2026-12-18"))
        self.assertEqual(api.calls[1][0], "categories")
        self.assertEqual([(m["id"], m["dates"], m["slot"]) for m in out["meals"]], [
            ("2", ["2026-12-13", "2026-12-16"], "Breakfast"),
            ("4", ["2026-12-14"], "Snack"),
            ("1", ["2026-12-15"], "Dinner"),
        ])
        dinner = out["meals"][2]
        self.assertEqual(dinner["summary"], "Pasta")
        self.assertEqual(dinner["recipe_id"], "7654321")
        self.assertEqual(dinner["recipe_title"], "Pasta")
        self.assertEqual(dinner["recipe_description"], "Boil 10 min")
        self.assertEqual(dinner["category"], "Dinner")
        self.assertEqual(out["by_slot"], {"Breakfast": 1, "Dinner": 1, "Snack": 1})
        self.assertEqual(out["by_date"], {"2026-12-13": 1, "2026-12-14": 1, "2026-12-15": 1, "2026-12-16": 1})
        self.assertEqual(set(out), {"meals", "by_slot", "by_date"})

    async def test_a_disabled_slot_still_reads_as_its_label(self):
        # the frame's own labels come from the categories call; a disabled slot is a real label
        api = FakeAPI(MEALS)
        out = await self.get_meals(api, "f", {"start": date(2026, 12, 14), "end": date(2026, 12, 14)})
        self.assertEqual([m["slot"] for m in out["meals"]], ["Snack"])

    async def test_default_range_is_today_through_six_days(self):
        api = FakeAPI(MEALS)
        await self.get_meals(api, "f", {})
        self.assertEqual(api.calls[0], ("meals", "f", "2026-12-15", "2026-12-21"))

    async def test_end_before_start_is_refused_before_any_request(self):
        api = FakeAPI(MEALS)
        with self.assertRaises(HomeAssistantError):
            await self.get_meals(api, "f", {"start": date(2026, 12, 18), "end": date(2026, 12, 12)})
        self.assertEqual(api.calls, [])

    async def test_slot_filter_matches_a_label_case_insensitively(self):
        api = FakeAPI(MEALS)
        out = await self.get_meals(api, "f", {"start": date(2026, 12, 12), "end": date(2026, 12, 18), "slot": " DINNER "})
        self.assertEqual([m["id"] for m in out["meals"]], ["1"])
        self.assertEqual(out["by_slot"], {"Breakfast": 0, "Dinner": 1, "Snack": 0})
        self.assertEqual(out["by_date"], {"2026-12-15": 1})

    async def test_a_meal_without_any_in_range_date_is_skipped(self):
        api = FakeAPI(MEALS)
        out = await self.get_meals(api, "f", {"start": date(2026, 12, 19), "end": date(2026, 12, 24)})
        self.assertEqual(out["meals"], [])
        self.assertEqual(out["by_date"], {})

    async def test_a_malformed_collection_is_an_api_error_not_a_traceback(self):
        for bad in ({"data": "nope"}, ["a", "b"], None, "x"):
            with self.subTest(payload=bad):
                api = FakeAPI(bad)
                with self.assertRaises(self.scope_error()):
                    await self.get_meals(api, "f", {"start": date(2026, 12, 12), "end": date(2026, 12, 18)})

    async def test_an_odd_included_list_is_ignored(self):
        api = FakeAPI({"data": MEALS["data"], "included": "garbage"})
        out = await self.get_meals(api, "f", {"start": date(2026, 12, 12), "end": date(2026, 12, 18)})
        self.assertEqual(len(out["meals"]), 3)
        self.assertIsNone(out["meals"][2]["recipe_title"])

    def scope_error(self):
        return load_api_module().SkylightAPIError


class SchemaAndRegistrationTests(unittest.TestCase):
    def test_schema_fields(self):
        src = (PKG / "__init__.py").read_text(encoding="utf-8")
        tree = ast.parse(src)
        node = next(n for n in tree.body if isinstance(n, ast.Assign) and getattr(n.targets[0], "id", "") == "GET_MEALS_SCHEMA")
        keys = {a.args[0].value for a in ast.walk(node.value) if isinstance(a, ast.Call) and getattr(a.func, "attr", "") in ("Required", "Optional")}
        self.assertEqual(keys, {"start", "end", "slot"})
        self.assertTrue(hasattr(load_api_module(), "_data_rows"))

    def test_registered_as_a_response_service(self):
        src = (PKG / "__init__.py").read_text(encoding="utf-8")
        self.assertIn("SERVICE_GET_MEALS", src)
        tree = ast.parse(src)
        regs = [
            n for n in ast.walk(tree)
            if isinstance(n, ast.Call) and getattr(n.func, "attr", "") == "async_register"
            and any(getattr(a, "id", "") == "SERVICE_GET_MEALS" for a in n.args)
        ]
        self.assertEqual(len(regs), 1)
        self.assertEqual(regs[0].keywords[0].arg, "schema")
        self.assertEqual(regs[0].keywords[0].value.id, "GET_MEALS_SCHEMA")
        self.assertEqual(regs[0].keywords[1].value.attr, "ONLY")  # supports_response=SupportsResponse.ONLY


if __name__ == "__main__":
    unittest.main()
