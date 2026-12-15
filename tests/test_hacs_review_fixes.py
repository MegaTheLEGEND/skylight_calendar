"""Offline regression tests for the HACS default review fixes (#15502).

These invariants are structural — "no filesystem stat on the event loop" and
"no raw vendor URL in state attributes" — so they are asserted against the
handler source, the same pattern as the blank-calendar schema test.
Run: python -m unittest discover -s tests -v
"""
from __future__ import annotations

import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
INIT = ROOT / "custom_components/skylight/__init__.py"
IMAGE = ROOT / "custom_components/skylight/image.py"


def upload_handler_source() -> str:
    """The _handle_upload_media handler body, from its def to its registration."""
    src = INIT.read_text(encoding="utf-8")
    start = src.index("async def _handle_upload_media")
    end = src.index("SERVICE_UPLOAD_MEDIA", start)
    return src[start:end]


class LatestPhotoAttributesTests(unittest.TestCase):
    def test_thumbnail_url_is_not_published_in_attributes(self):
        # The raw Skylight URL of a private family photo must not appear in
        # state attributes: every HA user can read them and the recorder
        # stores them. The image entity serves the photo through HA's
        # authenticated proxy instead.
        self.assertNotIn('"thumbnail_url": attrs.get("thumbnail_url")', IMAGE.read_text(encoding="utf-8"))

    def test_thumbnail_url_removes_as_internal_image_source_only(self):
        # The URL itself stays legitimate as an internal fallback for the
        # entity's own proxied image location.
        self.assertIn('or attrs.get("thumbnail_url")', IMAGE.read_text(encoding="utf-8"))


class UploadMediaEventLoopTests(unittest.TestCase):
    def setUp(self):
        self.src = upload_handler_source()

    def test_allowlist_check_comes_before_any_stat(self):
        # is_allowed_path is string logic; the existence check is a stat.
        # A disallowed path must be rejected without ever being stat'ed.
        self.assertIn("is_allowed_path(str(path))", self.src)
        self.assertIn("path.is_file()", self.src)
        self.assertLess(
            self.src.index("is_allowed_path(str(path))"),
            self.src.index("path.is_file()"),
        )

    def test_existence_check_runs_in_the_executor(self):
        # path.is_file() blocks; it must run inside the same executor job as
        # the read, never directly on the event loop.
        self.assertIn("async_add_executor_job(_read_upload)", self.src)
        self.assertIn("def _read_upload", self.src)

    def test_no_direct_event_loop_stat_remains(self):
        # The old on-loop pattern must be gone: stat now raises
        # FileNotFoundError inside the executor and is translated there.
        self.assertNotIn('raise HomeAssistantError(f"File not found: {path}")', self.src)
        self.assertIn('raise FileNotFoundError(f"File not found: {path}")', self.src)


class UploadSigningOffloadTests(unittest.TestCase):
    """The HACS reviewer's follow-up on the merged submission: SHA-256 of the
    complete upload body is CPU-bound and must not run on the event loop."""

    def test_signing_runs_in_a_worker_thread(self):
        src = (ROOT / "custom_components/skylight/api.py").read_text(encoding="utf-8")
        start = src.index("async def upload_media")
        nxt = src.find("async def ", start + 1)
        body = src[start : nxt if nxt != -1 else len(src)]
        self.assertNotIn("put_headers = _sigv4_sign(", body)
        i = body.index("await asyncio.to_thread(")
        self.assertIn("_sigv4_sign", body[i : i + 80])


if __name__ == "__main__":
    unittest.main()
