"""Undated chores: create without a date, clear a date on update (#79).

Wire-proven 2026-12-22 (REPRO create → read → update → delete on a production frame):
``POST …/chores/create_multiple`` with ``start: null`` creates an undated chore that
the dated chores feed returns with ``start: null``; ``PUT …/chores/<id>`` with
``start: null`` clears a date and with a date sets it.

Home Assistant (2026.12) merges a ``todo.update_item`` call onto the existing item
(``services.py`` ``_async_update_todo_item``), and its schema accepts ``due_date: null``
/ ``description: null`` as an explicit clear — so inside the entity, ``item.due is None``
means "no due date after this update", never "left untouched".
"""
from __future__ import annotations

import ast
import unittest
from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace as NS

ROOT = Path(__file__).resolve().parents[1]
PKG = ROOT / "custom_components" / "skylight"


class _Subscriptable:
    def __class_getitem__(cls, item):
        return cls


class _CoordEntity(_Subscriptable):
    def __init__(self, coordinator, *args, **kwargs):
        self.coordinator = coordinator


class _TodoItem(NS):
    def __init__(self, summary=None, uid=None, status=None, due=None, description=None):
        super().__init__(summary=summary, uid=uid, status=status, due=due, description=description)


class _Feature(int):
    CREATE_TODO_ITEM = 1
    UPDATE_TODO_ITEM = 4
    DELETE_TODO_ITEM = 2
    SET_DUE_DATE_ON_ITEM = 32
    SET_DESCRIPTION_ON_ITEM = 16
    SET_COMPLETED_ON_ITEM = 128
    MOVE_TODO_ITEM = 8
    REMOVE_DUE_DATE_ON_ITEM = 64


class _WriteError(Exception):
    pass


def load():
    ids_scope: dict = {}
    exec(compile((PKG / "chore_ids.py").read_text(encoding="utf-8"), str(PKG / "chore_ids.py"), "exec"), ids_scope)  # noqa: S102
    src = (PKG / "todo.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    wanted = {"_chore_start", "_same_day", "_cached_start", "_chore_is_complete"}
    nodes = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in wanted]
    nodes.append(next(c for c in tree.body if isinstance(c, ast.ClassDef) and n_name(c) == "SkylightMemberChoreTodo"))
    future = ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0)
    scope = {
        "date": date, "datetime": datetime, "Any": object, "Mapping": dict, "logging": __import__("logging"),
        "CoordinatorEntity": _CoordEntity, "TodoListEntity": _Subscriptable, "TodoListEntityFeature": _Feature,
        "TodoItem": _TodoItem, "TodoItemStatus": NS(NEEDS_ACTION="needs_action", COMPLETED="completed"),
        "DeviceInfo": lambda **kw: NS(**kw), "DOMAIN": "skylight", "dt_util": NS(now=lambda: datetime(2026, 12, 22, 12, 0)),
        "split_chore_uid": ids_scope["split_chore_uid"], "CHORE_COMPLETE_STATUSES": {"complete"},
        "raise_write_error": lambda *a, **k: (_ for _ in ()).throw(_WriteError()),
        "SkylightAPIError": type("SkylightAPIError", (Exception,), {}), "SkylightAuthError": type("SkylightAuthError", (Exception,), {}),
        "SkylightAPI": object, "SkylightSensorCoordinator": object, "HomeAssistant": object, "ConfigEntry": object, "callback": lambda fn: fn,
        "er": NS(), "AddEntitiesCallback": object,
    }
    exec(compile(ast.fix_missing_locations(ast.Module(body=[future, *nodes], type_ignores=[])), str(PKG / "todo.py"), "exec"), scope)  # noqa: S102
    return scope


def n_name(node):
    return getattr(node, "name", "")


class FakeApi:
    def __init__(self):
        self.created, self.updated, self.completed, self.deleted = [], [], [], []

    async def create_chores(self, frame_id, summary, start, category_ids, **kw):
        self.created.append(NS(frame_id=frame_id, summary=summary, start=start, category_ids=category_ids, **kw))

    async def update_chore(self, frame_id, chore_id, attributes):
        self.updated.append(NS(frame_id=frame_id, chore_id=chore_id, attributes=dict(attributes)))

    async def complete_chore(self, *a, **kw):
        self.completed.append((a, kw))

    async def delete_chore(self, frame_id, chore_id):
        self.deleted.append((frame_id, chore_id))


def chore_row(cid="12345", start="2026-12-25", summary="Trash", description="old", category="777", status="pending"):
    return {"id": cid, "attributes": {"summary": summary, "start": start, "description": description, "status": status},
            "relationships": {"category": {"data": {"id": category}}}}


class _Coordinator(NS):
    def __init__(self, rows):
        super().__init__(data={"chores": {"data": rows}}, refreshed=0, requested=0)


def entity(scope, rows):
    api = FakeApi()
    coord = _Coordinator(rows)

    async def counting_refresh():
        coord.requested += 1

    coord.async_request_refresh = counting_refresh
    ent = scope["SkylightMemberChoreTodo"](coord, api, "111", "Kitchen", "777", "Devin")
    ent.async_write_ha_state = lambda: setattr(ent, "state_writes", getattr(ent, "state_writes", 0) + 1)
    return ent, api


def cached(ent):
    return (ent.coordinator.data["chores"]["data"] or [{}])[0].get("attributes", {})


class UndatedChoreTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.scope = load()

    def test_no_due_date_maps_to_an_undated_chore_not_today(self):
        self.assertIsNone(self.scope["_chore_start"](None))

    def test_a_due_date_still_maps_to_its_day(self):
        self.assertEqual(self.scope["_chore_start"](date(2026, 12, 30)), "2026-12-30")
        self.assertEqual(self.scope["_chore_start"](datetime(2026, 12, 30, 18, 45)), "2026-12-30")

    async def test_add_item_without_a_due_date_creates_an_undated_chore(self):
        ent, api = entity(self.scope, [])
        await ent.async_create_todo_item(_TodoItem(summary="Tidy", status="needs_action"))
        self.assertEqual(len(api.created), 1)
        self.assertIsNone(api.created[0].start)

    async def test_add_item_with_a_due_date_keeps_it(self):
        ent, api = entity(self.scope, [])
        await ent.async_create_todo_item(_TodoItem(summary="Tidy", status="needs_action", due=date(2026, 12, 30)))
        self.assertEqual(api.created[0].start, "2026-12-30")

    async def test_clearing_the_due_date_clears_it_on_skylight(self):
        ent, api = entity(self.scope, [chore_row()])
        await ent.async_update_todo_item(_TodoItem(uid="12345", summary="Trash", status="needs_action", due=None, description="old"))
        self.assertEqual(api.updated[0].attributes, {"start": None})

    async def test_moving_the_due_date_sends_the_new_day(self):
        ent, api = entity(self.scope, [chore_row()])
        await ent.async_update_todo_item(_TodoItem(uid="12345", summary="Trash", status="needs_action", due=date(2026, 12, 30), description="old"))
        self.assertEqual(api.updated[0].attributes, {"start": "2026-12-30"})

    async def test_an_unchanged_due_date_is_not_sent(self):
        ent, api = entity(self.scope, [chore_row(summary="Trash")])
        await ent.async_update_todo_item(_TodoItem(uid="12345", summary="Bins", status="needs_action", due=date(2026, 12, 25), description="old"))
        self.assertEqual(api.updated[0].attributes, {"summary": "Bins"})

    async def test_a_datetime_shaped_start_on_the_wire_is_the_same_day(self):
        ent, api = entity(self.scope, [chore_row(start="2026-12-25T00:00:00")])
        await ent.async_update_todo_item(_TodoItem(uid="12345", summary="Bins", status="needs_action", due=date(2026, 12, 25), description="old"))
        self.assertEqual(api.updated[0].attributes, {"summary": "Bins"})

    async def test_an_undated_chore_stays_undated_on_a_rename(self):
        ent, api = entity(self.scope, [chore_row(start=None, description=None)])
        await ent.async_update_todo_item(_TodoItem(uid="12345", summary="Bins", status="needs_action", due=None, description=None))
        self.assertEqual(api.updated[0].attributes, {"summary": "Bins"})

    async def test_an_undated_chore_can_be_given_a_date(self):
        ent, api = entity(self.scope, [chore_row(start=None, description=None)])
        await ent.async_update_todo_item(_TodoItem(uid="12345", summary="Trash", status="needs_action", due=date(2026, 12, 30), description=None))
        self.assertEqual(api.updated[0].attributes, {"start": "2026-12-30"})

    async def test_a_write_is_folded_into_the_cached_view_before_the_poll(self):
        # HA debounces the poll (10 s) and Skylight's feed can omit a just-written row
        # for seconds, so the cached view — HA's own view of the list — must show the
        # write at once, or the next update is merged onto and compared with the old row.
        ent, api = entity(self.scope, [chore_row()])
        await ent.async_update_todo_item(_TodoItem(uid="12345", summary="Trash", status="needs_action", due=None, description="old"))
        self.assertIsNone(cached(ent)["start"])
        self.assertEqual(ent.state_writes, 1)
        self.assertEqual(ent.coordinator.requested, 1)  # folded first, then exactly one debounced poll
        await ent.async_update_todo_item(_TodoItem(uid="12345", summary="Bins", status="needs_action", due=None, description=None))
        self.assertEqual(api.updated[-1].attributes, {"summary": "Bins", "description": None})
        self.assertEqual((cached(ent)["summary"], cached(ent)["description"]), ("Bins", None))

    async def test_a_delete_leaves_the_cached_view_at_once(self):
        ent, _api = entity(self.scope, [chore_row()])
        await ent.async_delete_todo_items(["12345"])
        self.assertEqual(ent.coordinator.data["chores"]["data"], [])
        self.assertEqual(ent.state_writes, 1)

    async def test_deleting_an_occurrence_of_a_series_clears_every_sibling_from_the_cached_view(self):
        rows = [chore_row(cid="12345-2026-12-26"), chore_row(cid="12345-2026-12-27"), chore_row(cid="67890")]
        ent, _api = entity(self.scope, rows)
        await ent.async_delete_todo_items(["12345-2026-12-26"])
        self.assertEqual([r["id"] for r in ent.coordinator.data["chores"]["data"]], ["67890"])

    async def test_a_row_with_null_attributes_takes_the_write(self):
        ent, _api = entity(self.scope, [{"id": "12345", "attributes": None, "relationships": {"category": {"data": {"id": "777"}}}}])
        ent._chore_attributes = lambda uid: {"summary": "Trash"}
        await ent.async_update_todo_item(_TodoItem(uid="12345", summary="Bins", status="needs_action", due=None, description=None))
        self.assertEqual(cached(ent)["summary"], "Bins")

    async def test_the_compare_uses_the_same_date_chain_the_item_renders_from(self):
        row = chore_row(start=None)
        row["attributes"]["due_date"] = "2026-12-25"
        ent, api = entity(self.scope, [row])
        await ent.async_update_todo_item(_TodoItem(uid="12345", summary="Trash", status="needs_action", due=None, description="old"))
        self.assertEqual(api.updated[0].attributes, {"start": None})

    async def test_an_update_without_a_status_still_folds_into_the_cached_view(self):
        # unreachable through HA today (it always passes the merged status); the fold must not depend on it
        ent, _api = entity(self.scope, [chore_row()])
        await ent.async_update_todo_item(_TodoItem(uid="12345", summary="Bins", status=None, due=None, description="old"))
        self.assertEqual(cached(ent)["summary"], "Bins")
        self.assertEqual((ent.state_writes, ent.coordinator.requested), (1, 1))

    async def test_a_cached_row_with_no_attributes_table_still_takes_the_write(self):
        ent, _api = entity(self.scope, [{"id": "12345", "relationships": {"category": {"data": {"id": "777"}}}}])
        await ent.async_update_todo_item(_TodoItem(uid="12345", summary="Bins", status="needs_action", due=None, description=None))
        self.assertEqual(cached(ent)["summary"], "Bins")

    async def test_clearing_the_description_clears_it_on_skylight(self):
        ent, api = entity(self.scope, [chore_row()])
        await ent.async_update_todo_item(_TodoItem(uid="12345", summary="Trash", status="needs_action", due=date(2026, 12, 25), description=None))
        self.assertEqual(api.updated[0].attributes, {"description": None})

    async def test_an_unchanged_description_is_not_sent(self):
        ent, api = entity(self.scope, [chore_row()])
        await ent.async_update_todo_item(_TodoItem(uid="12345", summary="Bins", status="needs_action", due=date(2026, 12, 25), description="old"))
        self.assertEqual(api.updated[0].attributes, {"summary": "Bins"})


class WireBodyTests(unittest.IsolatedAsyncioTestCase):
    """The API client sends ``start: null`` (not today, not an omitted key) for an undated chore."""

    async def test_create_body_carries_a_null_start(self):
        import sys

        sys.path.insert(0, str(ROOT / "tests"))
        from test_chore_completion import api_client  # noqa: PLC0415  (the shared real-client rig)

        api = api_client()
        await api.create_chores("111", summary="Tidy", start=None, category_ids=["777"])
        body = api._request.call_args.kwargs["json_body"]
        self.assertIn("start", body)
        self.assertIsNone(body["start"])


class CreateChoreActionTests(unittest.IsolatedAsyncioTestCase):
    """``skylight.create_chore`` without ``start`` creates an undated chore."""

    @classmethod
    def setUpClass(cls):
        tree = ast.parse((ROOT / "custom_components" / "skylight" / "__init__.py").read_text(encoding="utf-8"))
        fn = next(n for n in tree.body if isinstance(n, ast.AsyncFunctionDef) and n.name == "_create_chore")
        future = ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0)
        cls.scope = {"date": date, "Mapping": dict, "Any": object, "dt_util": NS(now=lambda: datetime(2026, 12, 22, 12, 0)),
                     "_resolve_assignees": None}
        exec(compile(ast.fix_missing_locations(ast.Module(body=[future, fn], type_ignores=[])), "<_create_chore>", "exec"), cls.scope)  # noqa: S102

    async def _run(self, data):
        api = FakeApi()

        async def none(api_, frame_id, names):
            return []

        self.scope["_resolve_assignees"] = none
        await self.scope["_create_chore"](api, "111", {"summary": "Tidy", "routine": False, "up_for_grabs": False, **data})
        return api.created[0]

    async def test_no_start_means_undated(self):
        self.assertIsNone((await self._run({"category_ids": ["777"]})).start)

    async def test_a_start_date_is_sent_as_iso(self):
        self.assertEqual((await self._run({"category_ids": ["777"], "start": date(2026, 12, 30)})).start, "2026-12-30")


if __name__ == "__main__":
    unittest.main()
