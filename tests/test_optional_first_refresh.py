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
        coord = Coordinator(ConfigEntryNotReady("Error fetching photos data: timeout"))
        await self.refresh(coord, "photos")
        self.assertEqual(coord.refreshed, 1)
        self.assertEqual([r[0] for r in self.logger.records], ["warning"])
        level, msg, args = self.logger.records[0]
        self.assertEqual(level, "warning")
        self.assertEqual(msg, "Initial %s refresh failed — continuing without it for now: %s")
        self.assertEqual(args[0], "photos")
        self.assertIn("timeout", str(args[1]))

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
    def test_both_optional_coordinators_go_through_the_helper(self):
        src = INIT.read_text(encoding="utf-8")
        start = src.index("async def async_setup_entry")
        end = src.index("\nasync def ", start + 1)
        setup = src[start:end]
        self.assertIn('await _optional_first_refresh(photos_coord, "photos")', setup)
        self.assertIn('await _optional_first_refresh(buddy_coord, "Buddy")', setup)
        # the blanket catch and its DEBUG-only messages are gone
        self.assertNotIn("except Exception", setup)
        self.assertNotIn("Initial photos refresh failed — continuing without photos", setup)
        self.assertNotIn("Initial Buddy refresh failed — continuing without Buddies", setup)


if __name__ == "__main__":
    unittest.main()
