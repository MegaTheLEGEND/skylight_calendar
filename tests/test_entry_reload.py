"""Token-only config-entry updates must not reload the integration.

_persist_tokens stores refreshed tokens through async_update_entry, which
fires the update listener — and the listener used to reload unconditionally,
tearing down all platforms on every routine refresh (~hourly). The listener
now skips the reload when only token keys moved; these tests pin the decision
logic and the listener's both paths.

Run from the repository root: python -m unittest discover -s tests -v
"""
from __future__ import annotations

import ast
import asyncio
import unittest
from pathlib import Path
from types import SimpleNamespace as NS

PKG = Path(__file__).resolve().parents[1] / "custom_components/skylight"

DOMAIN = "skylight"


class HomeAssistantError(Exception):
    pass


def load_init_functions(names, assigns=()):
    tree = ast.parse((PKG / "__init__.py").read_text(encoding="utf-8"))
    nodes = [
        n for n in tree.body
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name in names
    ]
    for n in tree.body:
        if isinstance(n, (ast.Assign, ast.AnnAssign)):
            targets = n.targets if isinstance(n, ast.Assign) else [n.target]
            if any(isinstance(t, ast.Name) and t.id in assigns for t in targets):
                nodes.append(n)
    future = ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0)
    module = ast.fix_missing_locations(ast.Module(body=[future, *nodes], type_ignores=[]))
    scope = {
        "DOMAIN": DOMAIN,
        "SLEEP_NOW_RECORD": "sleep_now",
        "HomeAssistantError": HomeAssistantError,
        "HomeAssistant": object, "ConfigEntry": object,
        "Mapping": dict, "Any": object,
        "CONF_ACCESS_TOKEN": "access_token",
        "CONF_REFRESH_TOKEN": "refresh_token",
        "CONF_DEVICE_FINGERPRINT": "device_fingerprint",
    }
    exec(compile(module, str(PKG / "__init__.py"), "exec"), scope)
    return scope


class TokensOnlyChangedTests(unittest.TestCase):
    def setUp(self):
        self.scope = load_init_functions(
            {"_tokens_only_changed"}, assigns={"_TOKEN_KEYS"}
        )
        self.check = self.scope["_tokens_only_changed"]

    def test_token_rotation_only(self):
        old = {"frame_id": "f1", "access_token": "a1", "refresh_token": "r1"}
        new = {"frame_id": "f1", "access_token": "a2", "refresh_token": "r2"}
        self.assertTrue(self.check(old, new, {}, {}))

    def test_a_sleep_now_record_in_the_options_does_not_reload(self):
        # The Sleeping switch stores the schedule it moved aside in the entry options
        old = {"scan_interval": 300}
        new = {"scan_interval": 300, "sleep_now": {"sleeps_at": "21:00", "wakes_at": "06:00", "phase": "sleeping"}}
        self.assertTrue(self.check({"a": 1}, {"a": 1}, old, new))
        self.assertTrue(self.check({"a": 1}, {"a": 1}, new, old))
        self.assertFalse(self.check({"a": 1}, {"a": 1}, old, {"scan_interval": 600, "sleep_now": {}}))

    def test_fingerprint_rotation_only(self):
        old = {"frame_id": "f1", "device_fingerprint": "fp1"}
        new = {"frame_id": "f1", "device_fingerprint": "fp2"}
        self.assertTrue(self.check(old, new, {}, {}))

    def test_real_field_change_is_not_token_only(self):
        old = {"frame_id": "f1", "frame_name": "Kitchen", "access_token": "a1"}
        new = {"frame_id": "f1", "frame_name": "Den", "access_token": "a2"}
        self.assertFalse(self.check(old, new, {}, {}))

    def test_options_change_is_not_token_only(self):
        data = {"frame_id": "f1", "access_token": "a"}
        self.assertFalse(self.check(data, data, {"calendar_interval": 300}, {"calendar_interval": 60}))

    def test_added_field_is_not_token_only(self):
        old = {"frame_id": "f1", "access_token": "a1"}
        new = {"frame_id": "f1", "email": "x@y.z", "access_token": "a2"}
        self.assertFalse(self.check(old, new, {}, {}))


class ReloadListenerTests(unittest.TestCase):
    def setUp(self):
        self.scope = load_init_functions(
            {"_async_reload_entry", "_tokens_only_changed"}, assigns={"_TOKEN_KEYS"}
        )
        self.listener = self.scope["_async_reload_entry"]
        self.reloads = []
        self.hass = NS(
            config_entries=NS(
                async_reload=lambda entry_id: self.reloads.append(entry_id) or _noop_coro()
            ),
            data={DOMAIN: {}},
        )

    def _entry(self, data, options):
        return NS(entry_id="e1", data=data, options=options)

    def _setup_runtime(self, data, options):
        self.hass.data[DOMAIN]["e1"] = {"_setup_snapshot": (dict(data), dict(options))}

    def test_token_only_update_skips_reload(self):
        old = {"frame_id": "f1", "access_token": "a1", "refresh_token": "r1"}
        self._setup_runtime(old, {"calendar_interval": 300})
        entry = self._entry(
            {"frame_id": "f1", "access_token": "a2", "refresh_token": "r2"},
            {"calendar_interval": 300},
        )
        asyncio.run(self.listener(self.hass, entry))
        self.assertEqual(self.reloads, [])
        # The snapshot advanced, so the *next* token rotation is also skipped.
        snap = self.hass.data[DOMAIN]["e1"]["_setup_snapshot"]
        self.assertEqual(snap[0]["access_token"], "a2")

    def test_options_update_reloads(self):
        old = {"frame_id": "f1", "access_token": "a1"}
        self._setup_runtime(old, {"calendar_interval": 300})
        entry = self._entry(old, {"calendar_interval": 60})
        asyncio.run(self.listener(self.hass, entry))
        self.assertEqual(self.reloads, ["e1"])

    def test_data_update_reloads(self):
        old = {"frame_id": "f1", "frame_name": "Kitchen", "access_token": "a1"}
        self._setup_runtime(old, {})
        entry = self._entry({**old, "frame_name": "Den"}, {})
        asyncio.run(self.listener(self.hass, entry))
        self.assertEqual(self.reloads, ["e1"])

    def test_no_snapshot_reloads(self):
        entry = self._entry({"frame_id": "f1", "access_token": "a1"}, {})
        asyncio.run(self.listener(self.hass, entry))
        self.assertEqual(self.reloads, ["e1"])


async def _noop_coro():
    return None


if __name__ == "__main__":
    unittest.main()
