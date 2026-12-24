"""Sleep now on a Calendar frame rides the schedule (#85) — RED first.

Wire-proven 2026-12-24 on a production Calendar frame: `start_sleep`/`end_sleep` only set a server flag (the
screen never changes, in or out of the schedule window); moving `sleeps_at` to a minute puts the screen to
sleep when that minute passes; moving `wakes_at` to a minute wakes it; restoring a time changes nothing; the
frame needs to see the new time before the minute passes. So: on = bedtime -> next minute; off = wake time ->
next minute, then both are put back; the real schedule is remembered in the entry so a restart can't leave a
stale bedtime; the switch state is the schedule and the clock (the flag is useless here).
"""
from __future__ import annotations

import ast
import asyncio
import unittest
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace as NS
from zoneinfo import ZoneInfo

from test_write_error_translation import (
    HomeAssistantError,
    SkylightAPIError,
    SkylightAuthError,
    load_raise_write_error,
)

PKG = Path(__file__).resolve().parents[1] / "custom_components" / "skylight"
CHICAGO = ZoneInfo("America/Chicago")


def load():
    tree = ast.parse((PKG / "switch.py").read_text(encoding="utf-8"))
    wanted = {"_in_window", "_next_minute", "_next_occurrence", "_parse_hhmm", "screen_asleep"}
    nodes = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in wanted]
    nodes.append(next(c for c in tree.body if isinstance(c, ast.ClassDef) and c.name == "SkylightSleepingSwitch"))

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

        async def async_added_to_hass(self):
            return None

        async def _async_patch(self, value):
            raise AssertionError("the schedule path patches through the frame device, not the state key")

    class SwitchEntity:
        pass

    future = ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0)
    scope = {
        "Any": object, "asyncio": asyncio, "date": date, "datetime": datetime, "time": time, "timedelta": timedelta,
        "SkylightDeviceEntity": SkylightDeviceEntity, "SwitchEntity": SwitchEntity,
        "HomeAssistantError": HomeAssistantError, "SkylightAPIError": SkylightAPIError, "SkylightAuthError": SkylightAuthError,
        "raise_write_error": load_raise_write_error(HomeAssistantError),
        "SLEEP_NOW_RECORD": "sleep_now",
        "callback": lambda fn: fn,
        "dt_util": NS(now=lambda: scope["_now"], as_local=lambda v: v),
        "_now": datetime(2026, 12, 24, 14, 0, 30, tzinfo=CHICAGO),
        "async_call_later": lambda hass, delay, action: scope["_later"].append((delay, action)) or (lambda: None),
        "_later": [],
    }
    exec(compile(ast.fix_missing_locations(ast.Module(body=[future, *nodes], type_ignores=[])), str(PKG / "switch.py"), "exec"), scope)  # noqa: S102
    return scope


class Entry:
    def __init__(self, options=None):
        self.options = dict(options or {})
        self.updates = 0


class Hass:
    def __init__(self, entry):
        self.config_entries = self
        self._entry = entry

    def async_create_task(self, coro):
        coro.close()  # the stub has no loop; nothing scheduled here is awaited by the tests
        return None

    def async_update_entry(self, entry, options=None, **kw):
        assert entry is self._entry
        entry.options = dict(options) if options is not None else dict(entry.options)
        entry.updates += 1


class FakeAPI:
    def __init__(self, error=None):
        self.error, self.patches, self.flags = error, [], []

    async def patch_device(self, frame_id, device_id, attributes):
        self.patches.append(dict(attributes))
        if self.error is not None:
            raise self.error

    async def set_device_sleeping(self, frame_id, device_id, sleeping):
        self.flags.append(sleeping)


class Coordinator:
    def __init__(self, attrs, role="calendar"):
        self.data = {"device_id": "d1", "attributes": {"role": role, **dict(attrs)}}
        self.device_id = "d1"
        self.refreshes = 0

    async def async_request_refresh(self):
        self.refreshes += 1

    def apply(self, patch):
        """What Skylight would then report back."""
        self.data["attributes"].update(patch)


class SleepNowTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.scope = load()
        self.scope["_now"] = datetime(2026, 12, 24, 14, 0, 30, tzinfo=CHICAGO)
        self.scope["_later"].clear()
        self.api = FakeAPI()
        self.coord = Coordinator({"currently_sleeping": False, "sleep_mode_on": True, "sleeps_at": "21:00", "wakes_at": "06:00"})
        self.entry = Entry()
        self.hass = Hass(self.entry)
        self.ent = self.scope["SkylightSleepingSwitch"](self.coord, self.api, "111", "Kitchen", self.entry)
        self.ent.hass = self.hass
        self.writes = 0
        self.ent.async_write_ha_state = lambda: setattr(self, "writes", self.writes + 1)

    # ── helpers ──────────────────────────────────────────────────────────────
    def test_the_window_wraps_around_midnight(self):
        f = self.scope["_in_window"]
        self.assertTrue(f(time(22, 0), time(21, 0), time(6, 0)))
        self.assertTrue(f(time(2, 0), time(21, 0), time(6, 0)))
        self.assertFalse(f(time(6, 0), time(21, 0), time(6, 0)))
        self.assertFalse(f(time(14, 0), time(21, 0), time(6, 0)))
        self.assertTrue(f(time(13, 0), time(9, 0), time(17, 0)))
        self.assertFalse(f(time(8, 0), time(9, 0), time(17, 0)))

    def test_the_next_minute_gives_the_frame_at_least_a_minute_to_see_it(self):
        f = self.scope["_next_minute"]
        self.assertEqual(f(datetime(2026, 12, 24, 14, 0, 30, tzinfo=CHICAGO)), datetime(2026, 12, 24, 14, 2, 0, tzinfo=CHICAGO))
        self.assertEqual(f(datetime(2026, 12, 24, 14, 0, 59, tzinfo=CHICAGO)), datetime(2026, 12, 24, 14, 2, 0, tzinfo=CHICAGO))
        self.assertEqual(f(datetime(2026, 12, 24, 14, 0, 0, tzinfo=CHICAGO)), datetime(2026, 12, 24, 14, 1, 0, tzinfo=CHICAGO))

    # ── state ────────────────────────────────────────────────────────────────
    def test_state_is_the_schedule_and_the_clock_not_the_flag(self):
        self.coord.apply({"currently_sleeping": True})  # the flag means nothing on a Calendar frame
        self.assertIs(self.ent.is_on, False)  # 14:00, outside 21:00–06:00
        self.scope["_now"] = datetime(2026, 12, 24, 23, 30, tzinfo=CHICAGO)
        self.assertIs(self.ent.is_on, True)
        self.coord.apply({"sleep_mode_on": False})
        self.assertIs(self.ent.is_on, False)  # the schedule is off: the frame never sleeps

    def test_the_binary_sensor_agrees_with_the_switch_on_a_calendar_frame(self):
        # Screen asleep used to read the flag, which stays false while the screen is off by schedule
        self.coord.apply({"currently_sleeping": False})
        self.scope["_now"] = datetime(2026, 12, 24, 23, 30, tzinfo=CHICAGO)
        tree = ast.parse((PKG / "binary_sensor.py").read_text(encoding="utf-8"))
        cls = next(c for c in tree.body if isinstance(c, ast.ClassDef) and c.name == "SkylightDeviceBinarySensor")

        class BinarySensorEntity:
            pass

        class Base:
            def __init__(self, coordinator, api, frame_id, frame_name, key):
                self.coordinator, self._key = coordinator, key

            @property
            def _raw_value(self):
                return ((self.coordinator.data or {}).get("attributes") or {}).get(self._key)

        scope = dict(self.scope, SkylightDeviceEntity=Base, BinarySensorEntity=BinarySensorEntity)
        future = ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0)
        exec(compile(ast.fix_missing_locations(ast.Module(body=[future, cls], type_ignores=[])), "binary_sensor.py", "exec"), scope)  # noqa: S102
        sensor = scope["SkylightDeviceBinarySensor"](self.coord, self.api, "111", "Kitchen", NS(key="currently_sleeping"))
        self.assertIs(sensor.is_on, True)
        self.assertIs(self.ent.is_on, True)
        self.scope["_now"] = datetime(2026, 12, 24, 14, 0, 30, tzinfo=CHICAGO)
        self.assertIs(sensor.is_on, False)

    async def test_the_edge_write_refreshes_so_screen_asleep_agrees(self):
        # Live 2026-12-24: the switch flipped on at the edge but Screen asleep waited for the next poll
        self.ent._write_state_at(datetime(2026, 12, 24, 14, 2, tzinfo=CHICAGO))
        self.scope["_now"] = datetime(2026, 12, 24, 14, 2, 20, tzinfo=CHICAGO)
        self.coord.apply({"sleeps_at": "14:02"})
        _delay, fire = self.scope["_later"][-1]
        self.hass.async_create_task = lambda coro: asyncio.ensure_future(coro)
        fire(None)
        await asyncio.sleep(0.01)
        self.assertGreater(self.writes, 0)
        self.assertEqual(self.coord.refreshes, 1)

    def test_a_missing_schedule_reads_unknown(self):
        self.coord.apply({"sleeps_at": None})
        self.assertIsNone(self.ent.is_on)

    def test_another_frame_role_keeps_the_flag(self):
        ent = self.scope["SkylightSleepingSwitch"](Coordinator({"currently_sleeping": True}, role="buddy"), self.api, "111", "Kitchen", self.entry)
        self.assertIs(ent.is_on, True)

    # ── on ───────────────────────────────────────────────────────────────────
    async def test_on_outside_the_window_moves_the_bedtime_to_the_next_minute_and_remembers_the_real_one(self):
        await self.ent.async_turn_on()
        self.assertEqual(self.api.patches, [{"sleeps_at": "14:02"}])
        self.assertEqual(self.api.flags, [])  # never the flag on a Calendar frame
        self.assertEqual(self.entry.options["sleep_now"], {"sleeps_at": "21:00", "wakes_at": "06:00", "phase": "sleeping", "edge": "2026-12-24T14:02:00-06:00"})
        self.assertGreaterEqual(len(self.scope["_later"]), 1)  # a state write is scheduled for the edge
        self.assertGreater(self.writes, 0)

    async def test_on_inside_the_window_writes_nothing(self):
        self.scope["_now"] = datetime(2026, 12, 24, 23, 30, tzinfo=CHICAGO)
        await self.ent.async_turn_on()
        self.assertEqual(self.api.patches, [])
        self.assertNotIn("sleep_now", self.entry.options)
        self.assertIs(self.ent.is_on, True)

    async def test_on_with_sleep_mode_off_is_an_error(self):
        self.coord.apply({"sleep_mode_on": False})
        with self.assertRaises(HomeAssistantError) as ctx:
            await self.ent.async_turn_on()
        self.assertIn("Sleep mode", str(ctx.exception))
        self.assertEqual(self.api.patches, [])

    async def test_on_twice_does_not_move_the_bedtime_again(self):
        await self.ent.async_turn_on()
        self.coord.apply(self.api.patches[-1])
        await self.ent.async_turn_on()
        self.assertEqual(len(self.api.patches), 1)

    # ── off ──────────────────────────────────────────────────────────────────
    async def test_off_after_an_override_requests_the_wake_edge_then_puts_the_schedule_back(self):
        await self.ent.async_turn_on()
        self.coord.apply(self.api.patches[-1])
        self.scope["_now"] = datetime(2026, 12, 24, 14, 30, 20, tzinfo=CHICAGO)  # asleep on the override
        await self.ent.async_turn_off()
        self.assertEqual(self.api.patches, [{"sleeps_at": "14:02"}, {"wakes_at": "14:32"}])
        self.assertEqual(self.entry.options["sleep_now"]["phase"], "waking")
        delay, fire = self.scope["_later"][-1]
        self.assertAlmostEqual(delay, 120, delta=1)  # the edge + 15 s, plus the helper's 5 s guard
        # the scheduled callback puts the schedule back and clears the record once the edge is behind us
        self.scope["_now"] = datetime(2026, 12, 24, 14, 32, 20, tzinfo=CHICAGO)
        self.hass.async_create_task = lambda coro: asyncio.ensure_future(coro)
        fire(None)
        await asyncio.sleep(0.01)
        self.assertEqual(self.api.patches[-1], {"sleeps_at": "21:00", "wakes_at": "06:00"})
        self.assertNotIn("sleep_now", self.entry.options)

    async def _sleep(self, seconds):
        self.sleeps.append(seconds)
        self.coord.apply(self.api.patches[-1])

    async def test_off_inside_the_natural_window_without_an_override_is_an_error(self):
        self.scope["_now"] = datetime(2026, 12, 24, 23, 30, tzinfo=CHICAGO)
        with self.assertRaises(HomeAssistantError) as ctx:
            await self.ent.async_turn_off()
        self.assertIn("06:00", str(ctx.exception))
        self.assertEqual(self.api.patches, [])

    async def test_off_outside_the_window_with_nothing_to_restore_writes_nothing(self):
        await self.ent.async_turn_off()
        self.assertEqual(self.api.patches, [])

    async def test_off_when_the_frame_already_woke_by_schedule_just_restores(self):
        await self.ent.async_turn_on()
        self.coord.apply(self.api.patches[-1])
        self.scope["_now"] = datetime(2026, 12, 25, 7, 0, tzinfo=CHICAGO)  # past the 06:00 wake
        await self.ent.async_turn_off()
        self.assertEqual(self.api.patches[1], {"sleeps_at": "21:00", "wakes_at": "06:00"})
        self.assertNotIn("sleep_now", self.entry.options)

    # ── restart safety ───────────────────────────────────────────────────────
    async def test_setup_restores_a_schedule_left_behind_by_a_restart(self):
        self.entry.options["sleep_now"] = {"sleeps_at": "21:00", "wakes_at": "06:00", "phase": "waking", "edge": "2026-12-24T14:32:00-06:00"}
        self.scope["_now"] = datetime(2026, 12, 24, 14, 40, tzinfo=CHICAGO)  # the edge has passed
        self.coord.apply({"wakes_at": "14:32", "sleeps_at": "14:01"})
        await self.ent.async_added_to_hass()
        self.assertEqual(self.api.patches, [{"sleeps_at": "21:00", "wakes_at": "06:00"}])
        self.assertNotIn("sleep_now", self.entry.options)

    async def test_setup_keeps_an_override_that_is_still_running(self):
        self.entry.options["sleep_now"] = {"sleeps_at": "21:00", "wakes_at": "06:00", "phase": "sleeping", "edge": "2026-12-24T14:01:00-06:00"}
        self.scope["_now"] = datetime(2026, 12, 24, 15, 0, tzinfo=CHICAGO)
        self.coord.apply({"sleeps_at": "14:01"})
        await self.ent.async_added_to_hass()
        self.assertEqual(self.api.patches, [])
        self.assertIn("sleep_now", self.entry.options)
        self.assertIs(self.ent.is_on, True)
        self.assertGreaterEqual(len(self.scope["_later"]), 1)  # something will put the bedtime back at the wake

    async def test_setup_restores_an_override_whose_window_has_ended(self):
        self.entry.options["sleep_now"] = {"sleeps_at": "21:00", "wakes_at": "06:00", "phase": "sleeping", "edge": "2026-12-24T14:01:00-06:00"}
        self.scope["_now"] = datetime(2026, 12, 25, 7, 0, tzinfo=CHICAGO)
        self.coord.apply({"sleeps_at": "14:01"})
        await self.ent.async_added_to_hass()
        self.assertEqual(self.api.patches, [{"sleeps_at": "21:00", "wakes_at": "06:00"}])

    # ── the options flow keeps the record ────────────────────────────────────
    async def test_saving_the_poll_intervals_keeps_the_sleep_now_record(self):
        tree = ast.parse((PKG / "config_flow.py").read_text(encoding="utf-8"))
        cls = next(c for c in tree.body if isinstance(c, ast.ClassDef) and c.name == "SkylightOptionsFlow")
        saved = {}

        class OptionsFlow:
            def async_create_entry(self, **kw):
                saved.update(kw)
                return kw

            def async_show_form(self, **kw):
                return kw

        vol = NS(Schema=lambda x: x, Optional=lambda k, default=None: k, All=lambda *a: a, Coerce=lambda f: f, Range=lambda **k: k, Required=lambda k: k)
        scope = {"OptionsFlow": OptionsFlow, "config_entries": NS(OptionsFlow=OptionsFlow), "vol": vol, "Any": object, "SCAN_INTERVAL_OPTIONS": {"calendar": 300}, "MIN_SCAN_INTERVAL": 60, "MAX_SCAN_INTERVAL": 3600, "SLEEP_NOW_RECORD": "sleep_now"}
        future = ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0)
        exec(compile(ast.fix_missing_locations(ast.Module(body=[future, cls], type_ignores=[])), "config_flow.py", "exec"), scope)  # noqa: S102
        record = {"sleeps_at": "21:00", "wakes_at": "06:00", "phase": "sleeping", "edge": "2026-12-24T14:02:00-06:00"}
        flow = scope["SkylightOptionsFlow"](Entry({"calendar": 300, "sleep_now": record}))
        await flow.async_step_init({"calendar": 600})
        self.assertEqual(saved["data"], {"calendar": 600, "sleep_now": record})
        saved.clear()
        await scope["SkylightOptionsFlow"](Entry({"calendar": 300})).async_step_init({"calendar": 600})
        self.assertEqual(saved["data"], {"calendar": 600})

    # ── the options flow keeps the record ────────────────────────────────────
    # ── errors ───────────────────────────────────────────────────────────────
    async def test_a_rejected_patch_is_translated_and_the_record_is_kept(self):
        self.api.error = SkylightAPIError("boom")
        with self.assertRaises(HomeAssistantError):
            await self.ent.async_turn_on()
        self.assertIn("sleep_now", self.entry.options)  # nothing was changed on the frame; the record is harmless and the next on retries


if __name__ == "__main__":
    unittest.main()
