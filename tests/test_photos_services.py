"""skylight.get_photos and skylight.delete_photo (issue #38, second half).

Photos and videos on the frame are "messages" in Skylight's feed
(``GET …/messages``, paged by ``meta.next_page_token``); the website deletes
one with ``DELETE …/messages/{id}`` (captured 2026-12-14). Per docs/design.md
the list is a response service (rung 5: a query with a limit) and the delete
is a domain service (rung 6: an action on an object that is not an entity).

Run from the repository root: python -m unittest discover -s tests -v
"""
from __future__ import annotations

import ast
import asyncio
import unittest
from pathlib import Path
from types import SimpleNamespace as NS

import voluptuous as vol
from test_service_authorization import load_exact_nodes

PKG = Path(__file__).resolve().parents[1] / "custom_components" / "skylight"


def photo(photo_id, caption="REPRO cache test", asset_type="photo", **extra):
    attrs = {"id": photo_id, "asset_type": asset_type, "status": "downloaded",
             "sender_id": "1234567", "created_at": "2026-12-14T16:08:56.283Z"}
    if caption is not None:
        attrs["caption"] = caption
    attrs.update(extra)
    return {"id": photo_id, "type": "message_status", "attributes": attrs}


def page(items, has_next=False, next_token=None):
    meta = {"has_next": has_next}
    if next_token:
        meta["next_page_token"] = next_token
    return {"data": items, "meta": meta}


class FeedAPI:
    """Serves feed pages by token and records deletes, like the client would.

    ``details`` maps a message id to the attributes its details call returns
    (the real feed rows carry no caption — live 2026-12-15 — the details do);
    ``fail`` lists ids whose details call raises.
    """

    def __init__(self, pages, details=None, fail=(), error=None):
        self.pages = pages
        self.tokens = []
        self.deletes = []
        self.details = details or {}
        self.fail = set(fail)
        self.error = error or __import__("test_service_authorization").SkylightAPIError("details down")
        self.detail_calls = []

    async def get_photos(self, frame_id, page_token="__START__"):
        self.tokens.append(page_token)
        return self.pages.get(page_token, page([]))

    async def get_photo(self, frame_id, photo_id):
        self.detail_calls.append((frame_id, photo_id))
        if photo_id in self.fail:
            raise self.error
        attrs = self.details.get(photo_id)
        return dict(attrs) if isinstance(attrs, dict) else {}

    async def delete_photo(self, frame_id, photo_id):
        self.deletes.append((frame_id, photo_id))


def load_real_schemas():
    """The two schemas as written, with real voluptuous and ``cv`` stubbed."""
    tree = ast.parse((PKG / "__init__.py").read_text(encoding="utf-8"))
    wanted = {"_FRAME_ID_FIELD", "_ID", "DELETE_PHOTO_SCHEMA", "GET_PHOTOS_SCHEMA"}
    nodes = [n for n in tree.body if (isinstance(n, ast.Assign)
             and any(isinstance(t, ast.Name) and t.id in wanted for t in n.targets))
             or (isinstance(n, ast.FunctionDef) and n.name == "_has_one_photo_id")]
    assert len(nodes) == 5, f"missing schema nodes: {wanted} + _has_one_photo_id"
    def cv_string(value):
        # Home Assistant's cv.string refuses None; a bare str() would turn it into "None".
        if value is None:
            raise vol.Invalid("string value is None")
        return str(value)

    scope = {"vol": vol, "cv": NS(string=cv_string)}
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(PKG / "__init__.py"), "exec"), scope)
    return scope


class GetPhotosTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.scope = load_exact_nodes()

    def get(self, api, data):
        return asyncio.run(self.scope["_get_photos"](api, "f1", data))

    def test_returns_the_feed_as_plain_rows_in_feed_order(self):
        api = FeedAPI({"__START__": page([photo("1111111"), photo("2222222", "clip", "video")])})
        result = self.get(api, {"limit": 25})
        self.assertEqual(result["count"], 2)
        self.assertEqual([p["id"] for p in result["photos"]], ["1111111", "2222222"])
        self.assertEqual(result["photos"][0], {
            "id": "1111111", "caption": "REPRO cache test", "asset_type": "photo",
            "status": "downloaded", "sender_id": "1234567", "created_at": "2026-12-14T16:08:56.283Z",
            "sender_name": None,
        })
        self.assertFalse(result["has_more"])
        # every listed photo's details were read (the caption's only home on the wire)
        self.assertEqual(api.detail_calls, [("f1", "1111111"), ("f1", "2222222")])

    def test_limit_truncates_and_reports_more(self):
        api = FeedAPI({"__START__": page([photo("1"), photo("2"), photo("3")])})
        result = self.get(api, {"limit": 2})
        self.assertEqual([p["id"] for p in result["photos"]], ["1", "2"])
        self.assertTrue(result["has_more"])

    def test_follows_the_next_page_token_until_the_limit(self):
        api = FeedAPI({
            "__START__": page([photo("1"), photo("2")], has_next=True, next_token="t2"),
            "t2": page([photo("3")]),
        })
        result = self.get(api, {"limit": 25})
        self.assertEqual(api.tokens, ["__START__", "t2"])
        self.assertEqual([p["id"] for p in result["photos"]], ["1", "2", "3"])
        self.assertFalse(result["has_more"])

    def test_does_not_fetch_a_further_page_once_the_limit_is_reached(self):
        api = FeedAPI({
            "__START__": page([photo("1"), photo("2")], has_next=True, next_token="t2"),
            "t2": page([photo("3")]),
        })
        result = self.get(api, {"limit": 2})
        self.assertEqual(api.tokens, ["__START__"])
        self.assertTrue(result["has_more"])

    def test_default_limit_is_25(self):
        # No limit at all: the handler's own fallback, not the schema default.
        api = FeedAPI({"__START__": page([photo(str(i)) for i in range(30)])})
        result = self.get(api, {})
        self.assertEqual(result["count"], 25)
        self.assertTrue(result["has_more"])

    def test_a_non_string_page_token_ends_the_listing(self):
        # A malformed feed must end the listing, not raise on `token in set`.
        api = FeedAPI({"__START__": {"data": [photo("1")], "meta": {"has_next": True, "next_page_token": ["x"]}}})
        result = self.get(api, {})
        self.assertEqual(result["count"], 1)
        self.assertEqual(api.tokens, ["__START__"])

    def test_non_list_data_is_an_empty_feed_not_a_crash(self):
        # What a degraded or unexpected payload looks like (and what the
        # authorization test rig's fake API returns).
        api = FeedAPI({"__START__": {"data": {"message_ids": ["fake"]}}})
        self.assertEqual(self.get(api, {"limit": 25}), {"photos": [], "count": 0, "has_more": False})

    def test_skips_items_that_are_not_media(self):
        api = FeedAPI({"__START__": page([
            {"id": "9", "type": "message_status", "attributes": {"id": "9", "body": "hi"}},
            photo("1"),
        ])})
        result = self.get(api, {"limit": 25})
        self.assertEqual([p["id"] for p in result["photos"]], ["1"])

    def test_missing_caption_becomes_none(self):
        # The live feed omits "caption" entirely when a photo has none.
        api = FeedAPI({"__START__": page([photo("1", caption=None)])})
        self.assertIsNone(self.get(api, {"limit": 25})["photos"][0]["caption"])

    def test_limit_on_a_page_boundary_reports_that_more_may_exist(self):
        # The next page may hold no media; has_more is "more may exist".
        api = FeedAPI({"__START__": page([photo("1"), photo("2")], has_next=True, next_token="t2"),
                       "t2": page([])})
        result = self.get(api, {"limit": 2})
        self.assertEqual(result["count"], 2)
        self.assertTrue(result["has_more"])
        self.assertEqual(api.tokens, ["__START__"])

    def test_a_cycling_page_token_ends_the_listing(self):
        api = FeedAPI({"__START__": page([photo("1")], has_next=True, next_token="t2"),
                       "t2": page([photo("2")], has_next=True, next_token="__START__")})
        result = self.get(api, {"limit": 25})
        self.assertEqual(api.tokens, ["__START__", "t2"])
        self.assertEqual([p["id"] for p in result["photos"]], ["1", "2"])
        self.assertFalse(result["has_more"])

    def test_has_next_without_a_token_ends_the_listing(self):
        api = FeedAPI({"__START__": page([photo("1")], has_next=True)})
        result = self.get(api, {"limit": 25})
        self.assertEqual(result["count"], 1)
        self.assertEqual(api.tokens, ["__START__"])

    def test_a_non_dict_response_ends_the_listing(self):
        api = FeedAPI({"__START__": ["not", "a", "feed"]})
        self.assertEqual(self.get(api, {"limit": 25}), {"photos": [], "count": 0, "has_more": False})

    def test_non_dict_items_and_meta_are_skipped_not_crashes(self):
        api = FeedAPI({"__START__": {
            "data": ["str", 42, {"id": "x", "attributes": "oops"}, {"attributes": {"asset_type": "photo"}},
                     photo("1")],
            "meta": "garbage",
        }})
        result = self.get(api, {"limit": 25})
        self.assertEqual([p["id"] for p in result["photos"]], ["1"])
        self.assertFalse(result["has_more"])

    def test_a_feed_that_mints_fresh_tokens_forever_is_capped(self):
        class Endless(FeedAPI):
            async def get_photos(self, frame_id, page_token="__START__"):
                self.tokens.append(page_id := f"p{len(self.tokens)}")
                return page([photo(page_id)], has_next=True, next_token=f"p{len(self.tokens)}")
        api = Endless({})
        result = self.get(api, {"limit": 100})
        self.assertEqual(len(api.tokens), 50)
        self.assertEqual(result["count"], 50)
        self.assertTrue(result["has_more"])


class PhotoSchemasTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.schemas = load_real_schemas()

    def test_get_photos_limit_defaults_to_25_and_is_bounded(self):
        schema = self.schemas["GET_PHOTOS_SCHEMA"]
        self.assertEqual(schema({}), {"limit": 25})
        self.assertEqual(schema({"limit": "7", "frame_id": "f1"}), {"limit": 7, "frame_id": "f1"})
        for bad in (0, -1, 101, "abc"):
            with self.subTest(limit=bad), self.assertRaises(vol.Invalid):
                schema({"limit": bad})

    def test_delete_photo_requires_a_valid_photo_id(self):
        # Same rule as every other path-bound id (see test_path_id_validation).
        schema = self.schemas["DELETE_PHOTO_SCHEMA"]
        self.assertEqual(schema({"photo_id": "1962469057"}), {"photo_id": "1962469057"})
        for bad in ("../lists/42", "..", "1?x=1", "", None):
            with self.subTest(photo_id=bad), self.assertRaises(vol.Invalid):
                schema({"photo_id": bad})
            with self.subTest(message_id=bad), self.assertRaises(vol.Invalid):
                schema({"message_id": bad})

    def test_delete_photo_takes_photo_id_or_the_old_message_id_exactly_one(self):
        # message_id is the wire's word for an upload and the field's old name:
        # still accepted so existing automations keep working, never both or neither.
        schema = self.schemas["DELETE_PHOTO_SCHEMA"]
        self.assertEqual(schema({"message_id": "1234567"}), {"message_id": "1234567"})
        self.assertEqual(schema({"photo_id": "1234567", "frame_id": "f"}), {"photo_id": "1234567", "frame_id": "f"})
        for data in ({}, {"frame_id": "f"}, {"photo_id": "1", "message_id": "1"}):
            with self.subTest(data=data), self.assertRaises(vol.Invalid):
                schema(data)


class DeletePhotoTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.scope = load_exact_nodes()

    def test_deletes_the_photo_on_the_frame(self):
        api = FeedAPI({})
        asyncio.run(self.scope["_delete_photo"](api, "f1", {"photo_id": "1234567"}))
        self.assertEqual(api.deletes, [("f1", "1234567")])

    def test_the_old_message_id_still_deletes_and_warns_once(self):
        api = FeedAPI({})
        self.scope["DEPRECATED_FIELDS_WARNED"].clear()
        with self.assertLogs("offline", level="WARNING") as logs:
            for _ in range(2):
                asyncio.run(self.scope["_delete_photo"](api, "f1", {"message_id": "1234567"}))
        self.assertEqual(api.deletes, [("f1", "1234567"), ("f1", "1234567")])
        self.assertEqual(len(logs.records), 1, [r.getMessage() for r in logs.records])
        self.assertIn("'message_id' is deprecated, use 'photo_id'", logs.records[0].getMessage())
        self.scope["DEPRECATED_FIELDS_WARNED"].clear()

    def test_is_a_write_service_on_the_photos_coordinator(self):
        entries = {name: (key, action) for name, _schema, key, action in self.scope["_WRITE_SERVICES"]}
        key, action = entries[self.scope["SERVICE_DELETE_PHOTO"]]
        self.assertEqual(key, "photos_coordinator")
        self.assertIs(action, self.scope["_delete_photo"])

    def test_both_names_are_registered(self):
        self.assertIn(self.scope["SERVICE_GET_PHOTOS"], self.scope["_ALL_SERVICES"])
        self.assertIn(self.scope["SERVICE_DELETE_PHOTO"], self.scope["_ALL_SERVICES"])
        self.assertEqual(self.scope["SERVICE_GET_PHOTOS"], "get_photos")
        self.assertEqual(self.scope["SERVICE_DELETE_PHOTO"], "delete_photo")





class GetPhotosCaptionTests(unittest.TestCase):
    """Live 2026-12-15: the feed's message rows have NO caption field; the web app reads each
    photo's details (GET /api/frames/{fid}/messages/{id}) for it. Devin confirmed the frame
    displays a caption uploaded through the integration."""

    @classmethod
    def setUpClass(cls):
        cls.scope = load_exact_nodes()

    def get(self, api, data):
        return asyncio.run(self.scope["_get_photos"](api, "f1", data))

    def test_caption_and_sender_are_read_from_each_photos_details(self):
        api = FeedAPI(
            {"__START__": page([photo("1111111", caption=None), photo("2222222", caption=None)])},
            details={"1111111": {"caption": "Sunday brunch", "sender_name": "Grandma"},
                     "2222222": {"caption": "clip", "sender_name": "Devin"}},
        )
        result = self.get(api, {"limit": 25})
        self.assertEqual([(p["caption"], p["sender_name"]) for p in result["photos"]],
                         [("Sunday brunch", "Grandma"), ("clip", "Devin")])
        self.assertEqual(result["count"], 2)

    def test_a_failed_details_read_leaves_that_row_without_a_caption_and_the_rest_intact(self):
        import test_service_authorization as auth
        for error in (auth.SkylightAPIError("down"), auth.SkylightAuthError("expired")):
            api = FeedAPI(
                {"__START__": page([photo("1111111", caption=None), photo("2222222", caption=None)])},
                details={"1111111": {"caption": "ok", "sender_name": "A"}, "2222222": {"caption": "lost", "sender_name": "B"}},
                fail=["2222222"], error=error,
            )
            result = self.get(api, {"limit": 25})
            self.assertEqual(result["count"], 2)
            self.assertEqual(result["photos"][0]["caption"], "ok")
            self.assertIsNone(result["photos"][1]["caption"])
            self.assertIsNone(result["photos"][1]["sender_name"])

    def test_the_feed_caption_is_the_fallback_when_the_details_have_none(self):
        api = FeedAPI({"__START__": page([photo("1111111", caption="from the feed")])}, details={"1111111": {"sender_name": "A"}})
        result = self.get(api, {"limit": 25})
        self.assertEqual(result["photos"][0]["caption"], "from the feed")
        self.assertEqual(result["photos"][0]["sender_name"], "A")

    def test_only_the_listed_photos_are_detailed_not_the_whole_page(self):
        api = FeedAPI({"__START__": page([photo("1111111"), photo("2222222"), photo("3333333")])})
        result = self.get(api, {"limit": 1})
        self.assertEqual(result["count"], 1)
        self.assertEqual(api.detail_calls, [("f1", "1111111")])

    def test_an_auth_failure_stops_the_detail_reads_for_the_remaining_rows(self):
        # review of #71: a dead token must not trigger a refresh attempt per photo
        import test_service_authorization as auth
        api = FeedAPI(
            {"__START__": page([photo("1111111", caption=None), photo("2222222", caption=None), photo("3333333", caption=None)])},
            details={"1111111": {"caption": "ok"}, "2222222": {"caption": "x"}, "3333333": {"caption": "y"}},
            fail=["2222222"], error=auth.SkylightAuthError("expired"),
        )
        result = self.get(api, {"limit": 25})
        self.assertEqual(api.detail_calls, [("f1", "1111111"), ("f1", "2222222")])
        self.assertEqual(result["photos"][0]["caption"], "ok")
        self.assertIsNone(result["photos"][1]["caption"])
        self.assertIsNone(result["photos"][2]["caption"])
        self.assertEqual(result["count"], 3)

    def test_the_detail_reads_stop_once_their_budget_is_spent(self):
        api = FeedAPI({"__START__": page([photo("1111111", caption=None), photo("2222222", caption=None)])},
                      details={"1111111": {"caption": "a"}, "2222222": {"caption": "b"}})
        self.scope["_PHOTOS_DETAIL_BUDGET_SECONDS"] = 0.0
        try:
            result = self.get(api, {"limit": 25})
        finally:
            self.scope["_PHOTOS_DETAIL_BUDGET_SECONDS"] = 30.0
        # a zero budget is spent before the first read: nothing is read, the listing still answers
        self.assertEqual(api.detail_calls, [])
        self.assertEqual(result["count"], 2)
        self.assertIsNone(result["photos"][0]["caption"])
        self.assertIsNone(result["photos"][1]["caption"])

    def test_the_debug_line_names_the_error_class_not_its_text(self):
        import test_service_authorization as auth
        api = FeedAPI({"__START__": page([photo("1111111", caption=None)])}, fail=["1111111"], error=auth.SkylightAPIError("caption text must not leak"))
        with self.assertLogs("offline", level="DEBUG") as logs:
            result = self.get(api, {"limit": 25})
        self.assertEqual(result["count"], 1)
        joined = "\n".join(logs.output)
        self.assertIn("SkylightAPIError", joined)
        self.assertNotIn("must not leak", joined)
        self.assertNotIn("caption text", joined)

    def test_details_are_not_read_at_all_when_nothing_is_listed(self):
        api = FeedAPI({"__START__": page([])})
        self.assertEqual(self.get(api, {"limit": 25})["photos"], [])
        self.assertEqual(api.detail_calls, [])


if __name__ == "__main__":
    unittest.main()
