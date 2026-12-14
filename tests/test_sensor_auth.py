"""The sensor coordinator surfaces auth failures instead of hiding them.

Its sub-fetches used to swallow SkylightAuthError at DEBUG alongside API
errors, so when auth died the chore/meal/star sensors kept showing stale
(or empty) data with no signal anywhere. Auth failures now raise
ConfigEntryAuthFailed — which auto-starts the reauth flow like every other
coordinator — while genuine API errors keep the established degrade
behavior (sub-fetch data absent, no raise).

Run from the repository root: python -m unittest discover -s tests -v
"""
from __future__ import annotations

import asyncio
import unittest
from types import SimpleNamespace as NS

from test_coordinator_auth import (
    ConfigEntryAuthFailed,
    SkylightAPIError,
    SkylightAuthError,
    load_coord_update,
)


class _SensorFakeAPI:
    def __init__(self, error):
        self.error = error
        self.calls = 0

    def _maybe(self):
        self.calls += 1
        if self.error is not None:
            raise self.error

    async def get_chores(self, *a, **k): self._maybe()
    async def get_task_box(self, *a, **k): self._maybe()
    async def get_meals(self, *a, **k): self._maybe()
    async def get_meal_categories(self, *a, **k): self._maybe()
    async def get_reward_points(self, *a, **k): self._maybe()
    async def get_categories(self, *a, **k): self._maybe()


def _rig(error):
    api = _SensorFakeAPI(error)
    rig = NS(api=api, frame_id="f1", _enabled=lambda feature: True)
    return rig, api


async def _noop_coro():
    return None


class SensorCoordinatorAuthTests(unittest.TestCase):
    def test_auth_failure_raises_config_entry_auth_failed(self):
        update = load_coord_update("coordinator.py", "SkylightSensorCoordinator")
        rig, _ = _rig(SkylightAuthError("dead"))
        rig._async_load_features = lambda: _noop_coro()
        with self.assertRaises(ConfigEntryAuthFailed):
            asyncio.run(update(rig))

    def test_api_error_keeps_degraded_result(self):
        update = load_coord_update("coordinator.py", "SkylightSensorCoordinator")
        rig, _ = _rig(SkylightAPIError("503"))
        rig._async_load_features = lambda: _noop_coro()
        result = asyncio.run(update(rig))
        # Degraded: the keys exist but carry no data, and nothing raised.
        self.assertIn("categories", result)
        self.assertIsNone(result["categories"])


if __name__ == "__main__":
    unittest.main()
