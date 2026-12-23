"""Every write surface translates Skylight auth failures into re-auth guidance.

SkylightAuthError and SkylightAPIError are sibling classes, so write paths
that caught only SkylightAPIError leaked raw auth tracebacks — a generic
internal error exactly when the user needs to re-authenticate. Each surface
now catches both and routes through errors.raise_write_error: auth failures
carry the re-authenticate hint, API failures keep their established wording.

Run from the repository root: python -m unittest discover -s tests -v
"""
from __future__ import annotations

import ast
import asyncio
import unittest
from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

ROOT = Path(__file__).resolve().parents[1]
PKG = ROOT / "custom_components/skylight"

REAUTH_HINT = "re-authenticate the Skylight integration"


class HomeAssistantError(Exception):
    pass


class SkylightAPIError(Exception):
    pass


class SkylightAuthError(Exception):
    pass


def load_raise_write_error(homeassistant_error=HomeAssistantError):
    """The real errors.raise_write_error, with HomeAssistantError stubbed.

    ``homeassistant_error`` is the calling module's stub class so the raised
    type matches what the caller asserts against.
    """
    tree = ast.parse((PKG / "errors.py").read_text(encoding="utf-8"))
    nodes = [
        n for n in tree.body
        if isinstance(n, ast.FunctionDef) and n.name == "raise_write_error"
    ]
    future = ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0)
    module = ast.fix_missing_locations(ast.Module(body=[future, *nodes], type_ignores=[]))
    scope = {
        "HomeAssistantError": homeassistant_error,
        "SkylightAuthError": SkylightAuthError,
        # Mirror of api.auth_error_message; its exact wording is asserted
        # separately through the real client module.
        "auth_error_message": lambda action: (
            f"Skylight rejected the sign-in while {action}; {REAUTH_HINT}"
        ),
    }
    exec(compile(module, str(PKG / "errors.py"), "exec"), scope)
    return scope["raise_write_error"]


def _extract(source_path, class_name, names):
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    out = {}
    for cls in tree.body:
        if isinstance(cls, ast.ClassDef) and cls.name == class_name:
            for item in cls.body:
                if isinstance(item, ast.AsyncFunctionDef) and item.name in names:
                    out[item.name] = item
    return out


def _exec_functions(nodes, scope, source_name):
    future = ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0)
    module = ast.fix_missing_locations(ast.Module(body=[future, *nodes], type_ignores=[]))
    exec(compile(module, str(PKG / source_name), "exec"), scope)
    return scope


class FakeAPI:
    """Raises ``error`` on the first call, else records and succeeds."""

    def __init__(self, error=None):
        self.error = error
        self.calls = 0

    def _maybe(self):
        self.calls += 1
        if self.error is not None:
            raise self.error

    async def create_calendar_event(self, *a, **k): self._maybe()
    async def update_calendar_event(self, *a, **k): self._maybe()
    async def delete_calendar_event(self, *a, **k): self._maybe()
    async def add_list_item(self, *a, **k): self._maybe()
    async def update_list_item(self, *a, **k): self._maybe()
    async def delete_list_item(self, *a, **k): self._maybe()
    async def create_chores(self, *a, **k): self._maybe()
    async def update_chore(self, *a, **k): self._maybe()
    async def complete_chore(self, *a, **k): self._maybe()
    async def uncomplete_chore(self, *a, **k): self._maybe()
    async def delete_chore(self, *a, **k): self._maybe()
    async def patch_device(self, *a, **k): self._maybe()
    async def patch_alarm(self, *a, **k): self._maybe()


def _noop():
    return None


def _assert_error(test, coro_func, error, fragment):
    with test.assertRaises(HomeAssistantError) as ctx:
        asyncio.run(coro_func())
    test.assertIn(fragment, str(ctx.exception))
    if error is test_auth():
        test.assertIn(REAUTH_HINT, str(ctx.exception))


def test_auth():
    return SkylightAuthError("token dead")


# ── calendar entity writes ────────────────────────────────────────────────

def load_calendar_write_methods():
    nodes = _extract(PKG / "calendar.py", "_SkylightCalendarBase",
                     {"async_create_event", "async_update_event", "async_delete_event"})
    scope = {
        "date": date, "datetime": datetime, "Any": object, "Mapping": dict,
        "HomeAssistantError": HomeAssistantError,
        "SkylightAPIError": SkylightAPIError, "SkylightAuthError": SkylightAuthError,
        "raise_write_error": load_raise_write_error(),
        "_recurring_write_policy": lambda *a, **k: None,
        "_row_repeating": lambda raw, uid: None,  # the row lookup is exercised in test_calendar_write_policy
        "_to_skylight_fields": lambda data: {
            "starts_at": "2026-12-04", "ends_at": "2026-12-05", "all_day": True,
        },
    }
    return _exec_functions(list(nodes.values()), scope, "calendar.py")


class CalendarWriteErrorTests(unittest.TestCase):
    def setUp(self):
        self.scope = load_calendar_write_methods()

    def _entity(self, error):
        api = FakeAPI(error)
        return NS(coordinator=NS(api=api, async_request_refresh=_noop, data={}),
                  _row_or_shape_repeating=lambda uid: None,  # the refusal path is exercised in test_calendar_write_policy
                  _frame_id="f1", _timezone=lambda: "America/Chicago")

    def test_create_auth_error(self):
        ent = self._entity(test_auth())
        _assert_error(self,
                      lambda: self.scope["async_create_event"](
                          ent, dtstart=date(2026, 12, 4), dtend=date(2026, 12, 5), summary="x"),
                      test_auth(), "rejected")

    def test_create_api_error_keeps_wording(self):
        ent = self._entity(SkylightAPIError("boom"))
        _assert_error(self,
                      lambda: self.scope["async_create_event"](
                          ent, dtstart=date(2026, 12, 4), dtend=date(2026, 12, 5), summary="x"),
                      None, "Skylight rejected the new event:")

    def test_update_auth_error(self):
        ent = self._entity(test_auth())
        _assert_error(self,
                      lambda: self.scope["async_update_event"](ent, "u1", {"summary": "x"}),
                      test_auth(), REAUTH_HINT)

    def test_update_api_error_keeps_wording(self):
        ent = self._entity(SkylightAPIError("boom"))
        _assert_error(self,
                      lambda: self.scope["async_update_event"](ent, "u1", {"summary": "x"}),
                      None, "Skylight rejected the event update:")

    def test_delete_auth_error(self):
        ent = self._entity(test_auth())
        _assert_error(self,
                      lambda: self.scope["async_delete_event"](ent, "u1"),
                      test_auth(), REAUTH_HINT)

    def test_delete_api_error_keeps_wording(self):
        ent = self._entity(SkylightAPIError("boom"))
        _assert_error(self,
                      lambda: self.scope["async_delete_event"](ent, "u1"),
                      None, "Skylight rejected the delete:")


# ── skylight.* domain services (_make_write_handler) ─────────────────────

class _ChoreRef:
    """Satisfies both tuple-unpacking and `.series` attribute access."""

    def __init__(self, uid):
        self.series = uid
        self.instance_date = None
        self.instance_time = None

    def __iter__(self):
        return iter((self.series, self.instance_date, self.instance_time))


def load_make_write_handler():
    tree = ast.parse((PKG / "__init__.py").read_text(encoding="utf-8"))
    nodes = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_make_write_handler"]

    entry_holder = {"entry": None}

    async def _authorize(hass, call, frame_id):
        return None

    scope = {
        "DOMAIN": "skylight",
        "HomeAssistantError": HomeAssistantError,
        "SkylightAPIError": SkylightAPIError, "SkylightAuthError": SkylightAuthError,
        "raise_write_error": load_raise_write_error(),
        "_LOGGER": NS(debug=lambda *a, **k: None),
        "_resolve_entry": lambda hass, frame: entry_holder["entry"],
        "_async_authorize_frame_write": _authorize,
        "_ENTRY_HOLDER": entry_holder,
    }
    _exec_functions(nodes, scope, "__init__.py")
    return scope["_make_write_handler"], entry_holder


class DomainServiceWriteErrorTests(unittest.TestCase):
    def setUp(self):
        self.make, self.entry_holder = load_make_write_handler()

    def _handler(self, error):
        api = FakeAPI(error)
        refreshes = []

        async def refresh():
            refreshes.append(1)

        self.entry_holder["entry"] = {
            "api": api, "frame_id": "f1", "x_coordinator": NS(async_request_refresh=refresh),
        }
        call = NS(data={"frame_id": None}, service="create_event", context=None)

        async def action(api, frame_id, data):
            api._maybe()

        return self.make(None, "x_coordinator", action)(call), api, refreshes

    def test_auth_error(self):
        handler, _, _ = self._handler(test_auth())
        with self.assertRaises(HomeAssistantError) as ctx:
            asyncio.run(handler)
        self.assertIn(REAUTH_HINT, str(ctx.exception))

    def test_api_error_keeps_wording(self):
        handler, _, _ = self._handler(SkylightAPIError("boom"))
        with self.assertRaises(HomeAssistantError) as ctx:
            asyncio.run(handler)
        self.assertIn("Skylight rejected skylight.create_event:", str(ctx.exception))

    def test_success_refreshes(self):
        handler, api, refreshes = self._handler(None)
        asyncio.run(handler)
        self.assertEqual(api.calls, 1)
        self.assertEqual(len(refreshes), 1)


# ── device + buddy entity patches ─────────────────────────────────────────

def load_patch_method(path, class_name):
    return _extract(path, class_name, {"_async_patch"})["_async_patch"]


class DeviceEntityPatchErrorTests(unittest.TestCase):
    def setUp(self):
        self.patch = load_patch_method(PKG / "entity.py", "SkylightDeviceEntity")
        self.scope = {
            "Any": object,
            "HomeAssistantError": HomeAssistantError,
            "SkylightAPIError": SkylightAPIError, "SkylightAuthError": SkylightAuthError,
            "raise_write_error": load_raise_write_error(),
        }
        _exec_functions([self.patch], self.scope, "entity.py")

    def _entity(self, error):
        return NS(coordinator=NS(data={"device_id": "d1"}, device_id="d1",
                                 async_request_refresh=_noop),
                  _api=FakeAPI(error), _frame_id="f1", _key="brightness")

    def test_auth_error(self):
        ent = self._entity(test_auth())
        with self.assertRaises(HomeAssistantError) as ctx:
            asyncio.run(self.scope["_async_patch"](ent, 40))
        self.assertIn(REAUTH_HINT, str(ctx.exception))

    def test_api_error_keeps_wording(self):
        ent = self._entity(SkylightAPIError("boom"))
        with self.assertRaises(HomeAssistantError) as ctx:
            asyncio.run(self.scope["_async_patch"](ent, 40))
        self.assertIn("Skylight rejected brightness=40:", str(ctx.exception))


class BuddyEntityPatchErrorTests(unittest.TestCase):
    def setUp(self):
        self.patch = load_patch_method(PKG / "buddy.py", "SkylightBuddyEntity")
        self.scope = {
            "Any": object,
            "HomeAssistantError": HomeAssistantError,
            "SkylightAPIError": SkylightAPIError, "SkylightAuthError": SkylightAuthError,
            "raise_write_error": load_raise_write_error(),
        }
        _exec_functions([self.patch], self.scope, "buddy.py")

    def test_auth_error(self):
        ent = NS(coordinator=NS(api=FakeAPI(test_auth()), data={}, async_request_refresh=_noop),
                 _alarm_id=None, _device_id="d1", _frame_id="f1", _key="brightness")
        with self.assertRaises(HomeAssistantError) as ctx:
            asyncio.run(self.scope["_async_patch"](ent, 40))
        self.assertIn(REAUTH_HINT, str(ctx.exception))

    def test_api_error_keeps_wording(self):
        ent = NS(coordinator=NS(api=FakeAPI(SkylightAPIError("boom")), data={},
                                async_request_refresh=_noop),
                 _alarm_id=None, _device_id="d1", _frame_id="f1", _key="brightness")
        with self.assertRaises(HomeAssistantError) as ctx:
            asyncio.run(self.scope["_async_patch"](ent, 40))
        self.assertIn("Skylight rejected brightness=40:", str(ctx.exception))


# ── todo entity writes ────────────────────────────────────────────────────

def load_todo_methods(class_name, names):
    nodes = _extract(PKG / "todo.py", class_name, names)
    return list(nodes.values())


def _load_todo_helper(name):
    """A real pure helper from todo.py (the update handler compares against Skylight's current values)."""
    tree = ast.parse((PKG / "todo.py").read_text(encoding="utf-8"))
    fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == name)
    scope: dict = {"Mapping": dict, "Any": object}
    exec(compile(ast.Module(body=[fn], type_ignores=[]), str(PKG / "todo.py"), "exec"), scope)  # noqa: S102
    return scope[name]


def todo_scope():
    return {
        "SkylightAPIError": SkylightAPIError, "SkylightAuthError": SkylightAuthError,
        "raise_write_error": load_raise_write_error(),
        "_list_item_status": lambda status: "needs_action",
        "_chore_start": lambda due: due,
        "_same_day": _load_todo_helper("_same_day"),
        "_cached_start": _load_todo_helper("_cached_start"),
        "_chore_is_complete": lambda attrs: attrs.get("status") == "complete",
        "split_chore_uid": _ChoreRef,
        "TodoItemStatus": NS(COMPLETED="completed", NEEDS_ACTION="needs_action"),
        "dt_util": NS(now=lambda: datetime(2026, 12, 3)),
        "date": date, "datetime": datetime,
    }


class ListTodoWriteErrorTests(unittest.TestCase):
    def setUp(self):
        self.scope = todo_scope()
        _exec_functions(load_todo_methods(
            "SkylightTodoList",
            {"async_create_todo_item", "async_update_todo_item", "async_delete_todo_items"}),
            self.scope, "todo.py")

    def _entity(self, error):
        return NS(_api=FakeAPI(error), _frame_id="f1", list_id="l1",
                  coordinator=NS(async_request_refresh=_noop))

    def test_create_auth_error(self):
        ent = self._entity(test_auth())
        _assert_error(self,
                      lambda: self.scope["async_create_todo_item"](
                          ent, NS(summary="Buy milk")),
                      test_auth(), REAUTH_HINT)

    def test_create_api_error_keeps_wording(self):
        ent = self._entity(SkylightAPIError("boom"))
        _assert_error(self,
                      lambda: self.scope["async_create_todo_item"](
                          ent, NS(summary="Buy milk")),
                      None, "Skylight rejected the to-do item:")

    def test_grocery_rename_sends_label_without_name(self):
        ent = self._entity(None)
        ent._api.update_list_item = AsyncMock()
        ent.coordinator.async_request_refresh = AsyncMock()
        item = NS(uid="u1", summary="Oat milk", status=None)
        asyncio.run(self.scope["async_update_todo_item"](ent, item))
        ent._api.update_list_item.assert_awaited_once_with(
            "f1", "l1", "u1", {"label": "Oat milk"}
        )

    def test_update_auth_error(self):
        ent = self._entity(test_auth())
        _assert_error(self,
                      lambda: self.scope["async_update_todo_item"](
                          ent, NS(uid="u1", summary="x", status=None, description=None)),
                      test_auth(), REAUTH_HINT)

    def test_delete_auth_error(self):
        ent = self._entity(test_auth())
        _assert_error(self,
                      lambda: self.scope["async_delete_todo_items"](ent, ["u1"]),
                      test_auth(), REAUTH_HINT)


class ChoreTodoWriteErrorTests(unittest.TestCase):
    def setUp(self):
        self.scope = todo_scope()
        _exec_functions(load_todo_methods(
            "SkylightMemberChoreTodo",
            {"async_create_todo_item", "async_update_todo_item", "async_delete_todo_items"}),
            self.scope, "todo.py")

    def _entity(self, error):
        return NS(_api=FakeAPI(error), _frame_id="f1", _category_id="c1",
                  coordinator=NS(async_request_refresh=_noop),
                  _chore_attributes=lambda uid: {}, _member_chores=list)

    def test_create_auth_error(self):
        ent = self._entity(test_auth())
        _assert_error(self,
                      lambda: self.scope["async_create_todo_item"](
                          ent, NS(summary="Tidy", due=None, description=None)),
                      test_auth(), REAUTH_HINT)

    def test_update_auth_error(self):
        ent = self._entity(test_auth())
        _assert_error(self,
                      lambda: self.scope["async_update_todo_item"](
                          ent, NS(uid="ch1", summary="Tidy", status=None, due=None,
                                  description=None)),
                      test_auth(), REAUTH_HINT)

    def test_delete_auth_error(self):
        ent = self._entity(test_auth())
        _assert_error(self,
                      lambda: self.scope["async_delete_todo_items"](ent, ["ch1"]),
                      test_auth(), REAUTH_HINT)


if __name__ == "__main__":
    unittest.main()
