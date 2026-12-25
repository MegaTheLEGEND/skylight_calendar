"""Sleep now on a Calendar frame rides the schedule (#85) — RED first.

Wire-proven 2026-12-24 on a production Calendar frame: `start_sleep`/`end_sleep` only set a server flag (the
screen never changes, in or out of the schedule window); moving `sleeps_at` to a minute puts the screen to
sleep when that minute passes; moving `wakes_at` to a minute wakes it; restoring a time changes nothing; the
frame needs to see the new time before the minute passes. So: on = bedtime -> next minute; off = wake time ->
next minute, then the schedule is put back; the real schedule is remembered in the entry so a restart can't
leave a stale bedtime; the switch state is the schedule and the clock (the flag is useless here).

State machine, as reviewed: the natural wake ends an override in the live path too (not only on setup); a
fast on/off/on cancels a pending wake instead of colliding two edges on one minute; the restore puts back only
what the override moved; every edge re-arms the next; a failed setup-time restore retries instead of taking the
entity down.
"""
from __future__ import annotations

import ast
import asyncio
import unittest
from datetime import date, datetime, time, timedelta
from pathlib import Path
from types import SimpleNamespace as NS
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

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
    wanted = {"_in_window", "_next_minute", "_next_occurrence", "_parse_hhmm", "screen_asleep", "frame_now", "frame_zone"}
    nodes = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in wanted]
    nodes.append(next(c for c in tree.body if isinstance(c, ast.ClassDef) and c.name == "SkylightSleepingSwitch"))

    class SkylightDeviceEntity:
        def __init__(self, coordinator, api, frame_id, frame_name, key, unique_suffix=None):
            self.coordinator = coordinator
            self._api = api
            self._frame_id = frame_id
            self._frame_name = frame_name
            self._key = key
            self._attr_unique_id = f"skylight_{frame_id}_{unique_suffix or key}"
            self._on_remove = []

        @property
        def _raw_value(self):
            return ((self.coordinator.data or {}).get("attributes") or {}).get(self._key)

        def async_on_remove(self, callback):
            self._on_remove.append(callback)

        async def async_added_to_hass(self):
            return None

        def remove(self):
            for callback in self._on_remove:
                callback()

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
        "_LOGGER": NS(warning=lambda *a, **k: scope["_warnings"].append(a)),
        "_warnings": [],
        "dt_util": NS(now=lambda tz=None: scope["_now"] if tz is None else scope["_now"].astimezone(tz), as_local=lambda v: v),
        "ZoneInfo": ZoneInfo,
        "ZoneInfoNotFoundError": ZoneInfoNotFoundError,
        "_now": datetime(2026, 12, 24, 14, 0, 30, tzinfo=CHICAGO),
        "_later": [],
    }

    def _sched(at, action, kind):
        entry = [at, action, kind]
        scope["_later"].append(entry)

        def _cancel():
            if entry in scope["_later"]:
                scope["_later"].remove(entry)

        return _cancel

    scope["async_call_later"] = lambda hass, delay, action: _sched(scope["_now"] + timedelta(seconds=delay), action, "later")
    scope["async_track_point_in_time"] = lambda hass, action, point: _sched(point, action, "point")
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
        return asyncio.ensure_future(coro)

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
        self.coord = Coordinator({"currently_sleeping": False, "sleep_mode_on": True, "sleeps_at": "21:00", "wakes_at": "06:00", "timezone": "America/Chicago"})
        self.entry = Entry()
        self.hass = Hass(self.entry)
        self.ent = self.scope["SkylightSleepingSwitch"](self.coord, self.api, "111", "Kitchen", self.entry)
        self.ent.hass = self.hass
        self.writes = 0
        self.ent.async_write_ha_state = lambda: setattr(self, "writes", self.writes + 1)

    # ── helpers ──────────────────────────────────────────────────────────────
    def test_the_window_wraps_around_midnight_and_equal_times_are_no_window(self):
        f = self.scope["_in_window"]
        self.assertTrue(f(time(22, 0), time(21, 0), time(6, 0)))
        self.assertTrue(f(time(2, 0), time(21, 0), time(6, 0)))
        self.assertFalse(f(time(6, 0), time(21, 0), time(6, 0)))
        self.assertFalse(f(time(14, 0), time(21, 0), time(6, 0)))
        self.assertTrue(f(time(13, 0), time(9, 0), time(17, 0)))
        self.assertFalse(f(time(8, 0), time(9, 0), time(17, 0)))
        self.assertFalse(f(time(14, 32), time(14, 32), time(14, 32)))

    def test_the_next_minute_gives_the_frame_at_least_a_minute_to_see_it(self):
        f = self.scope["_next_minute"]
        self.assertEqual(f(datetime(2026, 12, 24, 14, 0, 30, tzinfo=CHICAGO)), datetime(2026, 12, 24, 14, 2, 0, tzinfo=CHICAGO))
        self.assertEqual(f(datetime(2026, 12, 24, 14, 0, 59, tzinfo=CHICAGO)), datetime(2026, 12, 24, 14, 2, 0, tzinfo=CHICAGO))
        self.assertEqual(f(datetime(2026, 12, 24, 14, 0, 0, tzinfo=CHICAGO)), datetime(2026, 12, 24, 14, 1, 0, tzinfo=CHICAGO))

    async def fire(self, index=-1):
        """Run one scheduled callback as Home Assistant would (on the loop)."""
        entry = self.scope["_later"][index]
        self.scope["_later"].remove(entry)  # one-shot, like the real schedulers
        at, action, _kind = entry
        self.scope["_now"] = max(self.scope["_now"], at)
        task = action(None)
        if task is not None:
            await task  # the awaitable action was created as a task; let it finish
        await asyncio.sleep(0)

    # ── state ────────────────────────────────────────────────────────────────
    def test_state_is_the_schedule_and_the_clock_not_the_flag(self):
        self.coord.apply({"currently_sleeping": True})  # the flag means nothing on a Calendar frame
        self.assertIs(self.ent.is_on, False)  # 14:00, outside 21:00–06:00
        self.scope["_now"] = datetime(2026, 12, 24, 23, 30, tzinfo=CHICAGO)
        self.assertIs(self.ent.is_on, True)
        self.coord.apply({"sleep_mode_on": False})
        self.assertIs(self.ent.is_on, False)  # the schedule is off: the frame never sleeps

    def test_a_missing_schedule_reads_unknown(self):
        self.coord.apply({"sleeps_at": None})
        self.assertIsNone(self.ent.is_on)

    def test_another_frame_role_keeps_the_flag(self):
        ent = self.scope["SkylightSleepingSwitch"](Coordinator({"currently_sleeping": True}, role="buddy"), self.api, "111", "Kitchen", self.entry)
        self.assertIs(ent.is_on, True)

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

    # ── on ───────────────────────────────────────────────────────────────────
    async def test_on_outside_the_window_moves_the_bedtime_and_remembers_the_real_one(self):
        await self.ent.async_turn_on()
        self.assertEqual(self.api.patches, [{"sleeps_at": "14:02"}])
        self.assertEqual(self.api.flags, [])  # never the flag on a Calendar frame
        self.assertEqual(
            self.entry.options["sleep_now"],
            {"sleeps_at": "21:00", "phase": "sleeping", "edge": "2026-12-24T14:02:00-06:00", "sleep_edge": "2026-12-24T14:02:00-06:00"},
        )
        self.assertGreater(self.writes, 0)
        self.assertEqual(self.coord.refreshes, 1)  # the PATCH asked for a poll so the time entity follows
        self.assertEqual([at for at, _a, _k in self.scope["_later"]], [datetime(2026, 12, 24, 14, 2, 5, tzinfo=CHICAGO)])  # the bedtime edge; its callback arms the natural wake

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

    async def test_on_twice_while_asleep_does_nothing_more(self):
        await self.ent.async_turn_on()
        self.coord.apply(self.api.patches[-1])
        self.scope["_now"] = datetime(2026, 12, 24, 14, 5, tzinfo=CHICAGO)  # past the edge
        n = len(self.scope["_later"])
        await self.ent.async_turn_on()
        self.assertEqual(len(self.api.patches), 1)
        self.assertEqual(len(self.scope["_later"]), n)
        self.assertIs(self.ent.is_on, True)

    async def test_a_rejected_bedtime_patch_is_retried_by_the_next_on(self):
        self.api.error = SkylightAPIError("boom")
        with self.assertRaises(HomeAssistantError):
            await self.ent.async_turn_on()
        self.assertIn("sleep_now", self.entry.options)  # nothing moved; the record is harmless
        self.api.error = None
        await self.ent.async_turn_on()
        self.assertEqual(self.api.patches, [{"sleeps_at": "14:02"}] * 2)  # the failed call, then the retry

    # ── the natural wake ends the override in the live path (the review's blocker) ──
    async def test_the_natural_wake_puts_the_bedtime_back_without_a_restart(self):
        await self.ent.async_turn_on()
        self.coord.apply(self.api.patches[-1])
        writes_before, refreshes_before = self.writes, self.coord.refreshes
        await self.fire(0)  # the bedtime edge: state written and refreshed, nothing restored (no coord.apply: the write-through carries the new bedtime)
        self.assertEqual(len(self.api.patches), 1)
        self.assertIs(self.ent.is_on, True)  # the PATCH was folded into the cached schedule at once
        self.assertEqual(self.writes, writes_before + 1)  # Live 2026-12-24: the switch stayed off at the edge without this
        self.assertEqual(self.coord.refreshes, refreshes_before + 1)
        self.assertEqual([(at, kind) for at, _a, kind in self.scope["_later"]], [(datetime(2026, 12, 25, 6, 0, 5, tzinfo=CHICAGO), "point")])  # hours away: wall clock
        self.scope["_now"] = datetime(2026, 12, 25, 6, 0, 5, tzinfo=CHICAGO)  # the next morning
        await self.fire(-1)
        self.assertEqual(self.api.patches[-1], {"sleeps_at": "21:00"})  # only what the override moved
        self.assertNotIn("sleep_now", self.entry.options)
        self.coord.apply(self.api.patches[-1])
        self.assertIs(self.ent.is_on, False)
        self.scope["_now"] = datetime(2026, 12, 25, 20, 0, 30, tzinfo=CHICAGO)  # the next evening
        self.scope["_later"].clear()
        await self.ent.async_turn_on()
        self.assertEqual(self.api.patches[-1], {"sleeps_at": "20:02"})

    async def test_a_stale_record_from_before_the_natural_wake_is_restored_by_the_next_on(self):
        await self.ent.async_turn_on()
        self.coord.apply(self.api.patches[-1])
        self.scope["_now"] = datetime(2026, 12, 25, 7, 0, tzinfo=CHICAGO)  # awake, record still there
        self.scope["_later"].clear()
        await self.ent.async_turn_on()
        self.assertEqual(self.api.patches[-2:], [{"sleeps_at": "21:00"}, {"sleeps_at": "07:01"}])
        self.assertEqual(self.entry.options["sleep_now"]["phase"], "sleeping")

    # ── off ──────────────────────────────────────────────────────────────────
    async def test_off_after_an_override_requests_the_wake_edge_then_puts_the_schedule_back(self):
        await self.ent.async_turn_on()
        self.coord.apply(self.api.patches[-1])
        self.scope["_now"] = datetime(2026, 12, 24, 14, 30, 20, tzinfo=CHICAGO)  # asleep on the override
        self.scope["_later"].clear()
        await self.ent.async_turn_off()
        self.assertEqual(self.api.patches[-1], {"wakes_at": "14:32"})
        self.assertEqual(self.entry.options["sleep_now"]["phase"], "waking")
        self.assertEqual(self.entry.options["sleep_now"]["wakes_at"], "06:00")  # what was moved aside, captured now
        at, _action, kind = self.scope["_later"][-1]
        self.assertEqual(at, datetime(2026, 12, 24, 14, 32, 35, tzinfo=CHICAGO))  # the frame must see the wake minute first (margin + guard)
        self.assertEqual(kind, "later")
        await self.fire(-1)
        self.assertEqual(self.api.patches[-1], {"sleeps_at": "21:00", "wakes_at": "06:00"})
        self.assertNotIn("sleep_now", self.entry.options)
        self.assertEqual(self.scope["_later"][-1][0], datetime(2026, 12, 24, 21, 0, 5, tzinfo=CHICAGO))  # back on the natural edges

    async def test_off_before_the_wake_edge_on_setup_does_not_restore_yet(self):
        # HA restarted 30 s before the pending wake edge: restoring now would cancel the wake
        edge = self.scope["_now"] + timedelta(seconds=30)
        self.entry.options["sleep_now"] = {"sleeps_at": "21:00", "wakes_at": "06:00", "phase": "waking", "edge": edge.isoformat(), "sleep_edge": "2026-12-24T14:02:00-06:00"}
        self.coord.apply({"sleeps_at": "14:02", "wakes_at": edge.strftime("%H:%M")})  # the frame holds the moved times
        self.scope["_later"].clear()
        await self.ent.async_added_to_hass()
        self.assertEqual(self.api.patches, [])
        self.assertIn("sleep_now", self.entry.options)
        self.assertEqual(self.scope["_later"][-1][0], edge + timedelta(seconds=35))
        await self.fire(-1)
        self.assertEqual(self.api.patches, [{"sleeps_at": "21:00", "wakes_at": "06:00"}])
        self.assertNotIn("sleep_now", self.entry.options)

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
        self.assertEqual(self.api.patches[-1], {"sleeps_at": "21:00"})
        self.assertNotIn("sleep_now", self.entry.options)

    async def test_a_wakes_at_changed_during_the_override_survives_the_restore(self):
        # the README tells people to change Wakes at to wake early; the restore must not undo that
        await self.ent.async_turn_on()
        self.coord.apply(self.api.patches[-1])
        self.coord.apply({"wakes_at": "07:00"})  # the user, during the override
        self.scope["_now"] = datetime(2026, 12, 25, 6, 30, tzinfo=CHICAGO)  # still asleep on the override
        self.scope["_later"].clear()
        await self.ent.async_turn_off()
        self.assertEqual(self.api.patches[-1], {"wakes_at": "06:31"})
        self.assertEqual(self.entry.options["sleep_now"]["wakes_at"], "07:00")
        await self.fire(-1)
        self.assertEqual(self.api.patches[-1], {"sleeps_at": "21:00", "wakes_at": "07:00"})

    async def test_on_during_a_pending_wake_cancels_the_wake_instead_of_colliding_edges(self):
        await self.ent.async_turn_on()
        self.coord.apply(self.api.patches[-1])
        self.scope["_now"] = datetime(2026, 12, 24, 14, 30, 20, tzinfo=CHICAGO)
        await self.ent.async_turn_off()
        self.coord.apply(self.api.patches[-1])
        self.scope["_now"] = datetime(2026, 12, 24, 14, 31, 0, tzinfo=CHICAGO)  # before the 14:32 wake edge
        n = len(self.api.patches)
        await self.ent.async_turn_on()
        self.assertEqual(self.api.patches[n], {"wakes_at": "06:00"})  # the frame never sees the wake minute
        self.assertEqual(self.entry.options["sleep_now"]["phase"], "sleeping")
        self.coord.apply(self.api.patches[-1])
        self.assertIs(self.ent.is_on, True)
        self.assertNotEqual(self.coord.data["attributes"]["sleeps_at"], self.coord.data["attributes"]["wakes_at"])
        self.assertIn("wakes_at", self.entry.options["sleep_now"])  # still carried from the cancelled wake…
        self.assertEqual([at for at, _a, _k in self.scope["_later"]], [datetime(2026, 12, 25, 6, 0, 5, tzinfo=CHICAGO)])  # the real wake, not the cancelled minute
        self.scope["_now"] = datetime(2026, 12, 25, 6, 0, 5, tzinfo=CHICAGO)
        await self.fire(-1)  # …but the natural wake puts back only the bedtime
        self.assertEqual(self.api.patches[-1], {"sleeps_at": "21:00"})
        self.assertNotIn("sleep_now", self.entry.options)

    async def test_off_twice_while_waking_changes_nothing(self):
        await self.ent.async_turn_on()
        self.coord.apply(self.api.patches[-1])
        self.scope["_now"] = datetime(2026, 12, 24, 14, 30, 20, tzinfo=CHICAGO)
        await self.ent.async_turn_off()
        n = len(self.api.patches)
        await self.ent.async_turn_off()
        self.assertEqual(len(self.api.patches), n)

    # ── restart safety ───────────────────────────────────────────────────────
    async def test_setup_restores_a_schedule_left_behind_by_a_restart(self):
        self.entry.options["sleep_now"] = {"sleeps_at": "21:00", "wakes_at": "06:00", "phase": "waking", "edge": "2026-12-24T14:32:00-06:00", "sleep_edge": "2026-12-24T14:02:00-06:00"}
        self.scope["_now"] = datetime(2026, 12, 24, 14, 40, tzinfo=CHICAGO)  # the edge has passed
        self.coord.apply({"wakes_at": "14:32", "sleeps_at": "14:02"})
        await self.ent.async_added_to_hass()
        self.assertEqual(self.api.patches, [{"sleeps_at": "21:00", "wakes_at": "06:00"}])
        self.assertNotIn("sleep_now", self.entry.options)

    async def test_setup_keeps_an_override_that_is_still_running(self):
        self.entry.options["sleep_now"] = {"sleeps_at": "21:00", "phase": "sleeping", "edge": "2026-12-24T14:02:00-06:00", "sleep_edge": "2026-12-24T14:02:00-06:00"}
        self.scope["_now"] = datetime(2026, 12, 24, 15, 0, tzinfo=CHICAGO)
        self.coord.apply({"sleeps_at": "14:02"})
        await self.ent.async_added_to_hass()
        self.assertEqual(self.api.patches, [])
        self.assertIn("sleep_now", self.entry.options)
        self.assertIs(self.ent.is_on, True)
        self.assertEqual([at for at, _a, _k in self.scope["_later"]], [datetime(2026, 12, 25, 6, 0, 5, tzinfo=CHICAGO)])  # the natural wake will end it

    async def test_setup_keeps_an_override_whose_bedtime_edge_is_still_ahead(self):
        # a restart a few seconds after turning on must not cancel the sleep the user just asked for
        self.entry.options["sleep_now"] = {"sleeps_at": "21:00", "phase": "sleeping", "edge": "2026-12-24T14:02:00-06:00", "sleep_edge": "2026-12-24T14:02:00-06:00"}
        self.scope["_now"] = datetime(2026, 12, 24, 14, 1, 30, tzinfo=CHICAGO)
        self.coord.apply({"sleeps_at": "14:02"})
        await self.ent.async_added_to_hass()
        self.assertEqual(self.api.patches, [])
        self.assertIn("sleep_now", self.entry.options)
        self.assertEqual(len(self.scope["_later"]), 2)

    async def test_setup_restores_an_override_whose_window_has_ended(self):
        self.entry.options["sleep_now"] = {"sleeps_at": "21:00", "phase": "sleeping", "edge": "2026-12-24T14:02:00-06:00", "sleep_edge": "2026-12-24T14:02:00-06:00"}
        self.scope["_now"] = datetime(2026, 12, 25, 7, 0, tzinfo=CHICAGO)
        self.coord.apply({"sleeps_at": "14:02"})
        await self.ent.async_added_to_hass()
        self.assertEqual(self.api.patches, [{"sleeps_at": "21:00"}])

    async def test_setup_without_a_record_arms_the_next_edge_and_each_edge_re_arms(self):
        await self.ent.async_added_to_hass()
        self.assertEqual(self.api.patches, [])
        self.assertEqual(self.scope["_later"][-1][0], datetime(2026, 12, 24, 21, 0, 5, tzinfo=CHICAGO))  # the 21:00 bedtime (+ the guard)
        writes_before, refreshes_before = self.writes, self.coord.refreshes
        await self.fire(0)  # 21:00: state written, refresh asked, the next edge (06:00) armed
        self.assertEqual(self.writes, writes_before + 1)
        self.assertEqual(self.coord.refreshes, refreshes_before + 1)
        self.assertEqual(self.scope["_later"][-1][0], datetime(2026, 12, 25, 6, 0, 5, tzinfo=CHICAGO))

    async def test_a_failed_setup_restore_keeps_the_entity_and_retries(self):
        self.entry.options["sleep_now"] = {"sleeps_at": "21:00", "phase": "sleeping", "edge": "2026-12-24T14:02:00-06:00", "sleep_edge": "2026-12-24T14:02:00-06:00"}
        self.scope["_now"] = datetime(2026, 12, 25, 7, 0, tzinfo=CHICAGO)
        self.api.error = SkylightAPIError("down")
        self.coord.apply({"sleeps_at": "14:02"})  # the frame still holds the moved bedtime
        await self.ent.async_added_to_hass()  # must not raise
        self.assertEqual(len(self.scope["_warnings"]), 1)
        self.assertIn("sleep_now", self.entry.options)
        self.assertEqual(self.scope["_later"][-1][0], self.scope["_now"] + timedelta(seconds=65))
        self.api.error = None
        await self.fire(-1)
        self.assertEqual(self.api.patches[-1], {"sleeps_at": "21:00"})
        self.assertNotIn("sleep_now", self.entry.options)

    # ── timers: one per role, cancelled with the entity, retried on failure (review round 2) ──
    async def test_setup_with_an_unknown_schedule_arms_nothing_and_keeps_the_entity(self):
        # Before the first refresh completes the schedule is unknown: setup must neither raise nor arm a timer at nothing
        self.coord.apply({"sleeps_at": None, "wakes_at": None})
        await self.ent.async_added_to_hass()
        self.assertEqual(self.scope["_later"], [])
        self.assertIsNone(self.ent.is_on)

    async def test_timers_are_cancelled_with_the_entity(self):
        await self.ent.async_added_to_hass()
        self.assertEqual(len(self.scope["_later"]), 1)
        self.ent.remove()
        self.assertEqual(self.scope["_later"], [])
        self.assertEqual(self.ent._unsub, {})

    async def test_callbacks_do_not_accumulate_across_overrides(self):
        for day in (24, 25):
            self.scope["_now"] = datetime(2026, 12, day, 14, 0, 30, tzinfo=CHICAGO)
            await self.ent.async_turn_on()
            self.coord.apply(self.api.patches[-1])
            await self.fire(0)  # the bedtime edge arms the wake (replacing any older wake timer)
            self.assertEqual(len(self.scope["_later"]), 1)
            self.scope["_now"] = datetime(2026, 12, day + 1, 6, 0, 5, tzinfo=CHICAGO)
            await self.fire(-1)  # the natural wake restores and arms the next edge
            self.assertEqual(len(self.scope["_later"]), 1)
            self.assertNotIn("sleep_now", self.entry.options)
        self.assertEqual(self.scope["_later"][0][0], datetime(2026, 12, 26, 21, 0, 5, tzinfo=CHICAGO))

    async def test_a_failed_restore_on_the_wake_edge_is_retried_with_backoff(self):
        await self.ent.async_turn_on()
        self.coord.apply(self.api.patches[-1])
        await self.fire(0)
        self.scope["_now"] = datetime(2026, 12, 25, 6, 0, 5, tzinfo=CHICAGO)
        self.api.error = SkylightAPIError("down")
        await self.fire(-1)
        self.assertEqual(len(self.scope["_warnings"]), 1)
        self.assertIn("sleep_now", self.entry.options)  # the bedtime is still moved: the record stays until it is back
        self.assertEqual(self.scope["_later"][-1][0], self.scope["_now"] + timedelta(seconds=65))
        self.scope["_now"] += timedelta(seconds=65)
        await self.fire(-1)  # fails again: still retrying, further apart
        self.assertEqual(len(self.scope["_warnings"]), 2)
        self.assertEqual(self.scope["_later"][-1][0], self.scope["_now"] + timedelta(seconds=125))
        self.assertIn("sleep_now", self.entry.options)
        self.api.error = None
        self.scope["_now"] += timedelta(seconds=125)
        await self.fire(-1)
        self.assertEqual(self.api.patches[-1], {"sleeps_at": "21:00"})
        self.assertNotIn("sleep_now", self.entry.options)
        self.assertEqual(self.ent._retry_delay, timedelta(seconds=60))  # back to the first delay after a success

    async def test_a_second_setup_failure_keeps_retrying(self):
        self.entry.options["sleep_now"] = {"sleeps_at": "21:00", "phase": "sleeping", "edge": "2026-12-24T14:02:00-06:00", "sleep_edge": "2026-12-24T14:02:00-06:00"}
        self.scope["_now"] = datetime(2026, 12, 25, 7, 0, tzinfo=CHICAGO)
        self.api.error = SkylightAPIError("down")
        self.coord.apply({"sleeps_at": "14:02"})  # the frame still holds the moved bedtime
        await self.ent.async_added_to_hass()
        await self.fire(-1)  # the retry fails too
        self.assertEqual(len(self.scope["_warnings"]), 2)
        self.assertIn("sleep_now", self.entry.options)
        self.assertEqual(self.scope["_later"][-1][0], self.scope["_now"] + timedelta(seconds=125))

    async def test_a_sleeps_at_changed_during_the_override_survives_the_restore(self):
        await self.ent.async_turn_on()
        self.coord.apply(self.api.patches[-1])
        self.coord.apply({"sleeps_at": "20:30"})  # the user, during the override
        self.scope["_now"] = datetime(2026, 12, 25, 6, 0, 5, tzinfo=CHICAGO)
        n = len(self.api.patches)
        await self.fire(-1)
        self.assertEqual(len(self.api.patches), n)  # nothing written: the bedtime on the frame is the user's now
        self.assertNotIn("sleep_now", self.entry.options)
        self.assertEqual(self.scope["_later"][-1][0], datetime(2026, 12, 25, 20, 30, 5, tzinfo=CHICAGO))  # back on the natural edges

    async def test_on_too_close_to_the_wake_edge_starts_over_instead_of_cancelling(self):
        await self.ent.async_turn_on()
        self.coord.apply(self.api.patches[-1])
        self.scope["_now"] = datetime(2026, 12, 24, 14, 30, 20, tzinfo=CHICAGO)
        await self.ent.async_turn_off()
        self.coord.apply(self.api.patches[-1])
        self.scope["_now"] = datetime(2026, 12, 24, 14, 31, 10, tzinfo=CHICAGO)  # 50 s before the wake edge: the frame can't be told in time
        n = len(self.api.patches)
        await self.ent.async_turn_on()
        self.assertEqual(self.api.patches[n], {"sleeps_at": "21:00", "wakes_at": "06:00"})  # the schedule back first…
        self.assertEqual(self.api.patches[n + 1], {"sleeps_at": "14:33"})  # …then a fresh bedtime
        self.assertEqual(self.entry.options["sleep_now"]["phase"], "sleeping")
        self.assertEqual(self.scope["_later"][-1][0], datetime(2026, 12, 24, 14, 33, 5, tzinfo=CHICAGO))

    async def test_on_once_the_wake_edge_has_passed_starts_over(self):
        self.entry.options["sleep_now"] = {"sleeps_at": "21:00", "wakes_at": "06:00", "phase": "waking", "edge": "2026-12-24T14:32:00-06:00", "sleep_edge": "2026-12-24T14:02:00-06:00"}
        self.coord.apply({"sleeps_at": "14:02", "wakes_at": "14:32"})
        self.scope["_now"] = datetime(2026, 12, 24, 14, 32, 40, tzinfo=CHICAGO)  # inside the margin, before the restore fires
        await self.ent.async_turn_on()
        self.assertEqual(self.api.patches[0], {"sleeps_at": "21:00", "wakes_at": "06:00"})  # the record's times are put back before anything new
        self.assertEqual(self.api.patches[1], {"sleeps_at": "14:34"})
        self.assertEqual(self.entry.options["sleep_now"]["sleeps_at"], "21:00")

    async def test_setup_inside_the_wake_margin_waits_it_out(self):
        edge = self.scope["_now"] - timedelta(seconds=10)
        self.entry.options["sleep_now"] = {"sleeps_at": "21:00", "wakes_at": "06:00", "phase": "waking", "edge": edge.isoformat(), "sleep_edge": "2026-12-24T14:02:00-06:00"}
        self.coord.apply({"sleeps_at": "14:02", "wakes_at": edge.strftime("%H:%M")})
        await self.ent.async_added_to_hass()
        self.assertEqual(self.api.patches, [])
        self.assertEqual(self.scope["_later"][-1][0], edge + timedelta(seconds=35))

    async def test_off_with_sleep_mode_turned_off_mid_override_just_restores(self):
        await self.ent.async_turn_on()
        self.coord.apply(self.api.patches[-1])
        self.coord.apply({"sleep_mode_on": False})
        self.scope["_now"] = datetime(2026, 12, 24, 14, 30, tzinfo=CHICAGO)  # inside the override window
        self.assertIs(self.ent.is_on, False)
        n = len(self.api.patches)
        await self.ent.async_turn_off()
        self.assertEqual(self.api.patches[n:], [{"sleeps_at": "21:00"}])  # no wake edge to request
        self.assertNotIn("sleep_now", self.entry.options)

    async def test_a_missing_wake_time_at_the_bedtime_edge_keeps_the_override_and_looks_again(self):
        await self.ent.async_turn_on()
        self.coord.apply(self.api.patches[-1])
        self.coord.apply({"wakes_at": None})
        await self.fire(0)
        self.assertEqual(len(self.api.patches), 1)
        self.assertIn("sleep_now", self.entry.options)
        self.assertEqual(self.scope["_later"][-1][0], self.scope["_now"] + timedelta(seconds=65))

    def _sensor(self):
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
        return scope["SkylightDeviceBinarySensor"](self.coord, self.api, "111", "Kitchen", NS(key="currently_sleeping"))

    # ── co-maintainer feedback on #86 ────────────────────────────────────────
    async def test_a_second_on_before_the_bedtime_edge_does_nothing(self):
        # Reported on #86: a second on looked like it rescheduled the sleep
        await self.ent.async_turn_on()
        self.coord.apply(self.api.patches[-1])
        self.scope["_now"] = datetime(2026, 12, 24, 14, 1, 30, tzinfo=CHICAGO)  # before the 14:02 edge
        timers = list(self.scope["_later"])
        await self.ent.async_turn_on()
        self.assertEqual(self.api.patches, [{"sleeps_at": "14:02"}])  # no restore, no new bedtime
        self.assertEqual(self.entry.options["sleep_now"]["edge"], "2026-12-24T14:02:00-06:00")
        self.assertEqual(self.scope["_later"], timers)

    async def test_the_switch_is_on_at_once_with_the_pending_edge_while_the_sensor_waits_for_the_frame(self):
        self.scope["_now"] = datetime(2026, 12, 24, 14, 0, 30, tzinfo=CHICAGO)
        await self.ent.async_turn_on()
        self.assertIs(self.ent.is_on, True)  # asked for, so on from now
        self.assertEqual(self.ent.extra_state_attributes, {"pending": "2026-12-24T14:02:00-06:00"})
        self.coord.apply(self.api.patches[-1])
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
        self.assertIs(sensor.is_on, False)  # the screen is still lit
        await self.fire(0)  # the edge
        self.assertIs(sensor.is_on, True)
        self.assertIs(self.ent.is_on, True)
        self.assertEqual(self.ent.extra_state_attributes, {"pending": "2026-12-24T14:02:00-06:00"})  # the frame may act a few seconds after the minute
        self.scope["_now"] = datetime(2026, 12, 24, 14, 2, 35, tzinfo=CHICAGO)
        self.assertEqual(self.ent.extra_state_attributes, {})  # nothing pending any more

    async def test_the_schedule_runs_on_the_frame_s_clock_not_home_assistant_s(self):
        # The frame is in Berlin; Home Assistant (and the test clock) in Chicago
        self.coord.apply({"timezone": "Europe/Berlin"})
        self.scope["_now"] = datetime(2026, 12, 24, 14, 0, 30, tzinfo=CHICAGO)  # 21:00 in Berlin: inside 21:00–06:00
        self.assertIs(self.ent.is_on, True)
        self.assertIs(self._sensor().is_on, True)  # the sensor reads the screen on the frame's clock too
        await self.ent.async_turn_on()
        self.assertEqual(self.api.patches, [])  # already asleep by the frame's clock
        self.scope["_now"] = datetime(2026, 12, 24, 13, 0, 30, tzinfo=CHICAGO)  # 20:00 in Berlin
        self.assertIs(self.ent.is_on, False)
        await self.ent.async_turn_on()
        self.assertEqual(self.api.patches, [{"sleeps_at": "20:02"}])  # the frame's local next minute
        self.assertEqual(self.ent.extra_state_attributes, {"pending": "2026-12-24T20:02:00+01:00"})
        self.assertEqual(self.scope["_later"][-1][2], "later")  # about 90 s away on the real clock

    async def test_without_a_usable_frame_time_zone_home_assistant_s_clock_is_used(self):
        self.coord.apply({"timezone": "Mars/Olympus_Mons"})
        self.assertEqual(self.ent.extra_state_attributes, {})
        self.assertIs(self.ent.is_on, False)  # 14:00 Chicago, outside 21:00–06:00

    # ── round-3 nits ─────────────────────────────────────────────────────────
    async def test_off_again_after_a_rejected_wake_patch_requests_the_edge_again(self):
        await self.ent.async_turn_on()
        self.coord.apply(self.api.patches[-1])
        self.scope["_now"] = datetime(2026, 12, 24, 14, 30, 20, tzinfo=CHICAGO)
        self.api.error = SkylightAPIError("down")
        with self.assertRaises(HomeAssistantError):
            await self.ent.async_turn_off()
        self.api.error = None
        self.assertEqual(self.coord.data["attributes"]["wakes_at"], "06:00")  # the write-through never happened
        self.scope["_now"] = datetime(2026, 12, 24, 14, 30, 40, tzinfo=CHICAGO)
        await self.ent.async_turn_off()  # inside the lead window of the failed edge: not "already waking"
        self.assertEqual(self.api.patches[-1], {"wakes_at": "14:32"})
        self.assertEqual(self.scope["_later"][-1][0], datetime(2026, 12, 24, 14, 32, 35, tzinfo=CHICAGO))

    async def test_an_off_cycle_leaves_only_the_edge_timer(self):
        await self.ent.async_turn_on()
        self.coord.apply(self.api.patches[-1])
        await self.fire(0)  # the bedtime edge arms the natural wake
        self.assertEqual(sorted(self.ent._unsub), ["wake"])
        self.scope["_now"] = datetime(2026, 12, 24, 14, 30, 20, tzinfo=CHICAGO)
        await self.ent.async_turn_off()
        await self.fire(-1)
        self.assertEqual(sorted(self.ent._unsub), ["edge"])

    async def test_an_unreadable_record_is_treated_as_no_record(self):
        self.entry.options["sleep_now"] = {"sleeps_at": "21:00", "phase": "sleeping"}  # no edge: not a record we wrote
        await self.ent.async_added_to_hass()  # must not raise
        self.assertEqual(self.api.patches, [])
        self.assertEqual(self.scope["_later"][-1][0], datetime(2026, 12, 24, 21, 0, 5, tzinfo=CHICAGO))
        self.assertIsNone(self.ent._record())

    async def test_the_restore_guards_compare_on_the_minute_grid(self):
        # every edge we write is a whole minute; a seconds-bearing edge must still match the frame's minute-precision time
        self.entry.options["sleep_now"] = {"sleeps_at": "21:00", "wakes_at": "06:00", "phase": "waking", "edge": "2026-12-24T14:32:20-06:00", "sleep_edge": "2026-12-24T14:02:20-06:00"}
        self.coord.apply({"sleeps_at": "14:02", "wakes_at": "14:32"})
        self.scope["_now"] = datetime(2026, 12, 24, 14, 40, tzinfo=CHICAGO)
        await self.ent.async_added_to_hass()
        self.assertEqual(self.api.patches, [{"sleeps_at": "21:00", "wakes_at": "06:00"}])

    # ── errors ───────────────────────────────────────────────────────────────
    async def test_a_rejected_patch_is_translated_without_leaking_the_response(self):
        self.api.error = SkylightAuthError("expired")
        with self.assertRaises(HomeAssistantError) as ctx:
            await self.ent.async_turn_on()
        self.assertIn("Skylight", str(ctx.exception))
        self.assertNotIn("expired", str(ctx.exception))

    # ── the frame ignores a brightness of 0 ───────────────────────────────────
    def test_brightness_starts_at_one(self):
        tree = ast.parse((PKG / "number.py").read_text(encoding="utf-8"))
        assign = next(n for n in tree.body if isinstance(n, (ast.Assign, ast.AnnAssign)) and any(isinstance(t_, ast.Name) and t_.id == "NUMBERS" for t_ in (n.targets if isinstance(n, ast.Assign) else [n.target])))
        future = ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0)
        scope = {"NumberEntityDescription": lambda **kw: NS(**kw), "EntityCategory": NS(CONFIG="config")}
        exec(compile(ast.fix_missing_locations(ast.Module(body=[future, assign], type_ignores=[])), "number.py", "exec"), scope)  # noqa: S102
        brightness = next(d for d in scope["NUMBERS"] if d.key == "brightness")
        self.assertEqual((brightness.native_min_value, brightness.native_max_value), (1, 255))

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
        exec(compile(ast.fix_missing_locations(ast.Module(body=[future, cls], type_ignores=[])), "binary_sensor.py", "exec"), scope)  # noqa: S102
        record = {"sleeps_at": "21:00", "phase": "sleeping", "edge": "2026-12-24T14:02:00-06:00", "sleep_edge": "2026-12-24T14:02:00-06:00"}
        flow = scope["SkylightOptionsFlow"](Entry({"calendar": 300, "sleep_now": record}))
        await flow.async_step_init({"calendar": 600})
        self.assertEqual(saved["data"], {"calendar": 600, "sleep_now": record})
        saved.clear()
        await scope["SkylightOptionsFlow"](Entry({"calendar": 300})).async_step_init({"calendar": 600})
        self.assertEqual(saved["data"], {"calendar": 600})


if __name__ == "__main__":
    unittest.main()
