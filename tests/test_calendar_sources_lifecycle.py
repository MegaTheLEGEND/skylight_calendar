"""F7 — source-calendar entity lifecycle: disappearance, return, rename, registry cleanup.

Loads the real setup function and entity class from calendar.py by AST with
stub Home Assistant bases, and drives the coordinator listener by hand.
"""
from __future__ import annotations

import ast
import unittest
from pathlib import Path
from types import SimpleNamespace as NS

PKG = Path(__file__).resolve().parents[1] / "custom_components/skylight"


class _Feature(int):
    CREATE_EVENT = 1
    UPDATE_EVENT = 2
    DELETE_EVENT = 4


class _Base:
    """Stub for _SkylightCalendarBase: a coordinator entity whose name lives in _attr_name."""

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


class _Registry:
    def __init__(self, entries):
        self.entries = entries
        self.removed = []

    def async_entries_for_config_entry(self, registry, entry_id):
        assert registry is self
        return [e for e in self.entries if e.config_entry_id == entry_id]

    def async_remove(self, entity_id):
        self.removed.append(entity_id)


def load(data, registry_entries=(), source_list_ok=True):
    tree = ast.parse((PKG / "calendar.py").read_text(encoding="utf-8"))
    wanted = {"_remove_stale_source_entries", "async_setup_entry"}
    nodes = [n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name in wanted]
    nodes.append(next(c for c in tree.body if isinstance(c, ast.ClassDef) and c.name == "SkylightSourceCalendar"))
    future = ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0)
    registry = _Registry(list(registry_entries))
    er = NS(async_get=lambda hass: registry, async_entries_for_config_entry=registry.async_entries_for_config_entry)
    coord = NS(data=data, listeners=[])
    coord.async_add_listener = lambda cb: coord.listeners.append(cb) or (lambda: None)
    added = []
    hass = NS(data={"skylight": {"entry-1": {"calendar_coordinator": coord, "frame_id": "111", "frame_name": "Kitchen"}}})
    entry = NS(entry_id="entry-1", async_on_unload=lambda unsub: None)
    scope = {
        "DOMAIN": "skylight", "er": er, "callback": lambda fn: fn, "CalendarEntity": type("CalendarEntity", (), {}),
        "CalendarEntityFeature": _Feature, "_SkylightCalendarBase": _Base,
        "SkylightAggregateCalendar": type("SkylightAggregateCalendar", (_Base,), {}),
    }
    exec(compile(ast.fix_missing_locations(ast.Module(body=[future, *nodes], type_ignores=[])), str(PKG / "calendar.py"), "exec"), scope)  # noqa: S102
    import asyncio

    def _add(ents):
        # HA sets hass on every entity it adds; the lifecycle writes state on
        # entities that already have one.
        for e in ents:
            e.hass = hass
        added.extend(ents)

    asyncio.run(scope["async_setup_entry"](hass, entry, _add))
    return NS(scope=scope, coord=coord, added=added, registry=registry, hass=hass, entry=entry)


def sources(*pairs, ok=True):
    return {"source_calendars": [{"id": i, "name": n, "editable": True} for i, n in pairs], "source_calendars_ok": ok}


class LifecycleTests(unittest.TestCase):
    def test_removed_source_goes_unavailable_on_the_next_successful_poll(self):
        rig = load(sources(("a", "Home"), ("b", "Work")))
        per_source = {e._source_id: e for e in rig.added if hasattr(e, "_source_id")}
        self.assertEqual(set(per_source), {"a", "b"})
        rig.coord.data = sources(("a", "Home"))
        rig.coord.listeners[0]()
        self.assertTrue(per_source["a"].available)
        self.assertFalse(per_source["b"].available)
        self.assertEqual(per_source["b"].writes, 1)
        self.assertEqual(len(rig.added), 3)

    def test_a_failed_source_fetch_never_reads_as_everything_gone(self):
        rig = load(sources(("a", "Home")))
        ent = next(e for e in rig.added if getattr(e, "_source_id", None) == "a")
        rig.coord.data = {"source_calendars": [], "source_calendars_ok": False}
        rig.coord.listeners[0]()
        self.assertTrue(ent.available)

    def test_a_returning_source_comes_back_and_a_new_one_is_added(self):
        rig = load(sources(("a", "Home")))
        ent = next(e for e in rig.added if getattr(e, "_source_id", None) == "a")
        rig.coord.data = sources(("b", "Work"))
        rig.coord.listeners[0]()
        self.assertFalse(ent.available)
        rig.coord.data = sources(("a", "Home"), ("b", "Work"))
        rig.coord.listeners[0]()
        self.assertTrue(ent.available)
        self.assertEqual({getattr(e, "_source_id", None) for e in rig.added}, {None, "a", "b"})

    def test_a_renamed_source_keeps_its_entity_and_shows_the_new_name(self):
        rig = load(sources(("a", "Home")))
        ent = next(e for e in rig.added if getattr(e, "_source_id", None) == "a")
        before = ent._attr_unique_id
        rig.coord.data = sources(("a", "Our calendar"))
        rig.coord.listeners[0]()
        self.assertEqual(ent.name, "Our calendar")
        self.assertEqual(ent._attr_unique_id, before)
        self.assertEqual(ent.writes, 1)
        self.assertEqual(len(rig.added), 2)


class RegistryCleanupTests(unittest.TestCase):
    def entry(self, uid, entity_id):
        return NS(unique_id=uid, entity_id=entity_id, config_entry_id="entry-1")

    def test_stale_source_entries_are_removed_at_setup_live_ones_kept(self):
        stale = self.entry("skylight_111_calendar_source_gone", "calendar.gone")
        live = self.entry("skylight_111_calendar_source_a", "calendar.home")
        other = self.entry("skylight_111_calendar", "calendar.kitchen")
        other_frame = self.entry("skylight_222_calendar_source_z", "calendar.z")
        rig = load(sources(("a", "Home")), [stale, live, other, other_frame])
        self.assertEqual(rig.registry.removed, ["calendar.gone"])

    def test_cleanup_is_skipped_when_the_source_list_was_not_fetched(self):
        stale = self.entry("skylight_111_calendar_source_gone", "calendar.gone")
        rig = load({"source_calendars": [], "source_calendars_ok": False}, [stale])
        self.assertEqual(rig.registry.removed, [])

    def test_coordinator_records_whether_the_source_list_was_fetched(self):
        src = (PKG / "coordinator.py").read_text(encoding="utf-8")
        self.assertIn('"source_calendars_ok"', src)
        fn = next(n for n in ast.parse(src).body if isinstance(n, ast.ClassDef) and n.name == "SkylightCalendarCoordinator")
        text = ast.get_source_segment(src, next(m for m in fn.body if isinstance(m, ast.AsyncFunctionDef) and m.name == "_async_update_data"))
        self.assertIn("source_calendars_ok", text)


if __name__ == "__main__":
    unittest.main()
