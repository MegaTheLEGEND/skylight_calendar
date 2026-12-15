"""F9 — Calendar Plus status: typed normalizer, diagnostic binary sensor, remove_stars pre-check."""
from __future__ import annotations

import ast
import unittest
from pathlib import Path
from types import SimpleNamespace as NS

from test_api_http import load_api_module
from test_chore_completion import load_schema
from test_service_authorization import HomeAssistantError

PKG = Path(__file__).resolve().parents[1] / "custom_components/skylight"
ACTIVE = {"data": {"subscriptions": [{"id": "1", "type": "plus_subscription", "attributes": {"status": "active", "plus_type": "cal_plus", "renewal_cadence": "annual", "billing_provider": "stripe", "manageable": True}}], "shares": [], "bundle_entitlement": {"available": False}, "self_serve_trial_eligibility": {"assistant": True}}}
EXPIRED = {"data": {"subscriptions": [{"id": "1", "type": "plus_subscription", "attributes": {"status": "expired", "plus_type": "cal_plus"}}], "shares": [], "bundle_entitlement": {"available": False}}}


def load_fn(source: str, name: str, scope: dict, cls: str | None = None):
    tree = ast.parse((PKG / source).read_text(encoding="utf-8"))
    body = tree.body if cls is None else next(c for c in tree.body if isinstance(c, ast.ClassDef) and c.name == cls).body
    fn = next(n for n in body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == name)
    future = ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0)
    exec(compile(ast.fix_missing_locations(ast.Module(body=[future, fn], type_ignores=[])), str(PKG / source), "exec"), dict(scope, **scope))
    scope = dict(scope)
    exec(compile(ast.fix_missing_locations(ast.Module(body=[future, fn], type_ignores=[])), str(PKG / source), "exec"), scope)
    return scope[name]


class PlusStatusTests(unittest.TestCase):
    def setUp(self):
        self.mod = load_api_module()
        self.plus_status = self.mod._plus_status
        self.error = self.mod.SkylightAPIError

    def test_active_subscription(self):
        out = self.plus_status(ACTIVE)
        self.assertTrue(out["active"])
        self.assertEqual(out["subscriptions"][0]["plus_type"], "cal_plus")
        self.assertEqual(out["subscriptions"][0]["renewal_cadence"], "annual")
        self.assertIs(out["bundle_entitlement"], False)
        self.assertIs(out["assistant_trial_eligible"], True)

    def test_expired_subscription_is_off(self):
        out = self.plus_status(EXPIRED)
        self.assertFalse(out["active"])
        self.assertIsNone(out["assistant_trial_eligible"])

    def test_malformed_shapes_are_typed_errors_or_off_never_tracebacks(self):
        for bad in (None, "x", [], {"data": [1]}, {"data": None}):
            with self.subTest(payload=bad), self.assertRaises(self.error):
                self.plus_status(bad)
        for odd in ({"data": {"subscriptions": "x"}}, {"data": {"subscriptions": [1, None, {"attributes": "x"}]}}, {"data": {"subscriptions": [], "bundle_entitlement": "yes", "self_serve_trial_eligibility": 3}}, {"data": {}}):
            with self.subTest(payload=odd):
                out = self.plus_status(odd)
                self.assertFalse(out["active"])
                self.assertEqual(out["subscriptions"], [])
                self.assertIsNone(out["bundle_entitlement"])

    def test_wire_path(self):
        src = (PKG / "api.py").read_text(encoding="utf-8")
        self.assertIn('"/api/plus_access"', src)
        self.assertNotIn("/api/frames/", src.split("async def get_plus_access")[1].split("async def")[0])


class RemoveStarsPreCheckTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.scope, self.schema = load_schema("ADJUST_STARS_SCHEMA", {"_has_star_recipients"})
        self.scope["_plus_status"] = load_api_module()._plus_status

    def api(self, plus, fail=False):
        calls = []

        async def get_plus_access():
            calls.append("plus")
            if fail == "auth":
                raise self.scope["SkylightAuthError"]("401")
            if fail:
                raise self.scope["SkylightAPIError"]("down")
            return plus

        async def get_categories(frame_id):
            return {"data": [{"id": "fake-person", "attributes": {"label": "Alex", "linked_to_profile": True}}]}

        async def adjust_reward_points(frame_id, ids, points):
            calls.append(("adjust", ids, points))

        return NS(get_plus_access=get_plus_access, get_categories=get_categories, adjust_reward_points=adjust_reward_points, calls=calls)

    async def test_refuses_without_plus_before_touching_the_balance(self):
        api = self.api(EXPIRED)
        with self.assertRaises(HomeAssistantError) as ctx:
            await self.scope["_remove_stars"](api, "111", self.schema({"stars": 2, "category_ids": ["67892"]}))
        self.assertIn("Plus", str(ctx.exception))
        self.assertEqual(api.calls, ["plus"])

    async def test_removes_with_plus(self):
        api = self.api(ACTIVE)
        await self.scope["_remove_stars"](api, "111", self.schema({"stars": 2, "category_ids": ["67892"]}))
        self.assertEqual(api.calls[-1], ("adjust", ["67892"], -2))

    async def test_a_failed_precheck_lets_skylight_decide(self):
        api = self.api(None, fail=True)
        await self.scope["_remove_stars"](api, "111", self.schema({"stars": 1, "category_ids": ["67892"]}))
        self.assertEqual(api.calls[-1], ("adjust", ["67892"], -1))

    async def test_an_auth_failure_on_the_precheck_lets_skylight_decide(self):
        # SkylightAuthError is not a SkylightAPIError: it needs its own catch,
        # or a 401 on the pre-check would abort before Skylight's own answer
        api = self.api(None, fail="auth")
        await self.scope["_remove_stars"](api, "111", self.schema({"stars": 1, "category_ids": ["67892"]}))
        self.assertEqual(api.calls[-1], ("adjust", ["67892"], -1))


class FrameCoordinatorPlusTests(unittest.IsolatedAsyncioTestCase):
    def coordinator(self, plus, fail=False):
        mod = load_api_module()
        scope = {"SkylightAuthError": mod.SkylightAuthError, "SkylightAPIError": mod.SkylightAPIError, "UpdateFailed": type("UpdateFailed", (Exception,), {}), "ConfigEntryAuthFailed": type("CENF", (Exception,), {}), "_LOGGER": __import__("logging").getLogger("offline"), "_plus_status": mod._plus_status}

        async def get_devices(frame_id):
            return [{"id": "77", "attributes": {"brightness": 100}}]

        async def get_plus_access():
            if fail == "auth":
                raise mod.SkylightAuthError("401")
            if fail:
                raise mod.SkylightAPIError("down")
            return plus

        coord = NS(api=NS(get_devices=get_devices, get_plus_access=get_plus_access), frame_id="111", _device_id=None)
        coord._async_update_data = load_fn("coordinator.py", "_async_update_data", scope, cls="SkylightFrameCoordinator").__get__(coord)
        return coord

    async def test_plus_status_is_polled_with_the_device(self):
        coord = self.coordinator(ACTIVE)
        out = await coord._async_update_data()
        self.assertEqual(out["device_id"], "77")
        self.assertTrue(out["plus_access"]["active"])

    async def test_a_failed_plus_fetch_keeps_the_poll(self):
        coord = self.coordinator(None, fail=True)
        out = await coord._async_update_data()
        self.assertEqual(out["device_id"], "77")
        self.assertNotIn("plus_access", out)

    async def test_an_auth_failure_on_the_plus_fetch_keeps_the_poll(self):
        # SkylightAuthError is not a SkylightAPIError: caught in its own right
        coord = self.coordinator(None, fail="auth")
        out = await coord._async_update_data()
        self.assertEqual(out["device_id"], "77")
        self.assertNotIn("plus_access", out)


class PlusBinarySensorTests(unittest.TestCase):
    def sensor(self, data):
        tree = ast.parse((PKG / "binary_sensor.py").read_text(encoding="utf-8"))
        cls = next(c for c in tree.body if isinstance(c, ast.ClassDef) and c.name == "SkylightCalendarPlusBinarySensor")
        class _Base:
            def __init_subclass__(cls, **kw):
                super().__init_subclass__(**kw)

            def __class_getitem__(cls, item):
                return cls

        bases = {"BinarySensorEntity": type("BinarySensorEntity", (_Base,), {}), "CoordinatorEntity": type("CoordinatorEntity", (_Base,), {})}
        future = ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0)
        scope = dict(bases, DeviceInfo=lambda **kw: NS(**kw), DOMAIN="skylight", EntityCategory=NS(DIAGNOSTIC="diagnostic"), SkylightFrameCoordinator=object)
        exec(compile(ast.fix_missing_locations(ast.Module(body=[future, cls], type_ignores=[])), "<sensor>", "exec"), scope)
        Sensor = scope["SkylightCalendarPlusBinarySensor"]
        ent = Sensor.__new__(Sensor)
        ent.coordinator = NS(data=data)
        ent._frame_id = "111"
        return ent

    def test_on_off_and_unknown(self):
        self.assertTrue(self.sensor({"plus_access": {"active": True, "subscriptions": [], "bundle_entitlement": None, "assistant_trial_eligible": None}}).is_on)
        self.assertFalse(self.sensor({"plus_access": {"active": False, "subscriptions": [], "bundle_entitlement": None, "assistant_trial_eligible": None}}).is_on)
        self.assertIsNone(self.sensor({}).is_on)
        self.assertIsNone(self.sensor(None).is_on)

    def test_diagnostic_and_named(self):
        tree = ast.parse((PKG / "binary_sensor.py").read_text(encoding="utf-8"))
        cls = next(c for c in tree.body if isinstance(c, ast.ClassDef) and c.name == "SkylightCalendarPlusBinarySensor")
        src = ast.get_source_segment((PKG / "binary_sensor.py").read_text(encoding="utf-8"), cls)
        self.assertIn("EntityCategory.DIAGNOSTIC", src)
        self.assertIn('"Calendar Plus"', src)
        setup = ast.get_source_segment((PKG / "binary_sensor.py").read_text(encoding="utf-8"), next(n for n in tree.body if isinstance(n, ast.AsyncFunctionDef) and n.name == "async_setup_entry"))
        self.assertIn("SkylightCalendarPlusBinarySensor", setup)


if __name__ == "__main__":
    unittest.main()
