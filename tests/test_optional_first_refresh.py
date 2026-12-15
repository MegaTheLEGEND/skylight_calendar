"""Optional platforms' first refresh must not swallow auth failures (S6).

Entry setup refreshes the photos and Buddy coordinators first so their
entities exist at setup. Both are optional, so a "not ready" outcome (timeout,
API error) is tolerated — but the old blanket ``except Exception`` also ate
``ConfigEntryAuthFailed``, which left the entry up with a dead token and no
re-auth prompt, and hid everything else at DEBUG.

The helper is loaded from the real source by AST with stub types.
"""

from __future__ import annotations

import ast
import unittest
from pathlib import Path

INIT = Path(__file__).resolve().parents[1] / "custom_components/skylight/__init__.py"


class ConfigEntryNotReady(Exception):
    """Stub for homeassistant.config_entries.ConfigEntryNotReady."""


class ConfigEntryAuthFailed(Exception):
    """Stub for homeassistant.config_entries.ConfigEntryAuthFailed."""


class _Logger:
    def __init__(self):
        self.records: list[tuple[str, str, tuple]] = []

    def warning(self, msg, *args):
        self.records.append(("warning", msg, args))

    def debug(self, msg, *args):
        self.records.append(("debug", msg, args))

    def error(self, msg, *args):
        self.records.append(("error", msg, args))


def load_helper() -> tuple:
    tree = ast.parse(INIT.read_text(encoding="utf-8"))
    fns = [n for n in tree.body if isinstance(n, ast.AsyncFunctionDef) and n.name == "_optional_first_refresh"]
    assert len(fns) == 1, "helper missing from __init__.py"
    logger = _Logger()
    scope = {
        "ConfigEntryNotReady": ConfigEntryNotReady,
        "ConfigEntryAuthFailed": ConfigEntryAuthFailed,
        "_LOGGER": logger,
    }
    exec(compile(ast.Module(body=fns, type_ignores=[]), str(INIT), "exec"), scope)  # noqa: S102
    return scope["_optional_first_refresh"], logger


class Coordinator:
    def __init__(self, exc=None):
        self.exc = exc
        self.refreshed = 0

    async def async_config_entry_first_refresh(self):
        self.refreshed += 1
        if self.exc is not None:
            raise self.exc


class OptionalFirstRefreshTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.refresh, self.logger = load_helper()

    async def test_not_ready_is_tolerated_and_logged_at_warning_with_the_reason(self):
        # HA's first refresh raises a MESSAGE-LESS ConfigEntryNotReady with the
        # real error chained as __cause__ (verified against HA 2026.12).
        not_ready = ConfigEntryNotReady()
        not_ready.__cause__ = RuntimeError("Error fetching Buddy data: 503")
        coord = Coordinator(not_ready)
        await self.refresh(coord, "Buddy")
        self.assertEqual(coord.refreshed, 1)
        self.assertEqual([r[0] for r in self.logger.records], ["warning"])
        level, msg, args = self.logger.records[0]
        self.assertEqual(level, "warning")
        self.assertEqual(msg, "Initial %s refresh failed — continuing without it for now: %s")
        self.assertEqual(args[0], "Buddy")
        self.assertIn("503", str(args[1]))

    async def test_a_not_ready_without_a_cause_still_logs_something(self):
        await self.refresh(Coordinator(ConfigEntryNotReady()), "photos")
        self.assertEqual(len(self.logger.records), 1)
        self.assertIsNotNone(self.logger.records[0][2][1])

    async def test_an_auth_failure_propagates_so_the_user_gets_a_reauth_prompt(self):
        coord = Coordinator(ConfigEntryAuthFailed("Auth failed: token dead"))
        with self.assertRaises(ConfigEntryAuthFailed):
            await self.refresh(coord, "photos")
        self.assertEqual(self.logger.records, [])

    async def test_an_unexpected_error_propagates_instead_of_hiding_at_debug(self):
        for exc in (ValueError("shape"), KeyError("data"), RuntimeError("bug")):
            with self.subTest(exc=exc), self.assertRaises(type(exc)):
                await self.refresh(Coordinator(exc), "Buddy")

    async def test_a_successful_refresh_logs_nothing(self):
        coord = Coordinator()
        await self.refresh(coord, "photos")
        self.assertEqual(coord.refreshed, 1)
        self.assertEqual(self.logger.records, [])


class SetupWiringTests(unittest.TestCase):
    """AST, not text: no try/except may wrap the optional refreshes again."""

    def setup_function(self) -> ast.AsyncFunctionDef:
        tree = ast.parse(INIT.read_text(encoding="utf-8"))
        return next(n for n in tree.body if isinstance(n, ast.AsyncFunctionDef) and n.name == "async_setup_entry")

    def test_both_optional_coordinators_go_through_the_helper_at_top_level(self):
        fn = self.setup_function()
        calls = [
            n for n in ast.walk(fn)
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "_optional_first_refresh"
        ]
        self.assertEqual(
            sorted(ast.get_source_segment(INIT.read_text(encoding="utf-8"), c) for c in calls),
            ['_optional_first_refresh(buddy_coord, "Buddy")', '_optional_first_refresh(photos_coord, "photos")'],
        )
        # each call is a direct `await …` statement of the setup function body — not nested in a Try
        top_level = {
            id(aw.value)
            for stmt in fn.body
            if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Await)
            for aw in [stmt.value]
        }
        self.assertEqual(len(top_level), 4 + 2)  # four required awaits + two helper awaits
        self.assertTrue(all(id(c) in top_level for c in calls))

    def test_no_try_except_remains_in_setup(self):
        fn = self.setup_function()
        handlers = [h for n in ast.walk(fn) if isinstance(n, ast.Try) for h in n.handlers]
        self.assertEqual(handlers, [])

    def test_the_four_required_coordinators_still_refresh_directly(self):
        fn = self.setup_function()
        direct = [
            n for n in ast.walk(fn)
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "async_config_entry_first_refresh"
        ]
        self.assertEqual(len(direct), 4)


if __name__ == "__main__":
    unittest.main()
