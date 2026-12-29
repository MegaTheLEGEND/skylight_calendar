"""H5 — five small hardening items, each pinned by a test that fails without it.

1. The calendar live-window single-flight: a cancelled caller must not cancel
   the fetch everyone else is waiting on, and the in-flight registry must be
   cleaned up by the task itself, not by the caller that happened to start it.
2. The component refreshes only through the client's single-flight
   ``_refresh_access_token``; no component module calls the library's
   standalone exchange.
3. The chore-completion handler uses the shared ``CHORE_COMPLETE_STATUSES``.
4. ``number.py`` tolerates a non-numeric value from the frame (no traceback).
5. ``config_flow`` has no ``assert`` left: an invariant becomes an explicit raise.

Methods are loaded from the real source by AST, as the other offline tests do.
"""

from __future__ import annotations

import ast
import asyncio
import logging
import unittest
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace as NS

PKG = Path(__file__).resolve().parents[1] / "custom_components/skylight"


def load_function(source: str, name: str, scope: dict, *, cls: str | None = None):
    tree = ast.parse((PKG / source).read_text(encoding="utf-8"))
    body = tree.body
    if cls:
        body = next(c for c in tree.body if isinstance(c, ast.ClassDef) and c.name == cls).body
    fn = next(n for n in body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == name)
    future = ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0)
    module = ast.fix_missing_locations(ast.Module(body=[future, fn], type_ignores=[]))
    scope = dict(scope)
    exec(compile(module, str(PKG / source), "exec"), scope)  # noqa: S102
    return scope[name]


class SingleFlightTests(unittest.IsolatedAsyncioTestCase):
    def coordinator(self, fetch):
        coord = NS(
            update_interval=None,
            _extra_windows={},
            _extra_window_failures={},
            _inflight={},
            _async_fetch_events_uncached=fetch,
        )
        coord.async_fetch_events = load_function(
            "coordinator.py", "async_fetch_events", cls="SkylightCalendarCoordinator", scope=
            {"asyncio": asyncio, "timedelta": timedelta, "CALENDAR_SCAN_INTERVAL": 300, "_FETCH_FAILURE_TTL": 30, "time": __import__("time"), "SkylightAPIError": RuntimeError},
        ).__get__(coord)
        return coord

    async def test_a_cancelled_caller_does_not_cancel_the_shared_fetch(self):
        started = asyncio.Event()
        release = asyncio.Event()

        async def slow_fetch(key, start, end):
            started.set()
            await release.wait()
            return {"data": [{"id": "1"}]}

        coord = self.coordinator(slow_fetch)
        creator = asyncio.create_task(coord.async_fetch_events(date(2030, 1, 1), date(2030, 1, 7)))
        await asyncio.wait_for(started.wait(), 5)
        follower = asyncio.create_task(coord.async_fetch_events(date(2030, 1, 1), date(2030, 1, 7)))
        await asyncio.sleep(0)
        creator.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await creator
        release.set()
        # the follower still gets the shared result — the fetch survived the cancel
        self.assertEqual(await follower, {"data": [{"id": "1"}]})

    async def test_the_inflight_registry_is_cleaned_by_the_task_not_the_caller(self):
        started = asyncio.Event()
        release = asyncio.Event()

        async def slow_fetch(key, start, end):
            started.set()
            await release.wait()
            return {"data": []}

        coord = self.coordinator(slow_fetch)
        creator = asyncio.create_task(coord.async_fetch_events(date(2030, 1, 1), date(2030, 1, 7)))
        await asyncio.wait_for(started.wait(), 5)
        creator.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await creator
        # the task is still running: the registry must still point at it
        self.assertEqual(len(coord._inflight), 1)
        release.set()
        await asyncio.sleep(0.01)
        self.assertEqual(coord._inflight, {})

    async def test_an_abandoned_failing_fetch_does_not_log_never_retrieved(self):
        """Creator cancelled, nobody else waiting, the fetch then raises.

        shield removes its own inner done-callback when the awaiting side is
        cancelled mid-flight, so the done callback's exception() call is the
        only thing retrieving the result; without it the loop logs "Task
        exception was never retrieved" when the task is collected.
        """
        started = asyncio.Event()
        release = asyncio.Event()

        async def late_failure(key, start, end):
            started.set()
            await release.wait()
            raise RuntimeError("late boom")

        coord = self.coordinator(late_failure)
        loop = asyncio.get_running_loop()
        logged = []
        loop.set_exception_handler(lambda _loop, ctx: logged.append(ctx.get("message") or ""))
        try:
            creator = asyncio.create_task(coord.async_fetch_events(date(2030, 1, 1), date(2030, 1, 7)))
            await asyncio.wait_for(started.wait(), 5)
            creator.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await creator
            del creator
            release.set()
            await asyncio.sleep(0.01)
        finally:
            loop.set_exception_handler(None)
        self.assertEqual(coord._inflight, {})
        self.assertEqual([m for m in logged if "never retrieved" in m], [])

    async def test_a_failed_shared_fetch_reaches_every_waiter(self):
        async def bad_fetch(key, start, end):
            raise RuntimeError("boom")

        coord = self.coordinator(bad_fetch)
        tasks = [asyncio.create_task(coord.async_fetch_events(date(2030, 1, 1), date(2030, 1, 7))) for _ in range(3)]
        for t in tasks:
            with self.assertRaises(RuntimeError):
                await t
        self.assertEqual(coord._inflight, {})


class RefreshOwnershipTests(unittest.TestCase):
    def test_the_component_does_not_exchange_refresh_tokens_itself(self):
        """Token refresh lives inside the vendored client's _refresh_access_token
        (single-flight, stale-token checked); no component module calls the
        library's standalone exchange."""
        from test_api_http import load_api_module

        module = load_api_module()
        self.assertTrue(hasattr(module.SkylightAPI, "_refresh_access_token"))
        for source in PKG.glob("*.py"):
            self.assertNotIn("exchange_refresh_token", source.read_text(encoding="utf-8"), source.name)


class SharedConstantTests(unittest.TestCase):
    def test_the_completion_handler_uses_the_shared_constant(self):
        src = (PKG / "__init__.py").read_text(encoding="utf-8")
        tree = ast.parse(src)
        fn = next(n for n in tree.body if isinstance(n, ast.AsyncFunctionDef) and n.name == "_complete_chore")
        text = ast.get_source_segment(src, fn)
        self.assertIn("CHORE_COMPLETE_STATUSES", text)
        self.assertNotIn('{"complete", "completed"}', text)


class NumberRobustnessTests(unittest.TestCase):
    def test_a_non_numeric_value_from_the_frame_reads_as_unknown(self):
        src = (PKG / "number.py").read_text(encoding="utf-8")
        tree = ast.parse(src)
        helpers = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_as_float"]
        self.assertEqual(len(helpers), 1, "number.py must have a single guarded _as_float helper")
        scope = {"_LOGGER": logging.getLogger("offline")}
        exec(compile(ast.Module(body=helpers, type_ignores=[]), str(PKG / "number.py"), "exec"), scope)  # noqa: S102
        as_float = scope["_as_float"]
        self.assertEqual(as_float("2.5"), 2.5)
        self.assertEqual(as_float(3), 3.0)
        self.assertIsNone(as_float("bright"))
        self.assertIsNone(as_float(None))
        self.assertIsNone(as_float([1]))
        # every native_value in the module goes through it; no bare float(raw) remains
        for cls in (n for n in tree.body if isinstance(n, ast.ClassDef)):
            for item in cls.body:
                if isinstance(item, ast.FunctionDef) and item.name == "native_value":
                    text = ast.get_source_segment(src, item)
                    self.assertNotRegex(text, r"(?<!_)\bfloat\(raw\)")
                    self.assertIn("_as_float(self._raw_value)", text)


class ConfigFlowTests(unittest.TestCase):
    def test_no_asserts_remain_and_the_reauth_invariant_is_explicit(self):
        src = (PKG / "config_flow.py").read_text(encoding="utf-8")
        self.assertNotRegex(src, r"^\s*assert ", "asserts vanish under python -O; raise explicitly")
        self.assertIn("if entry is None:", src)
        self.assertIn("raise RuntimeError(", src)


if __name__ == "__main__":
    unittest.main()
