"""The vendored skylight_api package is a byte-exact copy of a published release.

A custom integration cannot declare pip requirements, so the client library
lives under custom_components/skylight/lib/ as a vendored copy. These tests pin
what that means: no file differs from VENDORED.md, the manifest names the
release and its tag, the package imports with nothing but the standard library
plus aiohttp (never Home Assistant), and every name the component imports from
it exists.
"""
from __future__ import annotations

import importlib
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

# What custom_components/skylight imports from the package. The private
# _data_rows is deliberate: the coordinator reads collection documents with
# the same defensive parser the client uses, and the pin below makes that safe.
FROM_PACKAGE = (
    "SkylightAPI", "SkylightAPIError", "SkylightAuthError", "auth_error_message",
    "exchange_authorization_code", "exchange_refresh_token", "frame_plus",
    "async_answer_mfa_challenge", "async_fetch_authorization_code",
    "SkylightLoginError", "SkylightInvalidCredentials", "SkylightMfaRequired",
    "SkylightInvalidMfaCode",
)
FROM_CLIENT = ("_data_rows",)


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
        self.assertIn("devinslick/skylight-api", text)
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
        sys.path.insert(0, str(LIB))
        self.addCleanup(sys.path.remove, str(LIB))
        try:
            package = importlib.import_module("skylight_api")
            client = importlib.import_module("skylight_api.client")
        finally:
            for name in [m for m in sys.modules if m == "skylight_api" or m.startswith("skylight_api.")]:
                del sys.modules[name]
        for name in FROM_PACKAGE:
            self.assertTrue(hasattr(package, name), name)
        for name in FROM_CLIENT:
            self.assertTrue(hasattr(client, name), name)

    def test_no_stray_files_in_the_vendor_directory(self) -> None:
        self.assertEqual(sorted(p.name for p in LIB.iterdir()), ["VENDORED.md", "skylight_api"])


if __name__ == "__main__":
    unittest.main()
