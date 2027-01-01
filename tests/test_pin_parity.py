"""The manifest and the test requirements must pin the same skylight_api
release — a bump that updates one file and not the other makes CI test a
different release than what deploys (dnowles2, review 6585197210).

Run from the repository root: python -m unittest discover -s tests -v
"""
import json
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class PinParityTests(unittest.TestCase):
    def test_manifest_and_test_requirements_pin_the_same_skylight_api(self):
        manifest = json.loads(
            (ROOT / "custom_components/skylight/manifest.json").read_text(encoding="utf-8"))
        requirements = (ROOT / "tests/requirements.txt").read_text(encoding="utf-8")
        manifest_pins = [r for r in manifest.get("requirements", [])
                         if r.startswith("skylight_api")]
        requirement_pins = re.findall(r"^skylight_api==(\S+)", requirements, re.MULTILINE)
        self.assertEqual(len(manifest_pins), 1,
                         "exactly one skylight_api pin in the manifest")
        self.assertEqual(len(requirement_pins), 1,
                         "exactly one skylight_api pin in tests/requirements.txt")
        self.assertEqual(manifest_pins[0], "skylight_api==" + requirement_pins[0])


if __name__ == "__main__":
    unittest.main()
