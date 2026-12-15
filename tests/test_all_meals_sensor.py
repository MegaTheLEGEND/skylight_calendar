"""Offline tests for the All meals sensor's date logic.

Loads real AST nodes from custom_components/skylight/sensor.py with the same
exec-scope trick as the rest of the suite, so no Home Assistant import is
needed. The today sensors' date filter is `_meal_scheduled_for_today`; the
All meals sensor's window logic lives in `_meal_dates` + `_all_meal_rows`.
Run: python -m unittest discover -s tests -v
"""
from __future__ import annotations

import ast
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SENSOR = ROOT / "custom_components/skylight/sensor.py"

HELPERS = {"_meal_when", "_meal_entries", "_meal_dates", "_all_meal_rows", "_rel_id", "_attrs_of"}

START, END = "2026-12-12", "2026-12-18"


def load_meal_helpers() -> dict:
    tree = ast.parse(SENSOR.read_text(encoding="utf-8"))
    scope: dict = {}
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name in HELPERS:
            code = compile(ast.Module(body=[node], type_ignores=[]), str(SENSOR), "exec")
            exec(code, scope)
    missing = HELPERS - set(scope)
    assert not missing, f"helpers missing from sensor.py: {sorted(missing)}"
    return scope


def meal(id_: str, **attrs) -> dict:
    return {"id": id_, "attributes": attrs}


def data(meals: list[dict]) -> dict:
    # JSON:API envelope, the shape `get_meals` returns and the coordinator caches.
    return {"meals": {"data": meals}}


class AllMealsRowsTests(unittest.TestCase):
    def setUp(self):
        self.scope = load_meal_helpers()
        self.rows = self.scope["_all_meal_rows"]
        self.meal_dates = self.scope["_meal_dates"]

    def test_one_off_planned_meal_is_surfaced(self):
        # A dinner planned for a future day: single-element instances list.
        rows = self.rows(data([meal("1", summary="Pasta", instances=["2026-12-15"])]), START, END)
        self.assertEqual([(m["id"], d) for m, d in rows], [("1", ["2026-12-15"])])

    def test_recurring_meal_keeps_only_in_window_dates(self):
        rows = self.rows(
            data([meal("2", summary="Taco Tuesday", instances=["2026-12-01", "2026-12-13", "2026-12-19"])]),
            START, END,
        )
        self.assertEqual([d for _, d in rows], [["2026-12-13"]])

    def test_window_bounds_are_inclusive(self):
        rows = self.rows(
            data([meal("3", instances=[START, END])]), START, END
        )
        self.assertEqual([d for _, d in rows], [[START, END]])

    def test_legacy_date_field_fallback(self):
        rows = self.rows(data([meal("4", date="2026-12-14")]), START, END)
        self.assertEqual([d for _, d in rows], [["2026-12-14"]])

    def test_legacy_starts_at_fallback_truncates_time(self):
        rows = self.rows(data([meal("5", starts_at="2026-12-14T18:00:00-06:00")]), START, END)
        self.assertEqual([d for _, d in rows], [["2026-12-14"]])

    def test_undated_meals_are_skipped(self):
        rows = self.rows(data([meal("6", summary="mystery")]), START, END)
        self.assertEqual(rows, [])

    def test_duplicate_instances_dedupe(self):
        self.assertEqual(
            self.meal_dates({"instances": ["2026-12-15", "2026-12-15"]}),
            ["2026-12-15"],
        )

    def test_meal_dates_are_sorted(self):
        self.assertEqual(
            self.meal_dates({"instances": ["2026-12-17", "2026-12-13", "2026-12-15"]}),
            ["2026-12-13", "2026-12-15", "2026-12-17"],
        )

    def test_empty_and_missing_data(self):
        self.assertEqual(self.rows({}, START, END), [])
        self.assertEqual(self.rows({"meals": None}, START, END), [])
        self.assertEqual(self.rows({"meals": {"data": []}}, START, END), [])

    def test_out_of_window_meals_are_dropped(self):
        rows = self.rows(
            data([
                meal("7", instances=["2026-12-01"]),   # before the window
                meal("8", instances=["2026-12-25"]),   # after the window
            ]),
            START, END,
        )
        self.assertEqual(rows, [])
