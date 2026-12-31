"""F9 (redesigned live, 2026-12-15): Calendar Plus status from the FRAME payload.

`GET /api/plus_access` returns an empty subscriptions list to the integration's
OAuth token even for a Plus household (live-proven), so it cannot drive a
sensor or a gate. The frame payload (`GET /api/frames`, already polled by the
config flow) carries `plus` / `trialing` / `trial_expires_at` / `plus_trial_offers`
— the signal the app shows — and that is what these read.
"""
from __future__ import annotations

import ast
import unittest
from pathlib import Path
from types import SimpleNamespace as NS

from test_api_http import load_api_module
from test_chore_completion import api_client, load_schema
from test_service_authorization import HomeAssistantError

PKG = Path(__file__).resolve().parents[1] / "custom_components/skylight"
PLUS_FRAME = {"id": "1234567", "name": "Home", "plus": True, "trialing": False, "trial_expires_at": None, "plus_trial_offers": []}
FREE_FRAME = {"id": "1234567", "name": "Home", "plus": False, "trialing": True, "trial_expires_at": "2027-01-30T00:00:00.000-06:00", "plus_trial_offers": [{"kind": "assistant"}]}


def load_fn(source: str, name: str, scope: dict, cls: str | None = None):
    tree = ast.parse((PKG / source).read_text(encoding="utf-8"))
    body = tree.body if cls is None else next(c for c in tree.body if isinstance(c, ast.ClassDef) and c.name == cls).body
    fn = next(n for n in body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == name)
    future = ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0)
    scope = dict(scope)
    exec(compile(ast.fix_missing_locations(ast.Module(body=[future, fn], type_ignores=[])), str(PKG / source), "exec"), scope)
    return scope[name]


class FramePlusTests(unittest.TestCase):
    def setUp(self):
        self.mod = load_api_module()
        self.frame_plus = self.mod.frame_plus

    def test_normalises_the_frame_payload(self):
        self.assertEqual(self.frame_plus([PLUS_FRAME], "1234567"), {"active": True, "trialing": False, "trial_expires_at": None, "trial_offers": []})
        out = self.frame_plus([FREE_FRAME], "1234567")
        self.assertEqual((out["active"], out["trialing"]), (False, True))
        self.assertEqual(out["trial_offers"], [{"kind": "assistant"}])

    def test_a_missing_frame_is_unknown_not_off(self):
        self.assertIsNone(self.frame_plus([], "1234567"))
        self.assertIsNone(self.frame_plus([{"id": "7654321", "name": "Other", "plus": True}], "1234567"))
        self.assertIsNone(self.frame_plus("not a list", "1234567"))  # type: ignore[arg-type]

    def test_odd_rows_do_not_raise(self):
        out = self.frame_plus([None, "x", {"id": "1234567", "plus": "yes", "trialing": None, "trial_expires_at": 5, "plus_trial_offers": "x"}], "1234567")
        # a truthy non-bool is NOT Plus: never claim it on garbage
        self.assertEqual(out, {"active": False, "trialing": False, "trial_expires_at": None, "trial_offers": []})

    def test_the_client_carries_the_plus_fields(self):
        api = api_client()
        api._request.return_value = {"data": [{"id": "1234567", "attributes": {"household_name": "Home", "plus": True, "trialing": False, "trial_expires_at": None, "plus_trial_offers": []}}]}
        frames = asyncio_run(api.get_frames())
        self.assertEqual(frames, [PLUS_FRAME])

    def test_plus_access_is_gone(self):
        self.assertFalse(hasattr(self.mod, "get_plus_access") or hasattr(self.mod, "_plus_status"))
        import importlib

        src = Path(importlib.import_module("skylight_api.client").__file__).read_text(encoding="utf-8")
        self.assertNotIn("def get_plus_access", src)
        self.assertNotIn("def _plus_status", src)


def asyncio_run(coro):
    import asyncio

    return asyncio.run(coro)


class FrameCoordinatorPlusTests(unittest.IsolatedAsyncioTestCase):
    def coordinator(self, frames, fail=None):
        mod = load_api_module()
        scope = {"SkylightAuthError": mod.SkylightAuthError, "SkylightAPIError": mod.SkylightAPIError, "UpdateFailed": type("UpdateFailed", (Exception,), {}), "ConfigEntryAuthFailed": type("CENF", (Exception,), {}), "_LOGGER": __import__("logging").getLogger("offline"), "frame_plus": mod.frame_plus}

        async def get_devices(frame_id):
            return [{"id": "77", "attributes": {"brightness": 100}}]

        async def get_frames():
            if fail == "auth":
                raise mod.SkylightAuthError("401")
            if fail:
                raise mod.SkylightAPIError("down")
            return frames

        coord = NS(api=NS(get_devices=get_devices, get_frames=get_frames), frame_id="1234567", _device_id=None)
        coord._async_update_data = load_fn("coordinator.py", "_async_update_data", scope, cls="SkylightFrameCoordinator").__get__(coord)
        return coord

    async def test_plus_status_is_polled_with_the_device(self):
        out = await self.coordinator([PLUS_FRAME])._async_update_data()
        self.assertTrue(out["plus"]["active"])

    async def test_a_missing_frame_reads_unknown(self):
        out = await self.coordinator([])._async_update_data()
        self.assertIsNone(out["plus"])

    async def test_a_failed_fetch_keeps_the_poll(self):
        for how in ("api", "auth"):
            with self.subTest(fail=how):
                out = await self.coordinator([], fail=how)._async_update_data()
                self.assertEqual(out["device_id"], "77")
                self.assertNotIn("plus", out)


class RemoveStarsPreCheckTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.scope, self.schema = load_schema("ADJUST_STARS_SCHEMA", {"_has_star_recipients"})
        self.mod = load_api_module()
        self.scope["frame_plus"] = self.mod.frame_plus

    def api(self, frames, fail=None):
        calls = []

        async def get_frames():
            calls.append("frames")
            if fail == "auth":
                raise self.scope["SkylightAuthError"]("401")
            if fail:
                raise self.scope["SkylightAPIError"]("down")
            return frames

        async def get_categories(frame_id):
            return {"data": [{"id": "fake-person", "attributes": {"label": "Alex", "linked_to_profile": True}}]}

        async def adjust_reward_points(frame_id, ids, points):
            calls.append(("adjust", ids, points))

        return NS(get_frames=get_frames, get_categories=get_categories, adjust_reward_points=adjust_reward_points, calls=calls)

    async def test_refuses_without_plus_before_touching_the_balance(self):
        api = self.api([FREE_FRAME])
        with self.assertRaises(HomeAssistantError) as ctx:
            await self.scope["_remove_stars"](api, "1234567", self.schema({"stars": 2, "category_ids": ["67892"]}))
        self.assertIn("Plus", str(ctx.exception))
        self.assertEqual(api.calls, ["frames"])

    async def test_removes_with_plus(self):
        api = self.api([PLUS_FRAME])
        await self.scope["_remove_stars"](api, "1234567", self.schema({"stars": 2, "category_ids": ["67892"]}))
        self.assertEqual(api.calls[-1], ("adjust", ["67892"], -2))

    async def test_an_unknown_frame_lets_skylight_decide(self):
        api = self.api([])
        await self.scope["_remove_stars"](api, "1234567", self.schema({"stars": 1, "category_ids": ["67892"]}))
        self.assertEqual(api.calls[-1], ("adjust", ["67892"], -1))

    async def test_a_failed_precheck_lets_skylight_decide(self):
        for how in ("api", "auth"):
            with self.subTest(fail=how):
                api = self.api([], fail=how)
                await self.scope["_remove_stars"](api, "1234567", self.schema({"stars": 1, "category_ids": ["67892"]}))
                self.assertEqual(api.calls[-1], ("adjust", ["67892"], -1))


class PlusBinarySensorTests(unittest.TestCase):
    def sensor(self, data):
        tree = ast.parse((PKG / "binary_sensor.py").read_text(encoding="utf-8"))
        cls = next(c for c in tree.body if isinstance(c, ast.ClassDef) and c.name == "SkylightCalendarPlusBinarySensor")

        class _Base:
            def __class_getitem__(cls, item):
                return cls

        bases = {"BinarySensorEntity": type("BinarySensorEntity", (_Base,), {}), "CoordinatorEntity": type("CoordinatorEntity", (_Base,), {})}
        future = ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0)
        scope = dict(bases, DeviceInfo=lambda **kw: NS(**kw), DOMAIN="skylight", EntityCategory=NS(DIAGNOSTIC="diagnostic"), SkylightFrameCoordinator=object)
        exec(compile(ast.fix_missing_locations(ast.Module(body=[future, cls], type_ignores=[])), "<sensor>", "exec"), scope)
        Sensor = scope["SkylightCalendarPlusBinarySensor"]
        ent = Sensor.__new__(Sensor)
        ent.coordinator = NS(data=data)
        ent._frame_id = "1234567"
        return ent

    def test_on_off_and_unknown(self):
        self.assertTrue(self.sensor({"plus": {"active": True, "trialing": False, "trial_expires_at": None, "trial_offers": []}}).is_on)
        self.assertFalse(self.sensor({"plus": {"active": False, "trialing": True, "trial_expires_at": "x", "trial_offers": []}}).is_on)
        self.assertIsNone(self.sensor({"plus": None}).is_on)
        self.assertIsNone(self.sensor({}).is_on)
        self.assertIsNone(self.sensor(None).is_on)

    def test_attributes_report_the_frame_payload(self):
        ent = self.sensor({"plus": {"active": False, "trialing": True, "trial_expires_at": "2027-01-30", "trial_offers": [{"kind": "assistant"}]}})
        self.assertEqual(ent.extra_state_attributes, {"trialing": True, "trial_expires_at": "2027-01-30", "trial_offers": [{"kind": "assistant"}]})
        self.assertEqual(self.sensor({}).extra_state_attributes, {"trialing": None, "trial_expires_at": None, "trial_offers": []})


if __name__ == "__main__":
    unittest.main()
