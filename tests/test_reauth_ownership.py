"""Reauth and reconfigure only accept an account that still owns the entry's frame.

A fresh OAuth code from the wrong (but valid) account would otherwise install
tokens that cannot see the frame, and the entry would fail every poll with no
hint why.

Run from the repository root: python -m unittest discover -s tests -v
"""
from __future__ import annotations

import ast
import asyncio
import logging
import unittest
from pathlib import Path
from types import SimpleNamespace as NS

SOURCE = Path(__file__).resolve().parents[1] / "custom_components/skylight/config_flow.py"


class SkylightAuthError(Exception):
    pass


class SkylightAPIError(Exception):
    pass


def load_finish_reauth(frames, error=None):
    """Compile SkylightConfigFlow._finish_reauth as a free async function."""
    tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
    node = next(
        item
        for cls in tree.body if isinstance(cls, ast.ClassDef) and cls.name == "SkylightConfigFlow"
        for item in cls.body if isinstance(item, ast.AsyncFunctionDef) and item.name == "_finish_reauth"
    )
    helper = next(
        n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_flow_error_for"
    )
    future = ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0)
    module = ast.fix_missing_locations(ast.Module(body=[future, helper, node], type_ignores=[]))

    built = []

    class FakeAPI:
        def __init__(self, **kwargs):
            built.append(kwargs)
            self.kwargs = kwargs

        async def get_frames(self):
            if error is not None:
                raise error
            return frames

    scope = {
        "CONF_FRAME_ID": "frame_id", "CONF_ACCESS_TOKEN": "***", "CONF_REFRESH_TOKEN": "***",
        "CONF_DEVICE_FINGERPRINT": "device_fingerprint", "CONF_EMAIL": "email",
        "SkylightAPI": FakeAPI, "SkylightAuthError": SkylightAuthError, "SkylightAPIError": SkylightAPIError,
        "async_get_clientsession": lambda hass: "SESSION",
        "_LOGGER": logging.getLogger("offline"),
    }
    exec(compile(module, str(SOURCE), "exec"), scope)
    return scope["_finish_reauth"], built


class ReauthOwnershipTests(unittest.TestCase):
    def setUp(self):
        self.entry = NS(entry_id="e1", data={"frame_id": "f1", "email": "old@example.com", "frame_name": "Kitchen"})
        self.log = []
        self.forms = []

        def update_entry(entry, data):
            self.log.append(("update", entry.entry_id, data))

        async def reload(entry_id):
            self.log.append(("reload", entry_id))

        async def step_user(*, errors=None):
            self.forms.append(errors)
            return "FORM"

        self.flow = NS(
            _reauth_entry=self.entry,
            _access_token="***", _refresh_token="***", _device_fingerprint="fp",
            _email="new@example.com",
            hass=NS(config_entries=NS(async_update_entry=update_entry, async_reload=reload)),
            async_step_user=step_user,
            async_abort=lambda reason: f"ABORT:{reason}",
        )

    def test_owned_frame_updates_tokens_and_reloads(self):
        finish, built = load_finish_reauth([{"id": "f2"}, {"id": "f1"}])
        result = asyncio.run(finish(self.flow))
        self.assertEqual(result, "ABORT:reauth_successful")
        self.assertEqual(self.forms, [])
        self.assertEqual(self.log, [("update", "e1", {
            "frame_id": "f1", "email": "new@example.com", "frame_name": "Kitchen",
            "***": "***", "device_fingerprint": "fp",
        }), ("reload", "e1")])
        # The ownership check runs with the *new* credentials, on HA's session.
        self.assertEqual(built[0]["access_token"], "***")
        self.assertEqual(built[0]["device_fingerprint"], "fp")
        self.assertEqual(built[0]["session"], "SESSION")

    def test_frame_ids_are_compared_as_strings(self):
        finish, _ = load_finish_reauth([{"id": 4012}])
        self.flow._reauth_entry = NS(entry_id="e2", data={"frame_id": "4012"})
        self.assertEqual(asyncio.run(finish(self.flow)), "ABORT:reauth_successful")

    def test_wrong_account_leaves_entry_untouched(self):
        finish, _ = load_finish_reauth([{"id": "f2"}])
        result = asyncio.run(finish(self.flow))
        self.assertEqual(result, "FORM")
        self.assertEqual(self.forms, [{"base": "wrong_account"}])
        self.assertEqual(self.log, [])

    def test_lookup_failure_shows_cannot_connect_and_keeps_entry(self):
        finish, _ = load_finish_reauth([], error=SkylightAPIError("503"))
        result = asyncio.run(finish(self.flow))
        self.assertEqual(result, "FORM")
        self.assertEqual(self.forms[-1], {"base": "cannot_connect"})
        self.assertEqual(self.log, [])

    def test_lookup_auth_failure_shows_invalid_auth(self):
        # An auth failure during the ownership check means the freshly
        # exchanged tokens are bad: point the user at re-entering them.
        finish, _ = load_finish_reauth([], error=SkylightAuthError("401"))
        result = asyncio.run(finish(self.flow))
        self.assertEqual(result, "FORM")
        self.assertEqual(self.forms[-1], {"base": "invalid_auth"})
        self.assertEqual(self.log, [])

    def test_unknown_email_keeps_the_old_one(self):
        finish, _ = load_finish_reauth([{"id": "f1"}])
        self.flow._email = ""
        asyncio.run(finish(self.flow))
        # entry.data is spread first, so a blank new email never wipes the stored one.
        self.assertEqual(self.log[0][2]["email"], "old@example.com")


if __name__ == "__main__":
    unittest.main()
