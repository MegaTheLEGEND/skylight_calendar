"""A zero reward balance renders as 0, not unknown.

The reward sensor resolved balances through ``or`` chains: a legitimate
``current_point_balance`` of 0 is falsy, so a member with exactly zero stars
fell through every fallback and the sensor showed ``unknown``. Resolution now
uses the first PRESENT value; only a genuinely absent balance is None.

Run from the repository root: python -m unittest discover -s tests -v
"""
from __future__ import annotations

import ast
import unittest
from pathlib import Path
from types import SimpleNamespace as NS

PKG = Path(__file__).resolve().parents[1] / "custom_components/skylight"


def load_native_value():
    tree = ast.parse((PKG / "sensor.py").read_text(encoding="utf-8"))
    node = None
    helper = None
    for cls in tree.body:
        if isinstance(cls, ast.ClassDef) and cls.name == "SkylightRewardPointsSensor":
            for item in cls.body:
                if isinstance(item, ast.FunctionDef) and item.name == "native_value":
                    node = item
    for n in tree.body:
        if isinstance(n, ast.FunctionDef) and n.name == "_pick":
            helper = n
    assert node is not None and helper is not None
    future = ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0)
    module = ast.fix_missing_locations(ast.Module(body=[future, helper, node], type_ignores=[]))
    scope: dict = {}
    exec(compile(module, str(PKG / "sensor.py"), "exec"), scope)
    prop = scope["native_value"]
    return prop.fget if isinstance(prop, property) else prop


class RewardBalanceTests(unittest.TestCase):
    def setUp(self):
        self.native_value = load_native_value()

    def _sensor(self, data, category_id="c1"):
        return NS(coordinator=NS(data={"reward_points": data}), _category_id=category_id)

    def test_zero_balance_data_shape(self):
        ent = self._sensor([{"category_id": "c1", "current_point_balance": 0}])
        self.assertEqual(self.native_value(ent), 0)

    def test_balance_fallback_when_primary_absent(self):
        ent = self._sensor([{"category_id": "c1", "balance": 5}])
        self.assertEqual(self.native_value(ent), 5)

    def test_zero_balance_attributes_shape(self):
        ent = self._sensor([{
            "attributes": {"points": 0},
            "relationships": {"category": {"data": {"id": "c1"}}},
        }])
        self.assertEqual(self.native_value(ent), 0)

    def test_absent_balance_is_none(self):
        ent = self._sensor([{"category_id": "c1"}])
        self.assertIsNone(self.native_value(ent))

    def test_no_matching_entry_is_none(self):
        ent = self._sensor([{"category_id": "other", "current_point_balance": 9}])
        self.assertIsNone(self.native_value(ent))


if __name__ == "__main__":
    unittest.main()
