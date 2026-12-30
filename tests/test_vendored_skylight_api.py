"""The vendored skylight_api package is a byte-exact copy of a published release.

A custom integration cannot declare pip requirements, so the client library
lives under custom_components/skylight/lib/ as a vendored copy. These tests pin
what that means: no file differs from VENDORED.md, the manifest names the
release and its tag, the package imports with nothing but the standard library
plus aiohttp (never Home Assistant), and every name the component imports from
it exists.
"""
from __future__ import annotations

import ast
import json
import re
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LIB = ROOT / "custom_components" / "skylight" / "lib"
PKG = LIB / "skylight_api"
MANIFEST = LIB / "VENDORED.md"
SCRIPT = ROOT / "scripts" / "vendor_skylight_api.py"

COMPONENT = ROOT / "custom_components" / "skylight"


def component_imports() -> list[tuple[str, tuple[str, ...]]]:
    """Every name the component imports from the vendored package, read from its
    own import statements — the pin cannot drift from the code it pins."""
    found: dict[str, set[str]] = {}
    for source in sorted(COMPONENT.glob("*.py")):
        for node in ast.walk(ast.parse(source.read_text(encoding="utf-8"))):
            if (isinstance(node, ast.ImportFrom) and node.level == 1 and node.module
                    and node.module.startswith("lib.skylight_api")):
                module = "skylight_api" + node.module[len("lib.skylight_api"):]
                found.setdefault(module, set()).update(alias.name for alias in node.names)
    return sorted((module, tuple(sorted(names))) for module, names in found.items())


def manifest_version() -> str:
    return re.search(r"^# Vendored: skylight_api (\S+)$", MANIFEST.read_text(encoding="utf-8"), re.MULTILINE).group(1)


class VendoredPackageTests(unittest.TestCase):
    def test_no_file_differs_from_the_manifest(self) -> None:
        proc = subprocess.run(
            [sys.executable, str(SCRIPT), "--check"], check=False, capture_output=True, text=True
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_the_manifest_names_the_release_and_its_tag(self) -> None:
        text = MANIFEST.read_text(encoding="utf-8")
        self.assertIsNotNone(re.search(r"^# Vendored: skylight_api \d+\.\d+\.\d+$", text, re.MULTILINE))
        self.assertIn("https://github.com/skylight-community/skylight-api", text)
        self.assertIn(f"`v{manifest_version()}`", text)
        self.assertIn("git archive", text)

    def test_the_package_imports_without_home_assistant(self) -> None:
        """The component's own tests never install HA; the vendored package must not need it."""
        code = (
            "import sys; sys.path.insert(0, sys.argv[1]); import skylight_api; "
            "assert 'homeassistant' not in sys.modules; print(skylight_api.__version__)"
        )
        proc = subprocess.run([sys.executable, "-c", code, str(LIB)], check=False, capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), manifest_version())

    def test_every_name_the_component_imports_exists(self) -> None:
        """In a subprocess, like the import test: the suite's other rigs keep their
        own `skylight_api` module objects, and must not have them swapped underneath."""
        wanted = component_imports()
        self.assertTrue(wanted, "the component imports nothing from the package?")
        code = (
            "import importlib, json, sys\n"
            "sys.path.insert(0, sys.argv[1])\n"
            "missing = []\n"
            "for module, names in json.loads(sys.argv[2]):\n"
            "    mod = importlib.import_module(module)\n"
            "    missing += [f'{module}.{n}' for n in names if not hasattr(mod, n)]\n"
            "print('\\n'.join(missing))\n"
        )
        proc = subprocess.run(
            [sys.executable, "-c", code, str(LIB), json.dumps(wanted)],
            check=False, capture_output=True, text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), "")

    def test_no_private_name_is_imported(self) -> None:
        """The component reads only the package's public names — data_rows since
        0.3.1, not the old private _data_rows — so a re-vendor can never break it
        on a renamed helper."""
        private = [f"{module}.{name}" for module, names in component_imports() for name in names if name.startswith("_")]
        self.assertEqual(private, [])

    def test_no_stray_files_in_the_vendor_directory(self) -> None:
        self.assertEqual(sorted(p.name for p in LIB.iterdir()), ["VENDORED.md", "skylight_api"])


if __name__ == "__main__":
    unittest.main()
