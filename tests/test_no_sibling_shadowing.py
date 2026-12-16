"""``__init__.py`` must not bind a top-level name that one of its platform modules is also called.

Live 2026-12-15: ``import time`` in ``__init__.py`` worked offline, but importing a
submodule rebinds its name on the parent package — and the parent package's namespace IS
``__init__.py``'s globals — so once HA forwarded the ``time`` platform, the global ``time``
was ``custom_components.skylight.time`` (``has no attribute 'monotonic'``) and
``skylight.get_photos`` answered 500. Only ``__init__.py`` is exposed: a sibling module
such as ``coordinator.py`` has its own globals and ``import time`` there is fine.

The offline suite injects the stdlib into every exec scope, so it cannot see this; this guard can.
It also checks that every top-level name ``__init__.py`` USES is either imported there or a
sibling/relative import — a NameError waiting for prod otherwise (``asyncio`` was, same day).
"""
from __future__ import annotations

import ast
import unittest
from pathlib import Path

PKG = Path(__file__).resolve().parents[1] / "custom_components" / "skylight"
INIT = PKG / "__init__.py"


class SiblingShadowingTests(unittest.TestCase):
    def test_the_package_init_never_binds_a_platform_module_s_name(self):
        siblings = {p.stem for p in PKG.glob("*.py")} - {"__init__"}
        tree = ast.parse(INIT.read_text(encoding="utf-8"))
        offenders = []
        for node in tree.body:
            if isinstance(node, ast.Import):
                for alias in node.names:
                    bound = alias.asname or alias.name.split(".")[0]
                    if bound in siblings:
                        offenders.append(f"__init__.py:{node.lineno} binds {bound!r} (a platform module's name)")
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                for alias in node.names:
                    bound = alias.asname or alias.name
                    if bound in siblings:
                        offenders.append(f"__init__.py:{node.lineno} binds {bound!r} (a platform module's name)")
        self.assertEqual(offenders, [], "\n".join(offenders))

    def test_every_stdlib_or_sibling_module_prefix_the_package_init_uses_is_bound_there(self):
        # ``asyncio.get_running_loop()`` shipped without ``import asyncio`` on 2026-12-15
        # (the offline loader injects it). Any attribute base that is a stdlib or sibling
        # module name must be bound at module level (or be a parameter of its function).
        import sys

        siblings = {p.stem for p in PKG.glob("*.py")} - {"__init__"}
        module_like = set(sys.stdlib_module_names) | siblings
        tree = ast.parse(INIT.read_text(encoding="utf-8"))
        bound = set()
        for node in tree.body:
            if isinstance(node, ast.Import):
                bound |= {(a.asname or a.name.split(".")[0]) for a in node.names}
            elif isinstance(node, ast.ImportFrom):
                bound |= {(a.asname or a.name) for a in node.names}
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                bound.add(node.name)
            elif isinstance(node, (ast.Assign, ast.AnnAssign)):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                bound |= {t.id for t in targets if isinstance(t, ast.Name)}
        params = set()
        for n in ast.walk(tree):
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                args = n.args
                params |= {a.arg for a in args.args + args.kwonlyargs + args.posonlyargs}
        prefixes = {n.value.id for n in ast.walk(tree) if isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name)}
        missing = sorted(p for p in prefixes - bound - params if p in module_like)
        self.assertEqual(missing, [], "stdlib/sibling module names used as attribute bases in __init__.py but never bound there")

    def test_the_platform_modules_are_what_the_setup_forwards(self):
        names = {p.stem for p in PKG.glob("*.py")}
        for platform in ("time", "calendar", "sensor", "switch", "number", "image", "todo", "binary_sensor"):
            self.assertIn(platform, names)


if __name__ == "__main__":
    unittest.main()
