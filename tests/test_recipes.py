"""``skylight.get_recipes`` (the whole recipe box) and the ID ``create_recipe`` returns.

The payload shape follows ``GET /api/frames/{frame}/meals/recipes?include=meal_category``
as the Skylight web app receives it: ``meal_recipe`` rows, the slot as a
relationship, slot labels in ``included``, no paging. All values are made up.
"""

from __future__ import annotations

import ast
import copy
import unittest
from types import SimpleNamespace as NS
from typing import Any

import test_api_http
from test_api_http import load_api_module, web
from test_get_meals import PKG
from test_get_meals import load_scope as load_meal_scope
from test_service_authorization import (
    HomeAssistantError,
    Rig,
    SkylightAPIError,
    Unauthorized,
    load_exact_nodes,
)


def recipe(rid: Any, summary: Any, description: Any = None, slot: str | None = "1234567") -> dict:
    return {
        "type": "meal_recipe",
        "id": rid,
        "attributes": {
            "summary": summary, "description": description,
            "draft": False, "image_url": None, "source": None,
        },
        "relationships": {
            "meal_category": {"data": {"type": "meal_category", "id": slot} if slot else None},
            "partner": {"data": None},
            "tags": {"data": []},
        },
    }


RECIPES = {
    "data": [
        recipe("7654321", "Tomato soup", "Ingredients:\n- 6 tomatoes"),
        recipe("7654322", "oatmeal", None, "1234568"),
        recipe("7654323", "Bean soup", "", "1234567"),
        recipe("7654324", "Leftovers", None, None),
    ],
    "included": [
        {"type": "meal_category", "id": "1234567", "attributes": {"label": "Dinner", "enabled": True}},
        {"type": "meal_category", "id": "1234568", "attributes": {"label": "Breakfast", "enabled": True}},
    ],
}


def load_scope() -> dict:
    """The meal helpers from the real source, plus the two recipe actions."""
    scope = load_meal_scope()
    names = {"_get_recipes", "_create_recipe"}
    for node in ast.parse((PKG / "__init__.py").read_text(encoding="utf-8")).body:
        if isinstance(node, ast.AsyncFunctionDef) and node.name in names:
            exec(compile(ast.Module(body=[node], type_ignores=[]), str(PKG / "__init__.py"), "exec"), scope)  # noqa: S102
    assert names <= set(scope), "recipe actions missing from __init__.py"
    return scope


class FakeAPI:
    def __init__(self, reply: Any):
        self.reply = reply
        self.calls: list[tuple] = []

    async def get_recipes(self, frame_id: str) -> Any:
        self.calls.append(("get", frame_id))
        return self.reply

    async def create_recipe(self, frame_id: str, **fields: Any) -> Any:
        self.calls.append(("create", frame_id, fields))
        return self.reply


class GetRecipesTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.get_recipes = load_scope()["_get_recipes"]

    async def names(self, reply: Any = RECIPES, **data: Any) -> list[str]:
        return [r["summary"] for r in (await self.get_recipes(FakeAPI(reply), "f", data))["recipes"]]

    async def test_every_recipe_is_listed_by_name_with_its_slot(self):
        api = FakeAPI(RECIPES)
        out = await self.get_recipes(api, "frame-1", {})
        self.assertEqual(api.calls, [("get", "frame-1")])
        self.assertEqual(out, {"recipes": [
            {"recipe_id": "7654323", "summary": "Bean soup", "description": "",
             "meal_category_id": "1234567", "slot": "Dinner"},
            {"recipe_id": "7654324", "summary": "Leftovers", "description": "",
             "meal_category_id": None, "slot": ""},
            {"recipe_id": "7654322", "summary": "oatmeal", "description": "",
             "meal_category_id": "1234568", "slot": "Breakfast"},
            {"recipe_id": "7654321", "summary": "Tomato soup", "description": "Ingredients:\n- 6 tomatoes",
             "meal_category_id": "1234567", "slot": "Dinner"},
        ]})

    async def test_query_matches_part_of_the_name_in_any_case(self):
        self.assertEqual(await self.names(query=" SOUP "), ["Bean soup", "Tomato soup"])
        self.assertEqual(await self.names(query="pizza"), [])

    async def test_slot_matches_the_label_in_any_case_or_the_id(self):
        self.assertEqual(await self.names(slot=" breakfast "), ["oatmeal"])
        self.assertEqual(await self.names(slot="1234567"), ["Bean soup", "Tomato soup"])

    async def test_both_filters_apply(self):
        self.assertEqual(await self.names(slot="dinner", query="bean"), ["Bean soup"])

    async def test_blank_filters_list_everything(self):
        self.assertEqual(len(await self.names(slot=" ", query="")), 4)

    async def test_two_recipes_with_one_name_are_both_kept(self):
        reply = {"data": [recipe("2", "Pizza"), recipe("1", "Pizza", slot="1234568")], "included": []}
        out = await self.get_recipes(FakeAPI(reply), "f", {})
        self.assertEqual([r["recipe_id"] for r in out["recipes"]], ["1", "2"])

    async def test_an_empty_box_is_an_empty_list(self):
        self.assertEqual(await self.names({"data": []}), [])

    async def test_missing_labels_still_list_and_filter_by_id(self):
        for included in (None, "garbage", [None, {"type": "meal_category"}]):
            with self.subTest(included=included):
                reply = {**copy.deepcopy(RECIPES), "included": included}
                out = await self.get_recipes(FakeAPI(reply), "f", {"slot": "1234568"})
                self.assertEqual([(r["summary"], r["slot"]) for r in out["recipes"]], [("oatmeal", "")])

    async def test_odd_rows_do_not_take_the_box_down(self):
        reply = {"data": [
            "junk", None, {"type": "meal_recipe"},
            {"id": 5, "attributes": None, "relationships": "x"},
            recipe("6", None),
            recipe("7", "Rice"),
        ]}
        out = await self.get_recipes(FakeAPI(reply), "f", {})
        self.assertEqual([(r["recipe_id"], r["summary"]) for r in out["recipes"]], [("5", ""), ("6", ""), ("7", "Rice")])

    async def test_a_malformed_collection_is_an_api_error(self):
        error = load_api_module().SkylightAPIError
        for bad in ({"data": "nope"}, ["a"], None, "x"):
            with self.subTest(payload=bad), self.assertRaises(error):
                await self.get_recipes(FakeAPI(bad), "f", {})


class CreateRecipeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.create_recipe = load_scope()["_create_recipe"]

    async def test_the_new_id_comes_back_and_the_fields_are_unchanged(self):
        api = FakeAPI({"data": {"type": "meal_recipe", "id": "7654321"}})
        out = await self.create_recipe(api, "f", {"summary": "Rice", "description": "Boil", "meal_category_id": "1234567"})
        self.assertEqual(out, {"recipe_id": "7654321"})
        self.assertEqual(api.calls, [("create", "f", {"summary": "Rice", "description": "Boil", "meal_category_id": "1234567"})])

    async def test_a_numeric_id_is_text_like_every_other_id(self):
        self.assertEqual(await self.create_recipe(FakeAPI({"data": {"id": 7}}), "f", {"summary": "Rice"}), {"recipe_id": "7"})

    async def test_a_reply_that_wraps_the_recipe_in_a_list_is_read(self):
        # POST …/meals/sittings answers {"data": [<sitting>]}, so read that shape too.
        self.assertEqual(await self.create_recipe(FakeAPI({"data": [{"id": "7"}]}), "f", {"summary": "Rice"}), {"recipe_id": "7"})

    async def test_a_reply_without_an_id_is_not_a_failure(self):
        # The recipe exists by then; an error would invite a duplicate.
        for reply in (None, {}, [], "x", {"data": None}, {"data": []}, {"data": ["x"]}, {"data": {"id": None}}):
            with self.subTest(reply=reply):
                self.assertEqual(await self.create_recipe(FakeAPI(reply), "f", {"summary": "Rice"}), {"recipe_id": None})


@unittest.skipIf(web is None, "aiohttp not installed")
class RecipesOverHttpTests(unittest.IsolatedAsyncioTestCase):
    """The actions through the real client, down to the request on the wire."""

    # Through the module: a test class imported by name would run here as well.
    asyncSetUp = test_api_http.ApiHttpTests.asyncSetUp
    asyncTearDown = test_api_http.ApiHttpTests.asyncTearDown

    async def test_the_box_is_one_get_with_the_slots_included(self):
        out = await load_scope()["_get_recipes"](self.api, "f1", {"slot": "dinner"})
        self.assertEqual(out["recipes"], [{"recipe_id": "7654321", "summary": "Tomato soup", "description": "",
                                           "meal_category_id": "1234567", "slot": "Dinner"}])
        self.assertEqual(self.log, [("GET", "/api/frames/f1/meals/recipes?include=meal_category", None, "Bearer access")])

    async def test_a_create_posts_once_and_returns_the_id(self):
        out = await load_scope()["_create_recipe"](self.api, "f1", {"summary": "Rice", "meal_category_id": "1234567"})
        self.assertEqual(out, {"recipe_id": "7654322"})
        self.assertEqual(self.log, [("POST", "/api/frames/f1/meals/recipes",
                                     {"summary": "Rice", "description": None, "meal_category_id": "1234567"}, "Bearer access")])

    async def test_a_rejected_create_raises_and_is_not_retried(self):
        with self.assertRaises(self.mod.SkylightAPIError):
            await load_scope()["_create_recipe"](self.api, "f1", {"summary": " "})
        self.assertEqual(len(self.log), 1)


class ServiceTests(unittest.IsolatedAsyncioTestCase):
    """The registered handlers: permission first, response passed through."""

    @classmethod
    def setUpClass(cls):
        cls.scope = load_exact_nodes()

    def rig(self, reply: Any, **kwargs: Any) -> Rig:
        rig = Rig(self.scope, **kwargs)

        async def act(api, frame_id, data):
            rig.log.append(("api", "recipes", (frame_id,), {}))
            if isinstance(reply, Exception):
                raise reply
            return reply

        rig.scope["_get_recipes"] = act
        return rig

    @staticmethod
    async def call(rig: Rig, service: str, **data: Any) -> Any:
        handler = rig.hass.services.handlers["skylight", service]
        return await handler(NS(service=service, data=data, context=NS(user_id=rig.uid)))

    async def test_get_recipes_needs_control_of_the_frame(self):
        rig = self.rig({"recipes": []})
        with self.assertRaises(Unauthorized):
            await self.call(rig, "get_recipes")
        self.assertEqual(rig.effects(), [])

    async def test_get_recipes_returns_the_rows_and_writes_nothing(self):
        rig = self.rig({"recipes": [{"recipe_id": "1"}]}, allowed={"calendar.a"})
        self.assertEqual(await self.call(rig, "get_recipes"), {"recipes": [{"recipe_id": "1"}]})
        self.assertEqual(rig.effects(), [("api", "recipes", ("frame_a",), {})])

    async def test_a_rejected_read_names_the_action(self):
        rig = self.rig(SkylightAPIError("500"), allowed={"calendar.a"})
        with self.assertRaises(HomeAssistantError) as ctx:
            await self.call(rig, "get_recipes")
        self.assertIn("skylight.get_recipes", str(ctx.exception))

    async def test_create_recipe_returns_a_response_after_the_refresh(self):
        rig = self.rig(None, allowed={"calendar.a"})
        out = await self.call(rig, "create_recipe", summary="Rice")
        self.assertEqual(set(out), {"recipe_id"})
        self.assertEqual([e[0] for e in rig.effects()], ["api", "refresh"])

    async def test_a_rejected_create_is_an_error_without_a_refresh(self):
        rig = self.rig(None, allowed={"calendar.a"})

        async def refuse(*_):
            raise SkylightAPIError("422")

        # The handler closed over the action at registration, so register again.
        rig.hass.services.handlers.clear()
        rig.scope["_WRITE_SERVICES"] = tuple(
            (name, schema, key, refuse if name == "create_recipe" else action)
            for name, schema, key, action in rig.scope["_WRITE_SERVICES"]
        )
        rig.scope["_async_register_services"](rig.hass)
        with self.assertRaises(HomeAssistantError) as ctx:
            await self.call(rig, "create_recipe", summary="Rice")
        self.assertIn("skylight.create_recipe", str(ctx.exception))
        self.assertEqual(rig.effects(), [])

    async def test_other_write_services_still_return_nothing(self):
        rig = self.rig(None, allowed={"calendar.a"})
        from datetime import date
        self.assertIsNone(await self.call(rig, "plan_meal", date=date(2026, 9, 1), meal_category_id="1234567"))

    def test_each_service_declares_whether_it_responds(self):
        modes: dict[str, Any] = {}

        class Services:
            def has_service(self, *_): return False
            def async_register(self, domain, name, handler, schema, supports_response=None): modes[name] = supports_response

        rig = self.rig(None)
        rig.scope["_async_register_services"](NS(services=Services()))
        self.assertEqual(modes["get_recipes"], "only")
        self.assertEqual(modes["create_recipe"], "optional")
        writes = {name for name, *_ in self.scope["_WRITE_SERVICES"]} - {"create_recipe"}
        self.assertEqual({modes[name] for name in writes}, {"none"})

    def test_get_recipes_is_removed_on_unload(self):
        self.assertIn("get_recipes", self.scope["_ALL_SERVICES"])


if __name__ == "__main__":
    unittest.main()
