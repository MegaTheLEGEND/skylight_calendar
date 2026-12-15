"""Poll-time auth failures raise ConfigEntryAuthFailed, which starts the reauth flow.

The coordinators used to wrap SkylightAuthError in a plain UpdateFailed: HA
marked the entities unavailable but never offered the integration's (already
implemented) reauth flow, so the only recovery was a manual Reconfigure.
Raising ConfigEntryAuthFailed from the coordinator is HA's signal to start
that flow automatically.

Run from the repository root: python -m unittest discover -s tests -v
"""
from __future__ import annotations

import ast
import asyncio
import logging
import time
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace as NS

PKG = Path(__file__).resolve().parents[1] / "custom_components/skylight"


class UpdateFailed(Exception):
    pass


class ConfigEntryAuthFailed(Exception):
    pass


class SkylightAPIError(Exception):
    pass


class SkylightAuthError(Exception):
    pass


SCOPE = {
    "date": date, "datetime": datetime, "timedelta": timedelta, "time": time,
    "Any": object, "Mapping": dict, "HomeAssistant": object,
    "SkylightAPIError": SkylightAPIError, "SkylightAuthError": SkylightAuthError,
    "UpdateFailed": UpdateFailed, "ConfigEntryAuthFailed": ConfigEntryAuthFailed,
    "CALENDAR_SCAN_INTERVAL": 300, "FRAME_SCAN_INTERVAL": 600,
    "LISTS_SCAN_INTERVAL": 120, "PHOTOS_SCAN_INTERVAL": 600,
    "SENSOR_SCAN_INTERVAL": 300, "CHORE_COMPLETE_STATUSES": (),
    "_LOGGER": logging.getLogger("offline"),
    "dt_util": NS(now=lambda: datetime(2030, 10, 11, 12, 0)),
}


def _load_data_rows():
    # the lists coordinator validates its collection through api._data_rows (0a1ff71);
    # compile the real one against this file's stub error class so a success path
    # in a later test cannot die with a NameError
    tree = ast.parse((PKG / "api.py").read_text(encoding="utf-8"))
    fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_data_rows")
    scope = dict(SCOPE)
    exec(compile(ast.fix_missing_locations(ast.Module(body=[fn], type_ignores=[])), str(PKG / "api.py"), "exec"), scope)  # noqa: S102
    return scope["_data_rows"]


SCOPE["_data_rows"] = _load_data_rows()


def load_coord_update(source_name, class_name):
    tree = ast.parse((PKG / source_name).read_text(encoding="utf-8"))
    for cls in tree.body:
        if isinstance(cls, ast.ClassDef) and cls.name == class_name:
            for item in cls.body:
                if isinstance(item, ast.AsyncFunctionDef) and item.name == "_async_update_data":
                    future = ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0)
                    module = ast.fix_missing_locations(ast.Module(body=[future, item], type_ignores=[]))
                    scope = dict(SCOPE)
                    exec(compile(module, str(PKG / source_name), "exec"), scope)
                    return scope["_async_update_data"]
    raise AssertionError(f"{class_name} has no _async_update_data")


def make_rig(error):
    return NS(api=FakeAPI(error), frame_id="f1",
              hass=NS(config=NS(time_zone="America/Chicago")))


class FakeAPI:
    def __init__(self, error):
        self.error = error

    def _raise(self):
        raise self.error

    async def get_calendar_events(self, *a, **k): self._raise()
    async def get_lists(self, *a, **k): self._raise()
    async def get_devices(self, *a, **k): self._raise()
    async def get_messages(self, *a, **k): self._raise()
    async def get_buddies(self, *a, **k): self._raise()


COORDINATORS = [
    ("coordinator.py", "SkylightCalendarCoordinator"),
    ("coordinator.py", "SkylightListsCoordinator"),
    ("coordinator.py", "SkylightFrameCoordinator"),
    ("coordinator.py", "SkylightPhotosCoordinator"),
    ("buddy.py", "SkylightBuddyCoordinator"),
]


class CoordinatorAuthTests(unittest.TestCase):
    def _assert_raises(self, source, class_name, error, expected):
        update = load_coord_update(source, class_name)
        with self.assertRaises(expected) as ctx:
            asyncio.run(update(make_rig(error)))
        if expected is ConfigEntryAuthFailed:
            self.assertIn("Auth failed", str(ctx.exception))

    def test_all_coordinators(self):
        failures = []
        for source, class_name in COORDINATORS:
            expectations = [
                (SkylightAuthError("dead"), ConfigEntryAuthFailed, "auth"),
            ]
            if class_name != "SkylightPhotosCoordinator":
                # Photos soft-fail API errors on purpose: an empty feed beats
                # killing the entry over a non-critical resource.
                expectations.append((SkylightAPIError("503"), UpdateFailed, "api"))
            for error, expected, label in expectations:
                try:
                    self._assert_raises(source, class_name, error, expected)
                except AssertionError as err:
                    failures.append(f"{class_name} {label}: {err}")
        self.assertEqual(failures, [])

    def test_photos_api_error_soft_fails(self):
        update = load_coord_update("coordinator.py", "SkylightPhotosCoordinator")
        self.assertEqual(asyncio.run(update(make_rig(SkylightAPIError("503")))), [])


if __name__ == "__main__":
    unittest.main()
