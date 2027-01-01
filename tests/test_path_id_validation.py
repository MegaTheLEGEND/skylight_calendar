"""The service schemas validate record ids before they reach the client.

yarl resolves ``..`` when a URL is built from a string, so an id like
``../chores/1`` reaching a path turned a delete on one list into
``DELETE /api/frames/{fid}/chores/1``. The client refuses such ids twice
over — ``skylight_api._id`` at every call site and ``_request_once`` on the
finished path, whatever way the string was assembled — and the client's own
suite pins that contract (skylight-community/skylight-api,
``tests/unit/test_path_guard.py``, including the static source guard and its
mutant fixtures). This file carries the integration side: the service
schemas apply the same rule so users get a validation error instead of an
API one.

Run from the repository root: python -m unittest discover -s tests -v
"""
from __future__ import annotations

import ast
import types
import unittest
from pathlib import Path

import voluptuous as vol

ROOT = Path(__file__).resolve().parents[1]
PKG = ROOT / "custom_components" / "skylight"

TRAVERSALS = ("..", "../lists/42", "../../../frames/other/messages/1",
              "1/../..", "1?x=1", "1#frag", "a/b", "", "123\n")


def _cv_string(value):
    """Close stand-in for Home Assistant's ``cv.string``: None is invalid,
    anything else is coerced with ``str``."""
    if value is None:
        raise vol.Invalid("string value is None")
    return str(value)


def load_schemas(names):
    """Real voluptuous schemas from __init__.py, with ``cv.string`` stood in
    for by ``_cv_string`` above."""
    tree = ast.parse((PKG / "__init__.py").read_text(encoding="utf-8"))
    wanted = {"_FRAME_ID_FIELD", "_ID", *names}
    nodes = [n for n in tree.body if isinstance(n, ast.Assign)
             and any(isinstance(t, ast.Name) and t.id in wanted for t in n.targets)]
    found = {t.id for n in nodes for t in n.targets if isinstance(t, ast.Name)}
    assert found == wanted, f"missing from __init__.py: {sorted(wanted - found)}"
    scope = {"vol": vol, "cv": types.SimpleNamespace(string=_cv_string)}
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(PKG / "__init__.py"), "exec"), scope)
    return scope


def path_guard_offenders(source: str) -> list[str]:
    """Static check of how a module builds ``/api/`` paths.

    Flags: an f-string holding ``/api`` that interpolates an id-looking value
    (anything whose text contains ``_id``) not wrapped in ``_id(...)``; an
    ``/api`` literal built with ``+``, ``+=``, ``%``, ``str.join`` or
    ``.format`` — the client uses none of these, so they are refused outright. It
    cannot see an id renamed through an alias, or a template reached through a
    variable; ``_request_once`` is what covers those.
    """
    tree = ast.parse(source)
    offenders = []
    for node in ast.walk(tree):
        if isinstance(node, ast.JoinedStr):
            text = "".join(str(v.value) for v in node.values if isinstance(v, ast.Constant))
            if "/api" not in text:
                continue
            for part in node.values:
                if not isinstance(part, ast.FormattedValue):
                    continue
                wrapped = (isinstance(part.value, ast.Call) and isinstance(part.value.func, ast.Name)
                           and part.value.func.id == "_id")
                expr = ast.unparse(part.value)
                if not wrapped and "_id" in expr:
                    offenders.append(f"line {part.lineno}: {{{expr}}} in {text.strip()!r}")
        if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Mod)):
            for side in (node.left, node.right):
                if isinstance(side, ast.Constant) and isinstance(side.value, str) and "/api" in side.value:
                    offenders.append(f"line {node.lineno}: {type(node.op).__name__} on an /api literal")
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "join"
                and node.args and isinstance(node.args[0], (ast.List, ast.Tuple))):
            for elt in node.args[0].elts:
                if isinstance(elt, ast.Constant) and isinstance(elt.value, str) and "/api" in elt.value:
                    offenders.append(f"line {node.lineno}: str.join on an /api literal")
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "format"
                and isinstance(node.func.value, ast.Constant)
                and isinstance(node.func.value.value, str) and "/api" in node.func.value.value):
            offenders.append(f"line {node.lineno}: .format() on an /api literal")
    return offenders


class SchemaTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.s = load_schemas({"DELETE_LIST_SCHEMA", "DELETE_CHORE_SCHEMA", "DELETE_EVENT_SCHEMA",
                              "REDEEM_REWARD_SCHEMA", "ADD_RECIPE_TO_GROCERY_LIST_SCHEMA"})

    def test_path_ids_accept_real_id_shapes(self):
        ok = {"1234567", "12345-2026-11-11-1400", "abc_DEF-9"}
        cases = [
            ("DELETE_LIST_SCHEMA", "list_id"), ("DELETE_CHORE_SCHEMA", "chore_id"),
            ("DELETE_EVENT_SCHEMA", "event_id"), ("REDEEM_REWARD_SCHEMA", "reward_id"),
            ("ADD_RECIPE_TO_GROCERY_LIST_SCHEMA", "recipe_id"),
        ]
        for schema_name, field in cases:
            schema = self.s[schema_name]
            for value in ok:
                with self.subTest(schema=schema_name, value=value):
                    self.assertEqual(schema({field: value})[field], value)
            for value in TRAVERSALS:
                with self.subTest(schema=schema_name, value=value), self.assertRaises(vol.Invalid):
                    schema({field: value})

    def test_redeem_reward_category_id_is_also_an_id(self):
        # It goes into the body, not a path, but it is an id by name and
        # the same shape rule keeps the surface uniform.
        with self.assertRaises(vol.Invalid):
            self.s["REDEEM_REWARD_SCHEMA"]({"reward_id": "1234567", "category_id": "../x"})


if __name__ == "__main__":
    unittest.main()
