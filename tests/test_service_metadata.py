"""Every registered action is described for Home Assistant's action editor.

Home Assistant shows action names, descriptions and fields from services.yaml
and the services section of strings.json / translations/en.json. An action
missing from either shows up with no description or field labels.

Run from the repository root: python -m unittest discover -s tests -v
"""
from __future__ import annotations

import ast
import json
import unittest
from pathlib import Path

import yaml
from test_service_authorization import load_exact_nodes

PKG = Path(__file__).resolve().parents[1] / "custom_components/skylight"


class ServiceMetadataTests(unittest.TestCase):
    def setUp(self):
        self.yaml = yaml.safe_load((PKG / "services.yaml").read_text(encoding="utf-8"))
        scope = load_exact_nodes()
        self.registered = {name for name, *_ in scope["_WRITE_SERVICES"]} | {scope["SERVICE_UPLOAD_MEDIA"], scope["SERVICE_GET_EVENTS"], scope["SERVICE_GET_MEALS"], scope["SERVICE_GET_RECIPES"], scope["SERVICE_GET_REWARDS"], scope["SERVICE_GET_CALENDARS"], scope["SERVICE_GET_PHOTOS"]}

    def test_every_registered_action_is_in_services_yaml(self):
        self.assertEqual(self.registered, set(self.yaml))

    def test_services_yaml_fields_match_the_schemas(self):
        """The action editor can only offer what services.yaml documents, and
        the schema is what the handler accepts. A field in one but not the
        other is drift (update_chore accepted frame_id undocumented for a
        while, so the UI could not target a second frame)."""
        tree = ast.parse((PKG / "__init__.py").read_text(encoding="utf-8"))

        def field_keys(node):
            keys = set()
            for sub in ast.walk(node):
                if isinstance(sub, ast.Call) and isinstance(sub.func, ast.Attribute) and sub.func.attr in ("Required", "Optional"):
                    keys.add(sub.args[0].value)
            return keys

        frame_keys = set()
        for n in tree.body:
            if isinstance(n, ast.Assign) and isinstance(n.targets[0], ast.Name) and n.targets[0].id == "_FRAME_ID_FIELD":
                frame_keys |= field_keys(n.value)
        schemas = {}
        for n in tree.body:
            if isinstance(n, ast.Assign) and isinstance(n.targets[0], ast.Name) and n.targets[0].id.endswith("_SCHEMA"):
                keys = field_keys(n.value)
                for sub in ast.walk(n.value):
                    if isinstance(sub, ast.Dict):
                        for k, v in zip(sub.keys, sub.values):
                            if k is None and isinstance(v, ast.Name) and v.id == "_FRAME_ID_FIELD":
                                keys |= frame_keys
                schemas[n.targets[0].id] = keys
        constants = {
            n.targets[0].id: n.value.value
            for n in tree.body
            if isinstance(n, ast.Assign) and isinstance(n.targets[0], ast.Name) and n.targets[0].id.startswith("SERVICE_") and isinstance(n.value, ast.Constant)
        }
        service_schema = {}
        for node in ast.walk(tree):
            names = []
            if isinstance(node, ast.Tuple):
                names = [e.id for e in node.elts if isinstance(e, ast.Name)]
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "async_register":
                names = [x.id for x in list(node.args) + [k.value for k in node.keywords] if isinstance(x, ast.Name)]
            svc = [x for x in names if x.startswith("SERVICE_")]
            sch = [x for x in names if x.endswith("_SCHEMA")]
            if len(svc) == 1 and len(sch) == 1:
                service_schema[svc[0]] = sch[0]
        self.assertEqual(set(constants.values()), set(self.yaml), "every registered service is documented")
        for const, schema_name in service_schema.items():
            action = constants[const]
            with self.subTest(action=action):
                self.assertEqual(
                    schemas[schema_name], set(self.yaml[action].get("fields", {})), f"{action}: schema {schema_name}"
                )

    def test_translations_match_services_yaml(self):
        for name in ("strings.json", "translations/en.json"):
            services = json.loads((PKG / name).read_text(encoding="utf-8"))["services"]
            with self.subTest(file=name):
                self.assertEqual(set(services), set(self.yaml))
                for action, spec in self.yaml.items():
                    self.assertEqual(
                        set(services[action].get("fields", {})),
                        set(spec.get("fields", {})),
                        f"{name}: fields of {action}",
                    )


if __name__ == "__main__":
    unittest.main()
