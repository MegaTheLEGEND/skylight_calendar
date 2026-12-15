"""Record ids are validated before they become URL path segments.

yarl resolves ``..`` when a URL is built from a string, so an id like
``../chores/1`` interpolated into ``/api/frames/{fid}/lists/{id}`` turned a
delete on one list into ``DELETE /api/frames/{fid}/chores/1`` — and enough
``../`` reached another frame. Two runtime layers now refuse that:

* ``api._id`` — every id at a call site; letters, digits, ``-`` and ``_`` only,
  named in the error when refused;
* ``api._request_once`` — the finished path must be ``/api/`` plus id-safe
  segments, whatever way the string was assembled (alias, concatenation,
  ``.format``, ``%``). This is the layer that cannot be bypassed.

The service schemas apply the same rule so users get a validation error
instead of an API one. The static guard here catches the obvious forgets in
``api.py`` and is honest about what it cannot see.

Run from the repository root: python -m unittest discover -s tests -v
"""
from __future__ import annotations

import ast
import importlib.util
import sys
import types
import unittest
from pathlib import Path

import voluptuous as vol

ROOT = Path(__file__).resolve().parents[1]
PKG = ROOT / "custom_components" / "skylight"
ID_NAMES = ("frame_id", "device_id", "alarm_id", "event_id", "list_id", "item_id",
            "chore_id", "reward_id", "recipe_id", "message_id")

TRAVERSALS = ("..", "../lists/42", "../../../frames/other/messages/1",
              "1/../..", "1?x=1", "1#frag", "a/b", "", "123\n")


def load_api():
    """The real client module, without running the package __init__."""
    name = "_skylight_ids"
    if f"{name}.api" in sys.modules:
        return sys.modules[f"{name}.api"]
    pkg = types.ModuleType(name)
    pkg.__path__ = [str(PKG)]
    sys.modules[name] = pkg
    for sub in ("const", "api"):
        spec = importlib.util.spec_from_file_location(f"{name}.{sub}", PKG / f"{sub}.py")
        module = importlib.util.module_from_spec(spec)
        sys.modules[f"{name}.{sub}"] = module
        spec.loader.exec_module(module)
    return sys.modules[f"{name}.api"]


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
    ``.format`` — api.py uses none of these, so they are refused outright. It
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


class IdSegmentTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mod = load_api()

    def test_valid_ids_pass_through_unchanged(self):
        for value in ("1962469057", "12345-2026-11-11-1400", "abc_DEF-9", 42):
            with self.subTest(value=value):
                self.assertEqual(self.mod._id(value), str(value))

    def test_anything_that_could_shape_a_path_is_refused(self):
        for value in TRAVERSALS + ("a.b", "a b"):
            with self.subTest(value=value), self.assertRaises(self.mod.SkylightAPIError) as ctx:
                self.mod._id(value)
            self.assertIn("not an identifier", str(ctx.exception))

    def test_none_and_booleans_are_not_ids(self):
        # str(None) would build /api/frames/None/… and surface as an opaque 404.
        for value in (None, True, False):
            with self.subTest(value=value), self.assertRaises(self.mod.SkylightAPIError):
                self.mod._id(value)


class PathGuardTests(unittest.TestCase):
    def test_api_py_builds_paths_only_through_id(self):
        self.assertEqual(path_guard_offenders((PKG / "api.py").read_text(encoding="utf-8")), [])

    def test_every_id_name_in_the_module_is_wrapped(self):
        # Sanity check that the guard is looking at real paths: every id name
        # api.py interpolates is wrapped somewhere.
        tree = ast.parse((PKG / "api.py").read_text(encoding="utf-8"))
        unparsed = ast.unparse(tree)
        wrapped = {n.id for node in ast.walk(tree)
                   if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "_id"
                   for arg in node.args for n in ast.walk(arg) if isinstance(n, ast.Name)}
        present = {name for name in ID_NAMES if f"_id({name})" in unparsed or f"{{{name}}}" in unparsed}
        self.assertTrue(present, "no id names found in api.py at all")
        self.assertTrue(present <= wrapped, sorted(present - wrapped))

    def test_the_guard_fails_on_the_mutants_it_claims_to_catch(self):
        # Negative fixtures: the guard must itself be shown to fail.
        caught = {
            "bare": 'p = f"/api/frames/{frame_id}/lists"',
            "attribute": 'p = f"/api/frames/{self._frame_id}/lists"',
            "concat": 'p = "/api/frames/" + frame_id + "/lists"',
            "augassign": 'p = "x"\np += "/api/frames/" + frame_id',
            "format": 'p = "/api/frames/{}/lists".format(frame_id)',
            "percent": 'p = "/api/frames/%s/lists" % frame_id',
            "join": 'p = "".join(["/api/frames/", frame_id, "/lists"])',
            "split_constant": 'p = "/api" + f"/frames/{frame_id}/lists"',
        }
        for label, snippet in caught.items():
            with self.subTest(mutant=label):
                self.assertTrue(path_guard_offenders(snippet), f"guard passed mutant {label}")

    def test_the_guard_is_honest_about_what_it_cannot_see(self):
        # An id renamed through an alias, or a template reached through a
        # variable, is invisible to a static check; the runtime boundary
        # (test_api_http) is what refuses those.
        blind = {
            "alias": 'lid = list_id\np = f"/api/frames/{_id(frame_id)}/lists/{lid}"\n',
            "template_var": 't = "/api/frames/%s/lists"\np = t % frame_id\n',
        }
        for label, snippet in blind.items():
            with self.subTest(mutant=label):
                self.assertEqual(path_guard_offenders(snippet), [])

    def test_well_built_paths_pass_the_guard(self):
        good = (
            'p = f"/api/frames/{_id(frame_id)}/devices/{_id(device_id)}/{action}"\n'
            'q = f"/api/frames/{_id(frame_id)}/chores/create_multiple"\n'
        )
        self.assertEqual(path_guard_offenders(good), [])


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
