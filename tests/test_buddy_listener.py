"""The buddy update listener is registered through entry.async_on_unload.

The old registration (a bare coordinator.async_add_listener) leaked: the
callback kept firing on every buddy poll after each unload/reload, keeping
entity objects alive past their platform. Registration now goes through
entry.async_on_unload so HA tears it down with the entry.

Run from the repository root: python -m unittest discover -s tests -v
"""
from __future__ import annotations

import ast
import unittest
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace as NS

PKG = Path(__file__).resolve().parents[1] / "custom_components/skylight"


def load_add_new_entities():
    tree = ast.parse((PKG / "buddy.py").read_text(encoding="utf-8"))
    nodes = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "add_new_entities"]
    future = ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0)
    module = ast.fix_missing_locations(ast.Module(body=[future, *nodes], type_ignores=[]))
    scope = {"Callable": Callable}
    exec(compile(module, str(PKG / "buddy.py"), "exec"), scope)
    return scope["add_new_entities"]


class BuddyListenerTests(unittest.TestCase):
    def test_listener_registered_via_on_unload(self):
        add_new_entities = load_add_new_entities()
        added, unloaded, listener_box = [], [], {}

        coordinator = NS(
            data={"d1": {"alarms": ["a1"]}},
            async_add_listener=lambda cb: listener_box.update(fn=cb) or cb,
        )
        entry = NS(async_on_unload=lambda cb: unloaded.append(cb))
        factory: Callable[[str, str | None], list] = lambda did, aid: [f"{did}/{aid}"]

        add_new_entities(entry, coordinator, added.append, factory)

        # Initial sweep added entities and the listener landed on on_unload.
        self.assertEqual(added, [["d1/None", "d1/a1"]])
        self.assertEqual(len(unloaded), 1)
        self.assertIs(unloaded[0], listener_box["fn"])

        # Firing the listener adds only NEW buddies/alarms.
        coordinator.data["d2"] = {"alarms": []}
        unloaded[0]()
        self.assertEqual(added[-1], ["d2/None"])


if __name__ == "__main__":
    unittest.main()
