"""skylight.create_list and the list wire format (S1).

Wire-verified 2026-12-15 on a scratch list: POST /api/frames/{id}/lists wants
a FLAT body with label, kind and color all present. The JSON:API envelope the
client used to send reads as blank fields (422 "Label can't be blank", …).
PUT …/lists/{id} takes a flat body too; with the envelope it answers 200 and
changes nothing, so a rename silently did nothing. Colours are Skylight's
palette from GET /api/colors (20 named hex values); the server refuses a
missing or null colour on create.

These tests run without Home Assistant installed: the handlers are loaded
from the real source by AST (as the authorization rig does) with stub types,
and the wire tests drive the real client against a fake server that applies
the same rules the live one does.
"""

from __future__ import annotations

import ast
import unittest
from pathlib import Path
from typing import Any, Mapping

try:
    from aiohttp import ClientSession, web
except ImportError:  # pragma: no cover - aiohttp missing
    web = None

from test_api_http import fake_skylight, load_api_module

INIT = Path(__file__).resolve().parents[1] / "custom_components/skylight/__init__.py"


class HomeAssistantError(Exception):
    """Stub for the real one; tests check the type name, not HA's hierarchy."""


class SkylightAPIError(Exception):
    """Stub for the client's own error type (see api.py)."""


class SkylightAuthError(SkylightAPIError):
    """Stub for the client's auth error type (see api.py)."""


class SkylightAPI:  # noqa: D101 - annotation target only
    pass


def load_handlers() -> dict:
    """The create-list handler and its colour helper, from the real source."""
    wanted = {"_create_list", "_list_color"}
    tree = ast.parse(INIT.read_text(encoding="utf-8"))
    picked = []
    for node in tree.body:
        if isinstance(node, ast.AsyncFunctionDef) and node.name in wanted:
            picked.append(node)
        elif isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == "_DEFAULT_LIST_COLOR" for t in node.targets
        ):
            picked.append(node)
    missing = wanted - {n.name for n in picked if hasattr(n, "name")}
    assert not missing, f"handler pieces missing from __init__.py: {sorted(missing)}"
    ns = {
        "Any": Any,
        "Mapping": Mapping,
        "HomeAssistantError": HomeAssistantError,
        "SkylightAPIError": SkylightAPIError,
        "SkylightAuthError": SkylightAuthError,
        "SkylightAPI": SkylightAPI,
    }
    exec(compile(ast.Module(body=picked, type_ignores=[]), str(INIT), "exec"), ns)  # noqa: S102
    return ns


# A slice of the live palette (GET /api/colors, 2026-12-15).
PALETTE = {
    "data": [
        {"name": "Sprout", "hex": "#B6E085"},
        {"name": "Cyan", "hex": "#A8D4D3"},
        {"name": "Blue", "hex": "#2178AF"},
        {"name": "Sunshine", "hex": "#FBD97E"},
    ]
}


class FakeApi:
    def __init__(self, palette=PALETTE, *, palette_down=False):
        self.palette = palette
        self.palette_down = palette_down
        self.created: tuple | None = None

    async def get_colors(self):
        if self.palette_down:
            raise SkylightAPIError("GET /api/colors → 500: palette unreachable")
        return self.palette

    async def create_list(self, frame_id, label, kind, color):
        self.created = (frame_id, label, kind, color)
        return {"data": {"id": "7001", "type": "list", "attributes": {"label": label, "kind": kind, "color": color}}}


class CreateListColorTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.ns = load_handlers()

    async def test_no_colour_defaults_to_cyan(self):
        api = FakeApi()
        await self.ns["_create_list"](api, "f1", {"label": "Camping trip", "kind": "to_do"})
        self.assertEqual(api.created, ("f1", "Camping trip", "to_do", "#A8D4D3"))

    async def test_default_falls_back_to_the_first_palette_entry_without_cyan(self):
        palette = {"data": [{"name": "Sprout", "hex": "#B6E085"}, {"name": "Blue", "hex": "#2178AF"}]}
        api = FakeApi(palette)
        await self.ns["_create_list"](api, "f1", {"label": "x", "kind": "shopping"})
        self.assertEqual(api.created[3], "#B6E085")

    async def test_a_palette_name_resolves_to_its_hex_case_insensitively(self):
        api = FakeApi()
        await self.ns["_create_list"](api, "f1", {"label": "x", "kind": "to_do", "color": "sprout"})
        self.assertEqual(api.created[3], "#B6E085")
        api = FakeApi()
        await self.ns["_create_list"](api, "f1", {"label": "x", "kind": "to_do", "color": " Blue "})
        self.assertEqual(api.created[3], "#2178AF")

    async def test_a_palette_hex_passes_through_in_palette_case(self):
        api = FakeApi()
        await self.ns["_create_list"](api, "f1", {"label": "x", "kind": "to_do", "color": "#b6e085"})
        self.assertEqual(api.created[3], "#B6E085")

    async def test_an_off_palette_colour_is_refused_before_any_write(self):
        api = FakeApi()
        with self.assertRaises(HomeAssistantError) as ctx:
            await self.ns["_create_list"](api, "f1", {"label": "x", "kind": "to_do", "color": "#123456"})
        self.assertIsNone(api.created)
        self.assertIn("#123456", str(ctx.exception))

    async def test_the_refusal_lists_the_palette_names_not_hexes(self):
        api = FakeApi()
        with self.assertRaises(HomeAssistantError) as ctx:
            await self.ns["_create_list"](api, "f1", {"label": "x", "kind": "to_do", "color": "mauve"})
        for name in ("Sprout", "Cyan", "Blue", "Sunshine"):
            self.assertIn(name, str(ctx.exception))
        self.assertNotIn("#", str(ctx.exception).split("mauve")[1])

    async def test_a_palette_outage_is_an_error_not_a_blank_colour(self):
        api = FakeApi(palette_down=True)
        with self.assertRaises(HomeAssistantError):
            await self.ns["_create_list"](api, "f1", {"label": "x", "kind": "to_do"})
        self.assertIsNone(api.created)

    async def test_the_schema_still_requires_a_kind_and_label(self):
        # The server 422s without kind and 500s on a bad one; the voluptuous
        # schema keeps both from ever reaching the wire.
        tree = ast.parse(INIT.read_text(encoding="utf-8"))
        schema = next(
            n for n in tree.body
            if isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "CREATE_LIST_SCHEMA" for t in n.targets)
        )
        text = ast.get_source_segment(INIT.read_text(encoding="utf-8"), schema)
        self.assertIn('vol.Required("label")', text)
        self.assertIn('vol.In(["to_do", "shopping"])', text)


@unittest.skipIf(web is None, "aiohttp not installed")
class ListWireTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.mod = load_api_module()
        self.log = []
        self.runner = web.AppRunner(fake_skylight(self.log))
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        self._old_base = self.mod.BASE_URL
        self.mod.BASE_URL = f"http://127.0.0.1:{port}"
        self.session = ClientSession()
        self.api = self.mod.SkylightAPI(self.session, "access", "refresh")

    async def asyncTearDown(self):
        self.mod.BASE_URL = self._old_base
        await self.session.close()
        await self.runner.cleanup()

    async def test_create_list_sends_the_flat_body_the_server_accepts(self):
        res = await self.api.create_list("f1", "Camping trip", "shopping", "#F66951")
        self.assertEqual(
            self.log[-1][:3],
            ("POST", "/api/frames/f1/lists", {"label": "Camping trip", "kind": "shopping", "color": "#F66951"}),
        )
        self.assertEqual(res["data"]["attributes"]["label"], "Camping trip")

    async def test_update_list_sends_a_flat_body_so_a_rename_lands(self):
        res = await self.api.update_list("f1", "7001", {"label": "Renamed"})
        self.assertEqual(self.log[-1][:3], ("PUT", "/api/frames/f1/lists/7001", {"label": "Renamed"}))
        self.assertEqual(res["data"]["attributes"], {"label": "Renamed"})

    async def test_the_envelope_is_the_live_422(self):
        # Documents the failure mode the fake reproduces from the real server.
        with self.assertRaises(Exception) as ctx:
            await self.api._request(
                "POST",
                "/api/frames/f1/lists",
                json_body={"data": {"type": "list", "attributes": {"label": "x", "kind": "to_do", "color": "#A8D4D3"}}},
            )
        self.assertRegex(str(ctx.exception), r"→ 422:")
        self.assertIn("Label can't be blank", str(ctx.exception))

    async def test_the_envelope_on_update_is_a_silent_no_op(self):
        res = await self.api._request(
            "PUT", "/api/frames/f1/lists/7001", json_body={"data": {"type": "list", "attributes": {"label": "ignored"}}}
        )
        self.assertEqual(res["data"]["attributes"], {})
