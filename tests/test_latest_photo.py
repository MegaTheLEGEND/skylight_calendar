"""The "Latest photo" image entity picks the newest PHOTO, never a video (S3).

upload_media admits mp4/mov, so the frame's feed can hold videos. The entity
proxies whatever _latest() returns as image/jpeg, so a video at the top of the
feed was served as a broken picture. Wire shape (captured 2026-12-14): items
under "data", each {"id", "attributes": {"asset_type": "photo"|"video",
"created_at": ISO-8601, ...}}. The feed is newest-first, but the entity must
not rely on that: it picks by created_at.

Handlers are loaded from the real source by AST with a stub dt_util, as the
other offline tests do.
"""

from __future__ import annotations

import ast
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace as NS

IMAGE = Path(__file__).resolve().parents[1] / "custom_components/skylight/image.py"


def load_image_methods() -> dict:
    tree = ast.parse(IMAGE.read_text(encoding="utf-8"))
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "SkylightLatestPhoto")
    wanted = {"_latest", "_sync_url"}
    fns = [n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name in wanted]
    assert {f.name for f in fns} == wanted, sorted(f.name for f in fns)
    scope = {"dt_util": NS(utcnow=lambda: "NOW", parse_datetime=datetime.fromisoformat)}
    exec(compile(ast.Module(body=fns, type_ignores=[]), str(IMAGE), "exec"), scope)  # noqa: S102
    return scope


def item(id_, asset_type, created_at, caption=""):
    return {"id": id_, "type": "message_status",
            "attributes": {"id": id_, "asset_type": asset_type, "created_at": created_at, "asset_url": f"https://cdn.example/{id_}.jpg",
                           "caption": caption, "status": "downloaded"}}


VIDEO_NEWEST = item("9000003", "video", "2026-12-15T16:00:00.000Z", "clip")
PHOTO_1 = item("9000002", "photo", "2026-12-15T15:00:00.000Z", "lunch")
PHOTO_2 = item("9000001", "photo", "2026-12-15T14:00:00.000Z", "breakfast")


class LatestPhotoPicksTests(unittest.TestCase):
    def setUp(self):
        self.scope = load_image_methods()
        self.latest = self.scope["_latest"]

    def entity(self, items):
        return NS(coordinator=NS(data=items))

    def test_a_video_at_the_top_of_the_feed_is_skipped(self):
        self.assertEqual(self.latest(self.entity([VIDEO_NEWEST, PHOTO_1, PHOTO_2])), PHOTO_1)

    def test_the_newest_photo_wins_by_created_at_even_if_the_feed_is_out_of_order(self):
        self.assertEqual(self.latest(self.entity([PHOTO_2, PHOTO_1])), PHOTO_1)

    def test_only_videos_means_no_photo(self):
        self.assertIsNone(self.latest(self.entity([VIDEO_NEWEST, item("1", "video", "2026-12-15T10:00:00.000Z")])))

    def test_empty_or_malformed_feeds_mean_no_photo(self):
        for items in ([], None, ["junk", None, 7, {"id": "x"}, {"attributes": None}]):
            with self.subTest(items=items):
                self.assertIsNone(self.latest(self.entity(items)))

    def test_items_without_asset_type_are_not_assumed_to_be_photos(self):
        # Same rule as skylight.get_photos: an item must say it is a photo.
        self.assertIsNone(self.latest(self.entity([{"id": "1", "attributes": {"created_at": "2026-12-15T10:00:00.000Z"}}])))

    def test_a_photo_missing_created_at_loses_to_one_that_has_it(self):
        undated = {"id": "9", "attributes": {"asset_type": "photo"}}
        self.assertEqual(self.latest(self.entity([undated, PHOTO_2])), PHOTO_2)
        # …but still wins when it is the only photo.
        self.assertEqual(self.latest(self.entity([undated])), undated)

    def test_timestamps_are_parsed_not_compared_as_strings(self):
        # Reviewer's counterexample: as strings '…00Z' sorts after '…00.500Z'.
        earlier = item("1", "photo", "2026-12-15T15:00:00Z")
        later = item("2", "photo", "2026-12-15T15:00:00.500Z")
        self.assertEqual(self.latest(self.entity([earlier, later])), later)
        # An offset form equals its UTC twin; the later instant still wins.
        offset = item("3", "photo", "2026-12-15T09:00:00-06:00")  # == 15:00:00Z
        self.assertEqual(self.latest(self.entity([offset, later])), later)
        self.assertEqual(self.latest(self.entity([later, offset])), later)

    def test_a_non_string_created_at_counts_as_undated(self):
        weird = {"id": "9", "attributes": {"asset_type": "photo", "created_at": 1765810800}}
        self.assertEqual(self.latest(self.entity([weird, PHOTO_2])), PHOTO_2)

    def test_a_newest_photo_without_a_url_clears_the_previous_bytes(self):
        sync = self.scope["_sync_url"]
        urlless = {"id": "7", "attributes": {"asset_type": "photo", "created_at": "2026-12-15T18:00:00.000Z"}}
        entity = NS(coordinator=NS(data=[urlless, PHOTO_1]), _current_url="https://cdn.example/9000002.jpg", _cached_image=b"old")
        entity._latest = lambda: self.latest(entity)
        sync(entity)
        self.assertIsNone(entity._attr_image_url)
        self.assertIsNone(entity._current_url)
        self.assertIsNone(entity._cached_image)

    def test_the_entity_keeps_the_last_photo_when_a_video_is_newest(self):
        sync = self.scope["_sync_url"]
        entity = NS(coordinator=NS(data=[VIDEO_NEWEST, PHOTO_1]), _current_url=None, _cached_image=b"old")
        entity._latest = lambda: self.latest(entity)
        sync(entity)
        self.assertEqual(entity._attr_image_url, "https://cdn.example/9000002.jpg")
        self.assertEqual(entity._attr_image_last_updated, "NOW")

    def test_the_entity_clears_when_only_videos_remain(self):
        sync = self.scope["_sync_url"]
        entity = NS(coordinator=NS(data=[VIDEO_NEWEST]), _current_url="https://x/old", _cached_image=b"old")
        entity._latest = lambda: self.latest(entity)
        sync(entity)
        self.assertIsNone(entity._attr_image_url)
        self.assertIsNone(entity._current_url)
        self.assertIsNone(entity._cached_image)

    def test_the_docstring_no_longer_promises_a_sort_that_does_not_exist(self):
        src = IMAGE.read_text(encoding="utf-8")
        self.assertNotIn("fall back to created_at sort if not", src)


if __name__ == "__main__":
    unittest.main()
