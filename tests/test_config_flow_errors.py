"""Config-flow failures map to form errors instead of crashing the flow.

SkylightAuthError is a sibling of SkylightAPIError, so steps that caught
only SkylightAPIError let auth failures escape as raw tracebacks (the UI's
generic "Unknown error"). The OAuth code exchange also did its own
session.post without any transport guard, so a network hiccup crashed the
flow the same way. All three sites now route through _flow_error_for:
auth failures show invalid_auth, everything else cannot_connect.

Run from the repository root: python -m unittest discover -s tests -v
"""
from __future__ import annotations

import ast
import unittest
from pathlib import Path
from types import SimpleNamespace as NS

PKG = Path(__file__).resolve().parents[1] / "custom_components/skylight"
SOURCE = PKG / "config_flow.py"


class SkylightAPIError(Exception):
    pass


class SkylightAuthError(Exception):
    pass


def load_flow_error_for():
    tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
    nodes = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_flow_error_for"]
    assert nodes, "_flow_error_for missing from config_flow.py"
    future = ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0)
    module = ast.fix_missing_locations(ast.Module(body=[future, *nodes], type_ignores=[]))
    scope = {"SkylightAuthError": SkylightAuthError}
    exec(compile(module, str(SOURCE), "exec"), scope)
    return scope["_flow_error_for"]


class FlowErrorMappingTests(unittest.TestCase):
    def setUp(self):
        self.map = load_flow_error_for()

    def test_auth_failure_maps_to_invalid_auth(self):
        self.assertEqual(self.map(SkylightAuthError("dead")), "invalid_auth")

    def test_api_failure_maps_to_cannot_connect(self):
        self.assertEqual(self.map(SkylightAPIError("503")), "cannot_connect")


class SourceShapeTests(unittest.TestCase):
    """Pin the guards the AST harness cannot exercise (nested flow methods)."""

    def test_exchange_covers_transport_errors(self):
        src = SOURCE.read_text(encoding="utf-8")
        self.assertIn(
            "except (SkylightAPIError, TimeoutError, aiohttp.ClientError) as err:",
            src,
        )

    def test_get_frames_covers_auth_errors(self):
        src = SOURCE.read_text(encoding="utf-8")
        self.assertIn(
            "except (SkylightAPIError, SkylightAuthError) as err:",
            src,
        )
        self.assertIn('errors["base"] = _flow_error_for(err)', src)

    def test_strings_carry_both_error_keys(self):
        import json
        strings = json.loads((PKG / "strings.json").read_text(encoding="utf-8"))
        errors = strings.get("config", {}).get("error", {})
        self.assertIn("invalid_auth", errors)
        self.assertIn("cannot_connect", errors)


if __name__ == "__main__":
    unittest.main()
