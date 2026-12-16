"""The read-only device-setting sensors (sensor.py SkylightDeviceDiagnostic).

Live 2026-12-16: the frame reports ``sleep_sound: null`` when no sleep sound is selected, and the
sensor read HA's "unknown" for it — truthful, but it looks broken; the Skylight app shows "Off".
Only this key maps null to "off"; every other setting keeps unknown for a missing value.
"""
from __future__ import annotations

import ast
import unittest
from pathlib import Path
from types import SimpleNamespace as NS

PKG = Path(__file__).resolve().parents[1] / "custom_components" / "skylight"


def load():
    src = (PKG / "sensor.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "SkylightDeviceDiagnostic")

    def target_names(node):
        if isinstance(node, ast.Assign):
            return {t.id for t in node.targets if isinstance(t, ast.Name)}
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            return {node.target.id}
        return set()

    consts = [n for n in tree.body if isinstance(n, (ast.Assign, ast.AnnAssign)) and "_NULL_MEANS_OFF" in target_names(n)]
    descs = next(n for n in tree.body if isinstance(n, (ast.Assign, ast.AnnAssign)) and "DEVICE_DIAGNOSTICS" in target_names(n))

    class SkylightDeviceEntity:
        def __init__(self, coordinator, api, frame_id, frame_name, key, unique_suffix=None):
            self.coordinator = coordinator
            self._key = key
            self._attr_unique_id = f"skylight_{frame_id}_{unique_suffix or key}"

        @property
        def _raw_value(self):
            return ((self.coordinator.data or {}).get("attributes") or {}).get(self._key)

    class SensorEntity:
        pass

    class _Desc:
        def __init__(self, **kw):
            self.__dict__.update(kw)

    scope = {"SkylightDeviceEntity": SkylightDeviceEntity, "SensorEntity": SensorEntity,
             "SensorEntityDescription": _Desc, "EntityCategory": NS(DIAGNOSTIC="diagnostic")}
    future = ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0)
    exec(compile(ast.fix_missing_locations(ast.Module(body=[future, descs, *consts, cls], type_ignores=[])), src, "exec"), scope)  # noqa: S102
    return scope


class DeviceSettingSensorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.scope = load()

    def sensor(self, key, value):
        coord = NS(data={"attributes": {key: value}})
        desc = next(d for d in self.scope["DEVICE_DIAGNOSTICS"] if d.key == key)
        return self.scope["SkylightDeviceDiagnostic"](coord, NS(), "111", "Kitchen", desc)

    def test_no_sleep_sound_reads_off_not_unknown(self):
        self.assertEqual(self.sensor("sleep_sound", None).native_value, "off")

    def test_a_selected_sleep_sound_reads_its_name(self):
        self.assertEqual(self.sensor("sleep_sound", "rain").native_value, "rain")

    def test_only_sleep_sound_maps_null_to_off(self):
        # every diagnostic that exists now or is added later, except the one key
        others = [d.key for d in self.scope["DEVICE_DIAGNOSTICS"] if d.key != "sleep_sound"]
        self.assertIn("sleep_mode", others)  # the list is not empty by accident
        for key in others:
            self.assertIsNone(self.sensor(key, None).native_value, key)

    def test_the_mapping_is_one_explicit_key(self):
        self.assertEqual(set(self.scope["_NULL_MEANS_OFF"]), {"sleep_sound"})

    def test_the_sleep_sound_sensor_exists_and_is_diagnostic(self):
        desc = next(d for d in self.scope["DEVICE_DIAGNOSTICS"] if d.key == "sleep_sound")
        self.assertEqual(desc.name, "Sleep sound")
        self.assertEqual(desc.entity_category, "diagnostic")


if __name__ == "__main__":
    unittest.main()
