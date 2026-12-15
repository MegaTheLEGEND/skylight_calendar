"""Todo-list entity lifecycle (the F7 pattern for lists): a deleted list's entity goes unavailable, a rename refreshes
its name, and stale registry entries of lists that no longer exist are dropped at setup — found live 2026-12-15
(`todo.slickfam_repro_s1_list` was a restored ghost after the S1 probe deleted its list)."""
from __future__ import annotations

import ast
import asyncio
import unittest
from pathlib import Path
from types import SimpleNamespace as NS

PKG = Path(__file__).resolve().parents[1] / "custom_components/skylight"


class _Feature(int):
    CREATE_TODO_ITEM = 1
    DELETE_TODO_ITEM = 2
    UPDATE_TODO_ITEM = 4
    MOVE_TODO_ITEM = 8
    SET_DESCRIPTION_ON_ITEM = 16
    SET_DUE_DATE_ON_ITEM = 32
    REMOVE_DUE_DATE_ON_ITEM = 64
    SET_COMPLETED_ON_ITEM = 128


class _Subscriptable:
    def __class_getitem__(cls, item):
        return cls


class _CoordEntity(_Subscriptable):
    def __init__(self, coordinator, *args, **kwargs):
        self.coordinator = coordinator
        self.hass = None
        self.writes = 0

    @property
    def available(self) -> bool:
        return True

    @property
    def name(self):
        return getattr(self, "_attr_name", None)

    def async_write_ha_state(self) -> None:
        self.writes += 1


class _TodoListEntity(_Subscriptable):
    pass


class _Registry:
    def __init__(self, entries):
        self.entries, self.removed = list(entries), []

    def async_entries_for_config_entry(self, registry, entry_id):
        return [e for e in self.entries if e.config_entry_id == entry_id]

    def async_remove(self, entity_id):
        self.removed.append(entity_id)


def load(lists, registry_entries=(), lists_ok=True, frame_id="111"):
    src = (PKG / "todo.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    nodes = [n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name in {"async_setup_entry", "_remove_stale_list_entries"}]
    nodes.append(next(c for c in tree.body if isinstance(c, ast.ClassDef) and c.name == "SkylightTodoList"))
    future = ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0)
    registry = _Registry(registry_entries)
    er = NS(async_get=lambda hass: registry, async_entries_for_config_entry=lambda reg, eid: reg.async_entries_for_config_entry(reg, eid))
    coord = NS(data={lid: {"name": n} for lid, n in lists}, listeners=[], lists_ok=lists_ok)
    coord.async_add_listener = lambda cb: coord.listeners.append(cb) or (lambda: None)
    added = []
    hass = NS(data={"skylight": {"e1": {"lists_coordinator": coord, "sensor_coordinator": NS(data={}), "api": None, "frame_id": frame_id, "frame_name": "Kitchen"}}})
    entry = NS(entry_id="e1", async_on_unload=lambda u: None)
    scope = {
        "DOMAIN": "skylight", "er": er, "callback": lambda fn: fn, "DeviceInfo": lambda **kw: NS(**kw),
        "CoordinatorEntity": _CoordEntity, "TodoListEntity": _TodoListEntity,
        # the per-member chore list entity is not under test here
        "SkylightMemberChoreTodo": type("SkylightMemberChoreTodo", (), {"__init__": lambda self, *a, **k: setattr(self, "kind", "member")}),
        "_profile_categories": lambda data: [], "SkylightListsCoordinator": object, "SkylightSensorCoordinator": object, "TodoListEntityFeature": _Feature,
    }
    exec(compile(ast.fix_missing_locations(ast.Module(body=[future, *nodes], type_ignores=[])), str(PKG / "todo.py"), "exec"), scope)  # noqa: S102

    def _add(ents):
        for e in ents:
            e.hass = hass
        added.extend(ents)

    asyncio.run(scope["async_setup_entry"](hass, entry, _add))
    return NS(coord=coord, added=added, registry=registry, scope=scope)


def lists_of(rig):
    return {e.list_id: e for e in rig.added if getattr(e, "kind", None) != "member"}


class TodoListLifecycleTests(unittest.TestCase):
    def test_removed_list_goes_unavailable_and_comes_back(self):
        rig = load([("a", "Grocery"), ("b", "ToDo")])
        per = lists_of(rig)
        self.assertEqual(set(per), {"a", "b"})
        rig.coord.data = {"a": {"name": "Grocery"}}
        rig.coord.listeners[0]()
        self.assertTrue(per["a"].available)
        self.assertFalse(per["b"].available)
        self.assertEqual(per["b"].writes, 1)
        rig.coord.data = {"a": {"name": "Grocery"}, "b": {"name": "ToDo"}}
        rig.coord.listeners[0]()
        self.assertTrue(per["b"].available)

    def test_renamed_list_refreshes_its_name_in_place(self):
        rig = load([("a", "Grocery")])
        ent = lists_of(rig)["a"]
        before = ent._attr_unique_id
        rig.coord.data = {"a": {"name": "Groceries"}}
        rig.coord.listeners[0]()
        self.assertEqual(ent.name, "Groceries")
        self.assertEqual(ent._attr_unique_id, before)
        self.assertEqual(len(rig.added), 1)

    def test_new_list_is_added(self):
        rig = load([("a", "Grocery")])
        rig.coord.data = {"a": {"name": "Grocery"}, "c": {"name": "Camping"}}
        rig.coord.listeners[0]()
        self.assertEqual(set(lists_of(rig)), {"a", "c"})


class RegistryCleanupTests(unittest.TestCase):
    def entry(self, uid, entity_id):
        return NS(unique_id=uid, entity_id=entity_id, config_entry_id="e1")

    def test_stale_list_entries_are_removed_live_ones_kept(self):
        stale = self.entry("skylight_111_list_gone", "todo.gone")
        live = self.entry("skylight_111_list_a", "todo.grocery")
        member = self.entry("skylight_111_chore_todo_1", "todo.chores")
        other = self.entry("skylight_222_list_z", "todo.z")
        rig = load([("a", "Grocery")], [stale, live, member, other])
        self.assertEqual(rig.registry.removed, ["todo.gone"])


class ListsOkGuardTests(unittest.TestCase):
    """Review round 5: the lists coordinator silently drops a list whose items fetch failed, so
    'absent from data' must never retire a registry entry or mark a list missing unless every
    list's items were fetched."""

    @staticmethod
    def coordinator_scope():
        """The real _async_update_data, _data_rows and __init__ (on a stub base), compiled from source."""
        import ast
        from datetime import timedelta

        src = (PKG / "coordinator.py").read_text(encoding="utf-8")
        api_src = (PKG / "api.py").read_text(encoding="utf-8")
        tree = ast.parse(src)
        cls = next(c for c in tree.body if isinstance(c, ast.ClassDef) and c.name == "SkylightListsCoordinator")
        method = next(m for m in cls.body if isinstance(m, ast.AsyncFunctionDef) and m.name == "_async_update_data")
        init = next(m for m in cls.body if isinstance(m, ast.FunctionDef) and m.name == "__init__")
        rows_fn = next(n for n in ast.parse(api_src).body if isinstance(n, ast.FunctionDef) and n.name == "_data_rows")

        class StubBase:
            def __init__(self, *args, **kwargs):
                self.base_kwargs = kwargs

        probe = ast.ClassDef(name="Probe", bases=[ast.Name(id="DataUpdateCoordinator", ctx=ast.Load())], keywords=[], body=[init], decorator_list=[])
        scope = {"_LOGGER": NS(warning=lambda *a, **k: None), "ConfigEntryAuthFailed": type("ConfigEntryAuthFailed", (Exception,), {}),
                 "UpdateFailed": type("UpdateFailed", (Exception,), {}), "SkylightAuthError": type("SkylightAuthError", (Exception,), {}),
                 "SkylightAPIError": type("SkylightAPIError", (Exception,), {}), "timedelta": timedelta, "Any": object,
                 "DOMAIN": "skylight", "LISTS_SCAN_INTERVAL": 120, "DataUpdateCoordinator": StubBase}
        future = ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0)
        exec(compile(ast.fix_missing_locations(ast.Module(body=[future, rows_fn, method, probe], type_ignores=[])), src, "exec"), scope)  # noqa: S102
        return scope

    class API:
        def __init__(self, lists_doc, fail=None, error=None):
            self.lists_doc, self.fail, self.error = lists_doc, fail, error

        async def get_lists(self, fid):
            if isinstance(self.lists_doc, Exception):
                raise self.lists_doc
            return self.lists_doc

        async def get_list_items(self, fid, lid):
            if lid == self.fail:
                raise self.error
            return {"included": []}

    def test_a_malformed_lists_document_is_never_zero_lists_with_a_clean_poll(self):
        # review round 6: an empty-body 200 parses to {} — that must not read as "no lists, all fetched"
        import asyncio

        scope = self.coordinator_scope()
        for doc in ({}, [], {"data": None}, {"data": {}}, None, "x"):
            coord = NS(api=self.API(doc), frame_id="111")
            with self.assertRaises(scope["UpdateFailed"], msg=f"doc={doc!r}"):
                asyncio.run(scope["_async_update_data"](coord))
            self.assertFalse(getattr(coord, "lists_ok", False))
        empty = NS(api=self.API({"data": []}), frame_id="111")
        self.assertEqual(asyncio.run(scope["_async_update_data"](empty)), {})
        self.assertTrue(empty.lists_ok)

    def test_coordinator_records_whether_every_list_was_fetched(self):
        import asyncio

        scope = self.coordinator_scope()
        good = {"data": [{"id": "a", "attributes": {"label": "A"}}, {"id": "b", "attributes": {"label": "B"}}]}
        ok = NS(api=self.API(good, error=scope["SkylightAPIError"]()), frame_id="111")
        data = asyncio.run(scope["_async_update_data"](ok))
        self.assertTrue(ok.lists_ok)
        self.assertEqual(set(data), {"a", "b"})
        bad = NS(api=self.API(good, fail="b", error=scope["SkylightAPIError"]()), frame_id="111")
        data = asyncio.run(scope["_async_update_data"](bad))
        self.assertFalse(bad.lists_ok)
        self.assertEqual(set(data), {"a"})

    def test_a_fresh_coordinator_starts_not_ok(self):
        scope = self.coordinator_scope()
        coord = scope["Probe"](NS(), api=NS(), frame_id="111")
        self.assertIs(coord.lists_ok, False)

    def entry(self, uid, entity_id):
        return NS(unique_id=uid, entity_id=entity_id, config_entry_id="e1")

    def test_cleanup_is_skipped_when_any_items_fetch_failed(self):
        stale = self.entry("skylight_111_list_gone", "todo.gone")
        live_b = self.entry("skylight_111_list_b", "todo.b")
        rig = load([("a", "A")], [stale, live_b], lists_ok=False)
        self.assertEqual(rig.registry.removed, [])

    def test_a_live_list_missing_because_of_a_failed_fetch_is_not_marked_missing(self):
        rig = load([("a", "A"), ("b", "B")], lists_ok=True)
        per = lists_of(rig)
        rig.coord.lists_ok = False
        rig.coord.data = {"a": {"name": "A"}}
        rig.coord.listeners[0]()
        self.assertTrue(per["b"].available)
        rig.coord.lists_ok = True
        rig.coord.listeners[0]()
        self.assertFalse(per["b"].available)

    def test_a_returning_list_writes_its_state(self):
        rig = load([("a", "A"), ("b", "B")])
        per = lists_of(rig)
        rig.coord.data = {"a": {"name": "A"}}
        rig.coord.listeners[0]()
        before = per["b"].writes
        rig.coord.data = {"a": {"name": "A"}, "b": {"name": "B"}}
        rig.coord.listeners[0]()
        self.assertEqual(per["b"].writes, before + 1)

    def test_prefix_collisions_never_touch_a_live_list_or_another_scheme(self):
        twelve = self.entry("skylight_111_list_12", "todo.twelve")
        onetwothree = self.entry("skylight_111_list_123", "todo.onetwothree")
        chore = self.entry("skylight_111_chore_todo_12", "todo.chores")
        other_frame = self.entry("skylight_1111_list_12", "todo.other")
        rig = load([("12", "Twelve")], [twelve, onetwothree, chore, other_frame])
        self.assertEqual(rig.registry.removed, ["todo.onetwothree"])

    def test_a_frame_id_containing_the_scheme_words_never_widens_the_match(self):
        own = self.entry("skylight_1_list_2_list_x", "todo.own")  # ours: live list x on frame 1_list_2
        other = self.entry("skylight_1_list_x", "todo.other")  # frame "1", list "x": not ours to touch
        rig = load([("x", "Ex")], [own, other], frame_id="1_list_2")
        self.assertEqual(rig.registry.removed, [])


if __name__ == "__main__":
    unittest.main()
