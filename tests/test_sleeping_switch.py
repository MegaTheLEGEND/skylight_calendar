"""The Sleeping switch: sleep the frame now, or wake it (issue #38).

The Skylight app has a "Sleep now" the website lacks; its bundle (2.36.0) shows
the call: a body-less POST onto ``/api/frames/{fid}/devices/{did}/start_sleep``
or ``/end_sleep``. Per docs/design.md the surface is a switch, state first:
``is_on`` is the device's ``currently_sleeping``, ``turn_on`` / ``turn_off``
always send their explicit action, and the coordinator is refreshed after the
write so a natural wake (the schedule, a tap on the frame) converges on the
next poll. ``switch.toggle`` is left alone: it infers direction from the last
polled state, which may be stale inside that window.

Run from the repository root: python -m unittest discover -s tests -v
"""
from __future__ import annotations

import ast
import asyncio
import unittest
from types import SimpleNamespace
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace as NS

from test_write_error_translation import (
    HomeAssistantError,
    SkylightAPIError,
    SkylightAuthError,
    load_raise_write_error,
)

PKG = Path(__file__).resolve().parents[1] / "custom_components/skylight"


def load_sleeping_switch():
    """The real SkylightSleepingSwitch class, with Home Assistant stubbed.

    Bases are minimal stand-ins for what the class relies on: the device
    entity's constructor and ``_raw_value`` (one key out of the coordinator's
    ``attributes``), and the switch platform's ``SwitchEntity``.
    """
    tree = ast.parse((PKG / "switch.py").read_text(encoding="utf-8"))
    nodes = [n for n in tree.body
             if isinstance(n, ast.ClassDef) and n.name == "SkylightSleepingSwitch"]
    assert nodes, "missing from switch.py: SkylightSleepingSwitch"

    class SkylightDeviceEntity:
        def __init__(self, coordinator, api, frame_id, frame_name, key, unique_suffix=None):
            self.coordinator = coordinator
            self._api = api
            self._frame_id = frame_id
            self._key = key
            self._attr_unique_id = f"skylight_{frame_id}_{unique_suffix or key}"

        @property
        def _raw_value(self):
            return ((self.coordinator.data or {}).get("attributes") or {}).get(self._key)

    class SwitchEntity:
        pass

    future = ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0)
    module = ast.fix_missing_locations(ast.Module(body=[future, *nodes], type_ignores=[]))
    scope = {
        "Any": object,
        "SkylightDeviceEntity": SkylightDeviceEntity,
        "SwitchEntity": SwitchEntity,
        "HomeAssistantError": HomeAssistantError,
        "SkylightAPIError": SkylightAPIError,
        "SkylightAuthError": SkylightAuthError,
        "raise_write_error": load_raise_write_error(HomeAssistantError),
        # names the module and the class body need; the Calendar-frame schedule path is tested in test_sleep_now_schedule
        "timedelta": timedelta,
        "SLEEP_NOW_RECORD": "sleep_now",
        "callback": lambda fn: fn,
        "_LOGGER": SimpleNamespace(warning=lambda *a, **k: None),
        "async_call_later": lambda *a, **k: (lambda: None),
        "async_track_point_in_time": lambda *a, **k: (lambda: None),
    }
    exec(compile(module, str(PKG / "switch.py"), "exec"), scope)
    return scope["SkylightSleepingSwitch"]


class FakeAPI:
    def __init__(self, error=None):
        self.error = error
        self.calls = []

    async def set_device_sleeping(self, frame_id, device_id, sleeping):
        self.calls.append((frame_id, device_id, sleeping))
        if self.error is not None:
            raise self.error
        return {"data": {"id": device_id, "attributes": {"currently_sleeping": sleeping}}}


class FakeCoordinator:
    def __init__(self, data, device_id=None):
        self.data = data
        self.device_id = device_id
        self.refreshes = 0

    async def async_request_refresh(self):
        self.refreshes += 1


def rig(sleeping=False, error=None, data_device_id="d1"):
    api = FakeAPI(error)
    coordinator = FakeCoordinator(
        {"device_id": data_device_id, "attributes": {"currently_sleeping": sleeping}}
    )
    return load_sleeping_switch()(coordinator, api, "f1", "Kitchen", ), api, coordinator


class SleepingSwitchStateTests(unittest.TestCase):
    def test_state_is_the_devices_currently_sleeping(self):
        switch, _, _ = rig(sleeping=True)
        self.assertTrue(switch.is_on)
        switch, _, _ = rig(sleeping=False)
        self.assertFalse(switch.is_on)

    def test_reads_the_state_key_not_the_schedule_toggle(self):
        switch, _, _ = rig()
        self.assertEqual(switch._key, "currently_sleeping")
        self.assertEqual(switch._attr_unique_id, "skylight_f1_currently_sleeping")

    def test_is_named_for_the_state_not_the_action(self):
        switch, _, _ = rig()
        self.assertEqual(switch._attr_name, "Sleeping")

    def test_is_unknown_not_off_when_the_frame_does_not_report_the_state(self):
        # The payload varies by hardware: an absent key means "not supported
        # here" (the entity is unavailable), never "awake".
        coordinator = FakeCoordinator({"device_id": "d1", "attributes": {}})
        switch = load_sleeping_switch()(coordinator, FakeAPI(), "f1", "Kitchen")
        self.assertIsNone(switch.is_on)


class SleepingSwitchWriteTests(unittest.TestCase):
    def test_turn_on_sends_start_sleep_and_refreshes(self):
        switch, api, coordinator = rig()
        asyncio.run(switch.async_turn_on())
        self.assertEqual(api.calls, [("f1", "d1", True)])
        self.assertEqual(coordinator.refreshes, 1)

    def test_turn_off_sends_end_sleep_and_refreshes(self):
        switch, api, coordinator = rig()
        asyncio.run(switch.async_turn_off())
        self.assertEqual(api.calls, [("f1", "d1", False)])
        self.assertEqual(coordinator.refreshes, 1)

    def test_turn_on_is_sent_even_when_the_state_already_says_on(self):
        # A stale "on" after a natural wake must not stop the frame being
        # slept again: the action is explicit, never inferred from state.
        switch, api, _ = rig(sleeping=True)
        asyncio.run(switch.async_turn_on())
        self.assertEqual(api.calls, [("f1", "d1", True)])

    def test_falls_back_to_the_coordinators_cached_device_id(self):
        switch, api, _ = rig(data_device_id=None)
        switch.coordinator.device_id = "cached"
        asyncio.run(switch.async_turn_on())
        self.assertEqual(api.calls, [("f1", "cached", True)])

    def test_api_error_is_translated_and_nothing_is_refreshed(self):
        switch, api, coordinator = rig(error=SkylightAPIError("POST … → 500: nope"))
        with self.assertRaises(HomeAssistantError) as ctx:
            asyncio.run(switch.async_turn_on())
        self.assertIn("start_sleep", str(ctx.exception))
        self.assertIn("nope", str(ctx.exception))
        self.assertNotIn("re-authenticate", str(ctx.exception))
        # The attempt was made once; nothing else happened after it failed.
        self.assertEqual(api.calls, [("f1", "d1", True)])
        self.assertEqual(coordinator.refreshes, 0)

    def test_auth_error_carries_the_reauth_hint(self):
        switch, _, _ = rig(error=SkylightAuthError("401"))
        with self.assertRaises(HomeAssistantError) as ctx:
            asyncio.run(switch.async_turn_off())
        self.assertIn("re-authenticate", str(ctx.exception))

    def test_missing_device_id_fails_before_calling_skylight(self):
        switch, api, coordinator = rig(data_device_id=None)
        with self.assertRaises(HomeAssistantError):
            asyncio.run(switch.async_turn_on())
        self.assertEqual(api.calls, [])
        self.assertEqual(coordinator.refreshes, 0)


class SleepingSwitchRegistrationTests(unittest.TestCase):
    def test_setup_adds_the_switch_alongside_the_setting_switches(self):
        # A real call in async_setup_entry, not just the name in the source.
        tree = ast.parse((PKG / "switch.py").read_text(encoding="utf-8"))
        setup = next(n for n in tree.body
                     if isinstance(n, ast.AsyncFunctionDef) and n.name == "async_setup_entry")
        calls = [n for n in ast.walk(setup)
                 if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
                 and n.func.id == "SkylightSleepingSwitch"]
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(calls[0].args), 5)  # coordinator, api, frame_id, frame_name, entry (the sleep-now record lives in its options)

    def test_no_parallel_sleep_service(self):
        # docs/design.md principle 1: the action that flips a readable state
        # is the entity's own method, never a domain service beside it.
        services = (PKG / "services.yaml").read_text(encoding="utf-8")
        self.assertNotIn("sleep_now", services)
        self.assertNotIn("wake_now", services)


if __name__ == "__main__":
    unittest.main()
