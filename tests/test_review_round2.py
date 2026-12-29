"""Regression tests for the second HACS default review round (#15502).

1. Meal slots come from the frame: Skylight assigns different category IDs per
   account, so hardcoded ones left the slot sensors empty on any other household.
2. The latest photo re-renders when a new photo arrives: HA's ImageEntity serves
   cached bytes forever unless the cache is cleared when the URL changes.
3. A partial OAuth token response never puts a token in an exception message.

Run: python -m unittest discover -s tests -v
"""
from __future__ import annotations

import ast
import importlib.util
import types
import sys
import re
import unittest
from pathlib import Path
from types import SimpleNamespace as NS

ROOT = Path(__file__).resolve().parents[1]
PKG = ROOT / "custom_components/skylight"


def load_const():
    pkg = types.ModuleType("skylight_const_pkg_r2")
    pkg.__path__ = [str(PKG)]  # const.py re-exports the wire constants from lib/, a sibling package
    sys.modules[pkg.__name__] = pkg
    spec = importlib.util.spec_from_file_location(f"{pkg.__name__}.const", PKG / "const.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def load_functions(path: Path, names: set[str], scope: dict) -> dict:
    """Exec the named top-level functions (or methods, by name) from ``path``."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name in names:
            code = compile(ast.Module(body=[node], type_ignores=[]), path.name, "exec")
            exec(code, scope)
            found.add(node.name)
    assert found == names, f"missing from {path.name}: {sorted(names - found)}"
    return scope


def other_account_categories() -> dict:
    """The shape ``get_meal_categories`` returns — IDs from a different account."""
    return {
        "data": [
            {"id": "7000003", "type": "meal_category",
             "attributes": {"label": "Dinner", "position": 2}},
            {"id": "7000001", "type": "meal_category",
             "attributes": {"label": "Breakfast", "position": 0}},
            {"id": "7000002", "type": "meal_category",
             "attributes": {"label": "Lunch", "position": 1}},
        ]
    }


class MealSlotsTests(unittest.TestCase):
    def setUp(self):
        self.scope = load_functions(
            PKG / "sensor.py",
            {"_meal_slots", "_meal_slot_names", "_enrich_meal", "_meal_when", "_rel_id", "_attrs_of"},
            {},
        )

    def test_slots_come_from_the_frame_with_its_own_ids(self):
        slots = self.scope["_meal_slots"]({"meal_categories": other_account_categories()})
        # Ordered by the frame's position, not by ID or by our constants.
        self.assertEqual(
            slots, [("7000001", "Breakfast"), ("7000002", "Lunch"), ("7000003", "Dinner")]
        )
        self.assertEqual(self.scope["_meal_slot_names"]({"meal_categories": other_account_categories()})["7000003"], "Dinner")

    def test_no_slots_at_all_without_a_frame_list(self):
        # Deliberately no hard-coded fallback: those IDs would be one
        # household's and dead sensors everywhere else (D2, 2026-12-15).
        for data in ({}, {"meal_categories": None}, {"meal_categories": {"data": []}},
                     {"meal_categories": {"data": [{"id": "", "attributes": {"label": "X"}}]}}):
            with self.subTest(data=data):
                self.assertEqual(self.scope["_meal_slots"](data), [])
                self.assertEqual(self.scope["_meal_slot_names"](data), {})
        # The integration no longer ships any household's meal-slot ID.
        self.assertNotIn("MEAL_CATEGORY_NAMES", (PKG / "const.py").read_text(encoding="utf-8"))

    def test_a_meal_without_slot_names_falls_back_to_other(self):
        enrich = self.scope["_enrich_meal"]
        meal = {"id": "1", "attributes": {"summary": "Tacos"},
                "relationships": {"meal_category": {"data": {"id": "7000003"}}}}
        for slot_names in (None, {}):
            with self.subTest(slot_names=slot_names):
                self.assertEqual(enrich(meal, {}, {}, slot_names)["category"], "Other")

    def test_a_slot_disabled_in_the_app_gets_no_sensor(self):
        # Wire shape (2026-12-15): each category carries `enabled`. A household
        # that turns a slot off in the Skylight app must not get an always-none
        # sensor for it. Only an explicit False disables; a missing flag means
        # enabled (parity with older payload shapes).
        cats = other_account_categories()
        cats["data"].append({"id": "7000004", "type": "meal_category",
                             "attributes": {"label": "Snack", "position": 3, "enabled": False}})
        cats["data"][0]["attributes"]["enabled"] = True  # explicit True is fine
        cats["data"][1].pop("attributes")  # malformed entry: skipped as before
        cats["data"][1] = {"id": "7000001", "type": "meal_category",
                           "attributes": {"label": "Breakfast", "position": 0}}  # no flag: enabled
        slots = self.scope["_meal_slots"]({"meal_categories": cats})
        self.assertEqual(slots, [("7000001", "Breakfast"), ("7000002", "Lunch"), ("7000003", "Dinner")])
        self.assertNotIn("7000004", self.scope["_meal_slot_names"]({"meal_categories": cats}))

    def test_only_disabled_slots_means_no_sensors(self):
        cats = {"data": [{"id": "1", "type": "meal_category", "attributes": {"label": "X", "position": 0, "enabled": False}}]}
        self.assertEqual(self.scope["_meal_slots"]({"meal_categories": cats}), [])

    def test_meals_filing_into_a_disabled_slot_read_as_other(self):
        cats = {"data": [{"id": "1", "type": "meal_category", "attributes": {"label": "Snack", "position": 0, "enabled": False}}]}
        names = self.scope["_meal_slot_names"]({"meal_categories": cats})
        meal = {"id": "9", "attributes": {"summary": "Chips"}, "relationships": {"meal_category": {"data": {"id": "1"}}}}
        self.assertEqual(self.scope["_enrich_meal"](meal, {}, {}, names)["category"], "Other")

    def test_meal_category_resolves_through_the_frame_slots(self):
        enrich = self.scope["_enrich_meal"]
        meal = {"id": "1", "attributes": {"summary": "Tacos"},
                "relationships": {"meal_category": {"data": {"id": "7000003"}}}}
        names = self.scope["_meal_slot_names"]({"meal_categories": other_account_categories()})
        self.assertEqual(enrich(meal, {}, {}, names)["category"], "Dinner")
        # Without the frame's list the same meal can only be "Other" — the bug.
        self.assertEqual(enrich(meal, {}, {})["category"], "Other")


class LatestPhotoCacheTests(unittest.TestCase):
    """`_sync_url` must clear HA's `_cached_image` whenever the photo changes."""

    def setUp(self):
        self.scope = load_functions(
            PKG / "image.py", {"_sync_url"}, {"dt_util": NS(utcnow=lambda: "NOW")}
        )
        self.sync = self.scope["_sync_url"]

    def entity(self, items, current_url=None, cached="CACHED-BYTES"):
        return NS(
            _latest=lambda: (items[0] if items else None),
            _attr_image_url=None,
            _current_url=current_url,
            _cached_image=cached,
        )

    def test_new_photo_clears_the_cache(self):
        ent = self.entity([{"attributes": {"asset_url": "https://x/2.jpg"}}], current_url="https://x/1.jpg")
        self.sync(ent)
        self.assertIsNone(ent._cached_image)
        self.assertEqual(ent._attr_image_url, "https://x/2.jpg")
        self.assertEqual(ent._attr_image_last_updated, "NOW")

    def test_unchanged_photo_keeps_the_cache(self):
        # Same URL: no needless re-download of bytes HA already holds.
        ent = self.entity([{"attributes": {"asset_url": "https://x/1.jpg"}}], current_url="https://x/1.jpg")
        self.sync(ent)
        self.assertEqual(ent._cached_image, "CACHED-BYTES")
        self.assertEqual(ent._attr_image_url, "https://x/1.jpg")

    def test_photo_removed_clears_the_cache(self):
        ent = self.entity([], current_url="https://x/1.jpg")
        self.sync(ent)
        self.assertIsNone(ent._cached_image)
        self.assertIsNone(ent._attr_image_url)


class TokenRedactionTests(unittest.TestCase):
    def test_no_token_response_is_embedded_in_exception_text(self):
        src = (PKG / "lib" / "skylight_api" / "client.py").read_text(encoding="utf-8")
        self.assertNotIn("{data}", src)
        self.assertEqual(src.count("(keys: {sorted(data)"), 3)  # the vendored client guards one more site

    def test_token_values_never_reach_config_flow_logs(self):
        # The config flow logs the exception text verbatim, so keeping tokens
        # out of the messages (above) is what keeps them out of the log.
        self.assertIn("_LOGGER.warning(\"OAuth code exchange failed: %s\", err)", (PKG / "config_flow.py").read_text(encoding="utf-8"))


class SlotIdDocsTests(unittest.TestCase):
    def test_slot_sensor_exposes_its_category_id(self):
        self.assertIn('"category_id": self._category_id', (PKG / "sensor.py").read_text(encoding="utf-8"))

    def test_examples_no_longer_cite_one_accounts_ids(self):
        services = (PKG / "services.yaml").read_text(encoding="utf-8")
        self.assertNotIn("9115870", services)
        self.assertNotIn("9115872", services)
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertNotIn('meal_category_id: "9115872"', readme)
        self.assertIn("IDs differ per account", readme)
        # Not in code either: the former fallback meal-slot IDs were one
        # household's (D2, 2026-12-15) and must not come back.
        for path in PKG.glob("*.py"):
            with self.subTest(path=path.name):
                self.assertNotRegex(path.read_text(encoding="utf-8"), r"\b911587[0-9]\b")

    def test_id_examples_use_the_placeholder_convention(self):
        # Record IDs (frames, members, slots, recipes) are per-account values;
        # examples must never carry a real one from any household. The guard
        # covers every shape an example can take: a bare ID, a list-valued
        # field (category_ids, who) written as a list or as a JSON-looking
        # string, and a composite ID (chore_id = "<id>-<date>").
        import json

        import yaml

        def id_tokens(example):
            """Every digit-run in ``example`` that stands for a record ID."""
            if isinstance(example, (list, tuple)):
                found = []
                for item in example:
                    found.extend(id_tokens(item))
                return found
            if not isinstance(example, str):
                return []
            text = example.strip()
            if text.startswith("["):
                try:
                    return id_tokens(json.loads(text))
                except ValueError:
                    pass
            if re.fullmatch(r"\d{6,}", text):
                return [text]
            m = re.fullmatch(r"(\d{6,})-\d{4}-\d{2}-\d{2}", text)  # chore uid: <id>-<date>
            if m:
                return [m.group(1)]
            return []

        offenders = []
        sources = {"services.yaml": (PKG / "services.yaml").read_text(encoding="utf-8")}
        for name in ("strings.json", "translations/en.json"):
            path = PKG / name
            if path.exists():
                sources[name] = path.read_text(encoding="utf-8")
        for source, text in sources.items():
            services = json.loads(text) if source.endswith(".json") else yaml.safe_load(text)
            for service, spec in (services or {}).items():
                for field, fspec in ((spec or {}).get("fields") or {}).items():
                    if not isinstance(fspec, dict):
                        continue
                    id_field = str(field).endswith("_id") or str(field).endswith("_ids") or field in ("who", "assignees")
                    for token in id_tokens(fspec.get("example")):
                        if id_field and token != "1234567":
                            offenders.append(f"{source}:{service}.{field}={token}")
                        elif not id_field and token.isdigit() and len(token) >= 8:
                            offenders.append(f"{source}:{service}.{field} looks like an ID ({token}) but is not an ID field")
        # README: list-shaped examples in documentation must follow the same rule
        readme = (PKG.parent.parent / "README.md").read_text(encoding="utf-8")
        for lineno, line in enumerate(readme.splitlines(), 1):
            for m in re.finditer(r"\[\s*([^\]]*?)\s*\]", line):
                for token in id_tokens("[" + m.group(1) + "]"):
                    if token != "1234567":
                        offenders.append(f"README.md:{lineno} list example uses {token}")
        self.assertEqual(offenders, [], f"non-placeholder ID example(s): {offenders}")


if __name__ == "__main__":
    unittest.main()
