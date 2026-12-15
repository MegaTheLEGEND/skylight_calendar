"""_parse_events tolerates a JSON:API payload whose ``data`` is explicitly null.

``raw_events.get("data", [])`` returns ``None`` — not ``[]`` — when the key
exists with a null value, so a 200-with-null payload used to crash the parse
loop mid-iteration and take the whole calendar view down with it.

Run from the repository root: python -m unittest discover -s tests -v
"""
from __future__ import annotations

import ast
import unittest
from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace as NS

PKG = Path(__file__).resolve().parents[1] / "custom_components/skylight"


class CalendarEvent(NS):
    pass


def load_parse_events():
    tree = ast.parse((PKG / "calendar.py").read_text(encoding="utf-8"))
    nodes = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in {"_parse_events", "_rrule_body"}]
    future = ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0)
    module = ast.fix_missing_locations(ast.Module(body=[future, *nodes], type_ignores=[]))
    scope = {
        "CalendarEvent": CalendarEvent,
        "date": date,
        "datetime": datetime,
        "_parse_wire_datetime": lambda value: datetime.fromisoformat(value),
        "_to_all_day": lambda start, end: (start.date(), end.date()),
    }
    exec(compile(module, str(PKG / "calendar.py"), "exec"), scope)
    return scope["_parse_events"]


class ParseDataNullTests(unittest.TestCase):
    def setUp(self):
        self.parse = load_parse_events()

    def test_explicit_null_data_yields_empty_list(self):
        self.assertEqual(self.parse({"data": None}), [])

    def test_missing_data_yields_empty_list(self):
        self.assertEqual(self.parse({}), [])

    def test_normal_payload_still_parses(self):
        raw = {"data": [{"attributes": {
            "summary": "Advent",
            "starts_at": "2026-12-01T00:00:00.000-06:00",
            "ends_at": "2026-12-25T00:00:00.000-06:00",
        }}]}
        events = self.parse(raw)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].summary, "Advent")


if __name__ == "__main__":
    unittest.main()
