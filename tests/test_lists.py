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
import re
import unittest
from collections.abc import Mapping
from pathlib import Path
from types import SimpleNamespace as NS
from typing import Any

try:
    from aiohttp import ClientSession, web
except ImportError:  # pragma: no cover - aiohttp missing
    web = None

from test_api_http import fake_skylight, load_api_module

INIT = Path(__file__).resolve().parents[1] / "custom_components/skylight/__init__.py"


# The stub exception classes are shared with test_write_error_translation so
# that the real _make_write_handler (loaded by that module) recognises the
# errors raised here. SkylightAuthError is a SIBLING of SkylightAPIError,
# exactly as the client defines it — a test cannot pass by accident when a
# handler narrows its except clause to one of the two.
from test_write_error_translation import (
    HomeAssistantError,
    SkylightAPIError,
    SkylightAuthError,
)


class SkylightAPI:
    pass


def load_handlers() -> dict:
    """The create-list handler and its colour helper, from the real source."""
    wanted = {"_create_list", "_list_color"}
    tree = ast.parse(INIT.read_text(encoding="utf-8"))
    picked = []
    for node in tree.body:
        if isinstance(node, ast.AsyncFunctionDef) and node.name in wanted or isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id in {"_DEFAULT_LIST_COLOR", "_HEX_RE"} for t in node.targets
        ):
            picked.append(node)
    missing = wanted - {n.name for n in picked if hasattr(n, "name")}
    assert not missing, f"handler pieces missing from __init__.py: {sorted(missing)}"
    ns = {
        "re": re,
        "Any": Any,
        "Mapping": Mapping,
        "HomeAssistantError": HomeAssistantError,
        "SkylightAPIError": SkylightAPIError,
        "SkylightAuthError": SkylightAuthError,
        "SkylightAPI": SkylightAPI,
    }
    exec(compile(ast.Module(body=picked, type_ignores=[]), str(INIT), "exec"), ns)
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
    def __init__(self, palette=PALETTE, *, palette_down=None):
        self.palette = palette
        self.palette_down = palette_down  # an exception to raise from get_colors
        self.created: tuple | None = None

    async def get_colors(self):
        if self.palette_down is not None:
            raise self.palette_down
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

    async def test_a_palette_auth_failure_propagates_to_the_shared_translator(self):
        # _list_color must NOT translate: the auth error has to reach
        # _make_write_handler, whose raise_write_error adds the re-auth hint.
        api = FakeApi(palette_down=SkylightAuthError("Refresh exchange failed (401): expired"))
        with self.assertRaises(SkylightAuthError):
            await self.ns["_create_list"](api, "f1", {"label": "x", "kind": "to_do"})
        self.assertIsNone(api.created)

    async def test_through_the_real_write_handler_an_auth_failure_keeps_the_reauth_hint(self):
        from test_write_error_translation import REAUTH_HINT, load_make_write_handler

        make, holder = load_make_write_handler()
        api = FakeApi(palette_down=SkylightAuthError("Refresh exchange failed (401): expired"))
        holder["entry"] = {"api": api, "frame_id": "f1", "lists_coordinator": None}
        call = NS(data={"label": "x", "kind": "to_do", "frame_id": None}, service="create_list", context=None)
        handler = make(None, "lists_coordinator", self.ns["_create_list"])
        with self.assertRaises(HomeAssistantError) as ctx:
            await handler(call)
        self.assertIn(REAUTH_HINT, str(ctx.exception))
        self.assertNotIn("palette", str(ctx.exception))
        self.assertIsNone(api.created)

    async def test_through_the_real_write_handler_an_api_failure_keeps_the_wording(self):
        from test_write_error_translation import load_make_write_handler

        make, holder = load_make_write_handler()
        api = FakeApi(palette_down=SkylightAPIError("GET /api/colors → 500: boom"))
        holder["entry"] = {"api": api, "frame_id": "f1", "lists_coordinator": None}
        call = NS(data={"label": "x", "kind": "to_do", "frame_id": None}, service="create_list", context=None)
        with self.assertRaises(HomeAssistantError) as ctx:
            await make(None, "lists_coordinator", self.ns["_create_list"])(call)
        self.assertIn("Skylight rejected skylight.create_list:", str(ctx.exception))
        self.assertIn("boom", str(ctx.exception))

    async def test_an_empty_palette_is_an_error_not_a_blank_colour(self):
        for palette in ({"data": []}, {"data": None}, {}, None, 7, {"data": "nope"},
                        {"data": [{"name": 1, "hex": 2}, "junk", {"name": " ", "hex": "#A8D4D3"},
                                  {"name": "Odd", "hex": "A8D4D3"}, {"name": "Fine", "hex": None}]}):
            with self.subTest(palette=palette):
                api = FakeApi(palette)
                with self.assertRaises(HomeAssistantError) as ctx:
                    await self.ns["_create_list"](api, "f1", {"label": "x", "kind": "to_do"})
                self.assertIn("empty colour palette", str(ctx.exception))
                self.assertIsNone(api.created)

    async def test_malformed_entries_are_skipped_and_good_ones_still_work(self):
        palette = {"data": ["junk", {"name": 1, "hex": 2}, {"name": "Odd", "hex": "A8D4D3"},
                            {"name": "Short", "hex": "#A8D4"}, {"name": "Long", "hex": "#A8D4D3FF"},
                            {"name": "Letters", "hex": "#zzzzzz"}, {"name": "Bare", "hex": "#"},
                            {"name": "Sprout", "hex": " #B6E085 "}, None]}
        api = FakeApi(palette)
        await self.ns["_create_list"](api, "f1", {"label": "x", "kind": "to_do", "color": "sprout"})
        self.assertEqual(api.created[3], "#B6E085")  # hex stripped on the way in
        for bad in ("odd", "short", "long", "letters", "bare", "#A8D4", "#zzzzzz"):
            with self.subTest(color=bad):
                api = FakeApi(palette)
                with self.assertRaises(HomeAssistantError):
                    await self.ns["_create_list"](api, "f1", {"label": "x", "kind": "to_do", "color": bad})
                self.assertIsNone(api.created)

    async def test_entries_shaped_as_jsonapi_resources_resolve_too(self):
        palette = {"data": [{"id": "1", "type": "color", "attributes": {"name": "Cyan", "hex": "#A8D4D3"}},
                            {"name": "Blue", "hex": "#2178AF"}]}
        api = FakeApi(palette)
        await self.ns["_create_list"](api, "f1", {"label": "x", "kind": "to_do"})
        self.assertEqual(api.created[3], "#A8D4D3")
        api = FakeApi(palette)
        await self.ns["_create_list"](api, "f1", {"label": "x", "kind": "to_do", "color": "blue"})
        self.assertEqual(api.created[3], "#2178AF")

    async def test_a_blank_colour_means_the_default(self):
        for color in (None, "", "   "):
            with self.subTest(color=color):
                api = FakeApi()
                await self.ns["_create_list"](api, "f1", {"label": "x", "kind": "to_do", "color": color})
                self.assertEqual(api.created[3], "#A8D4D3")

    async def test_the_refusal_keeps_the_palette_spelling_and_lists_each_name_once(self):
        palette = {"data": [{"name": "Deep Sky", "hex": "#2D8086"}, {"name": "Deep Sky", "hex": "#2D8086"},
                            {"name": "Sprout", "hex": "#B6E085"}]}
        api = FakeApi(palette)
        with self.assertRaises(HomeAssistantError) as ctx:
            await self.ns["_create_list"](api, "f1", {"label": "x", "kind": "to_do", "color": "mauve"})
        self.assertEqual(str(ctx.exception).count("Deep Sky"), 1)
        self.assertIn("Deep Sky, Sprout", str(ctx.exception))

    async def test_the_schema_requires_label_and_defaults_kind(self):
        # The server 422s without kind and 500s on a bad one; the voluptuous
        # schema supplies the default and keeps a bad one off the wire. The
        # handler reads data["kind"], so the default is what makes that safe.
        tree = ast.parse(INIT.read_text(encoding="utf-8"))
        schema = next(
            n for n in tree.body
            if isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "CREATE_LIST_SCHEMA" for t in n.targets)
        )
        text = ast.get_source_segment(INIT.read_text(encoding="utf-8"), schema)
        self.assertIn('vol.Required("label")', text)
        self.assertIn('vol.Optional("kind", default="to_do")', text)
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
        # Characterizes the FAKE SERVER's fidelity to the live one (it calls
        # _request with a hand-built envelope); update_list's own flat body is
        # covered by test_update_list_sends_a_flat_body_so_a_rename_lands.
        res = await self.api._request(
            "PUT", "/api/frames/f1/lists/7001", json_body={"data": {"type": "list", "attributes": {"label": "ignored"}}}
        )
        self.assertEqual(res["data"]["attributes"], {})
