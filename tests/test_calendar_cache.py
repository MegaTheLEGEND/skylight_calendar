"""Live-window fetches are cached, single-flighted, and failure-capped.

The on-demand fetch used to hit the API once per caller per range: a
dashboard combining the aggregate with k per-source calendars fired k+1
identical GETs at once, an outage re-fired the whole burst on every render
(failures were never cached), and expired cache entries accumulated for
the life of the entry. Ranges now share one in-flight fetch, a range
whose fetch just failed degrades immediately for a short TTL, and both
dicts are pruned on every successful poll.

Run from the repository root: python -m unittest discover -s tests -v
"""
from __future__ import annotations

import ast
import asyncio
import unittest
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace as NS

PKG = Path(__file__).resolve().parents[1] / "custom_components/skylight"


class SkylightAPIError(Exception):
    pass


class SkylightAuthError(Exception):
    pass


def load_coord():
    tree = ast.parse((PKG / "coordinator.py").read_text(encoding="utf-8"))
    wanted = {"async_fetch_events", "_async_fetch_events_uncached", "_prune_extra_windows"}
    nodes = []
    for cls in tree.body:
        if isinstance(cls, ast.ClassDef) and cls.name == "SkylightCalendarCoordinator":
            nodes += [
                item for item in cls.body
                if isinstance(item, (ast.AsyncFunctionDef, ast.FunctionDef)) and item.name in wanted
            ]
    future = ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0)
    const = ast.Assign(
        targets=[ast.Name(id="_FETCH_FAILURE_TTL", ctx=ast.Store())],
        value=ast.Constant(value=60.0),
    )
    module = ast.fix_missing_locations(ast.Module(body=[future, const, *nodes], type_ignores=[]))
    scope = {
        "date": date, "timedelta": timedelta, "time": __import__("time"),
        "asyncio": asyncio, "CALENDAR_SCAN_INTERVAL": 300,
        "SkylightAPIError": SkylightAPIError, "SkylightAuthError": SkylightAuthError,
        "Any": object,
    }
    exec(compile(module, str(PKG / "coordinator.py"), "exec"), scope)
    return scope


class SlowCountingAPI:
    """Counts wire calls; optionally slow, failing, or scripted per call."""

    def __init__(self, error=None, delay=0.0, fail_once=False):
        self.calls = 0
        self.error = error
        self.delay = delay
        self.fail_once = fail_once
        self._failed_already = False

    async def get_calendar_events(self, *a, **k):
        self.calls += 1
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.error is not None:
            raise self.error
        if self.fail_once and not self._failed_already:
            self._failed_already = True
            raise SkylightAPIError("transient")
        return {"data": [{"id": self.calls}]}


def make_coord(api, ttl=300.0, fail_ttl=60.0):
    scope = load_coord()
    scope["_FETCH_FAILURE_TTL"] = fail_ttl
    coord = NS(
        api=api,
        frame_id="f1",
        hass=NS(config=NS(time_zone="America/Chicago")),
        update_interval=timedelta(seconds=ttl),
        _window=(date(2026, 11, 19), date(2027, 2, 1)),
        _extra_windows={},
        _extra_window_failures={},
        _inflight={},
    )
    for name in ("async_fetch_events", "_async_fetch_events_uncached", "_prune_extra_windows"):
        setattr(coord, name, scope[name].__get__(coord))

    def fetch(start, end):
        return coord.async_fetch_events(start, end)

    return coord, fetch, scope


class SingleFlightTests(unittest.TestCase):
    def test_concurrent_same_range_share_one_fetch(self):
        coord, fetch, _ = make_coord(SlowCountingAPI(delay=0.15))
        start, end = date(2027, 3, 1), date(2027, 3, 10)

        async def run():
            return await asyncio.gather(
                fetch(start, end),
                fetch(start, end),
                fetch(start, end),
            )

        results = asyncio.run(run())
        self.assertEqual(len(results), 3)
        self.assertEqual(coord.api.calls, 1)

    def test_second_call_within_ttl_is_served_from_cache(self):
        coord, fetch, _ = make_coord(SlowCountingAPI())
        start, end = date(2027, 3, 1), date(2027, 3, 10)
        asyncio.run(fetch(start, end))
        asyncio.run(fetch(start, end))
        self.assertEqual(coord.api.calls, 1)
        self.assertEqual(len(coord._extra_windows), 1)


class NegativeCacheTests(unittest.TestCase):
    def test_failure_caps_retries_within_ttl(self):
        coord, fetch, _ = make_coord(SlowCountingAPI(error=SkylightAPIError("down")))

        async def run():
            outcomes = []
            for _ in range(3):
                try:
                    await fetch(date(2027, 3, 1), date(2027, 3, 10))
                    outcomes.append("ok")
                except SkylightAPIError:
                    outcomes.append("raised")
                await asyncio.sleep(0.01)
            return outcomes

        outcomes = asyncio.run(run())
        self.assertEqual(outcomes, ["raised", "raised", "raised"])
        # One wire attempt total: the negative cache absorbed the retries.
        self.assertEqual(coord.api.calls, 1)

    def test_failure_cache_expires_after_ttl(self):
        coord, fetch, _ = make_coord(SlowCountingAPI(fail_once=True), fail_ttl=0.05)
        start, end = date(2027, 3, 1), date(2027, 3, 10)

        async def run():
            try:
                await fetch(start, end)
            except SkylightAPIError:
                pass
            await asyncio.sleep(0.08)
            return await fetch(start, end)

        self.assertIsNotNone(asyncio.run(run()))
        self.assertEqual(coord.api.calls, 2)

    def test_auth_failures_are_not_negative_cached(self):
        coord, fetch, _ = make_coord(SlowCountingAPI(error=SkylightAuthError("dead")))
        start, end = date(2027, 3, 1), date(2027, 3, 10)

        async def run():
            attempts = 0
            for _ in range(2):
                try:
                    await fetch(start, end)
                except SkylightAuthError:
                    attempts += 1
            return attempts, coord.api.calls

        attempts, calls = asyncio.run(run())
        self.assertEqual(attempts, 2)
        self.assertEqual(calls, 2)


class PruneTests(unittest.TestCase):
    def test_expired_entries_are_pruned_on_poll(self):
        coord, _fetch, _scope = make_coord(SlowCountingAPI())
        old_key = ("2026-01-01", "2026-01-05")
        fresh_key = ("2027-03-01", "2027-03-10")
        now = __import__("time").monotonic()
        coord._extra_windows[old_key] = (now - 9999.0, {"data": []})
        coord._extra_windows[fresh_key] = (now, {"data": []})
        coord._extra_window_failures[("2026-02-01", "2026-02-05")] = now - 9999.0

        coord._prune_extra_windows()

        self.assertNotIn(old_key, coord._extra_windows)
        self.assertIn(fresh_key, coord._extra_windows)
        self.assertNotIn(("2026-02-01", "2026-02-05"), coord._extra_window_failures)


if __name__ == "__main__":
    unittest.main()
