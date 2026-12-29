"""HTTP-level tests of the real SkylightAPI client against a local fake server.

The vendored client (lib/skylight_api) runs unmodified and makes real HTTP requests; only
BASE_URL is pointed at an in-process aiohttp server that records each request
and answers like Skylight does for the chore completion routes, including the
422s from #10 and #18. No credentials or live vendor calls.

Needs aiohttp (installed with Home Assistant); skipped without it.
Run from the repository root: python -m unittest discover -s tests -v
"""
from __future__ import annotations

import importlib.util
import sys
import types
import unittest
import unittest.mock
from pathlib import Path
from typing import ClassVar

try:
    from aiohttp import ClientSession, web
except ImportError:  # pragma: no cover
    web = None

import test_chore_completion as completion

ROOT = Path(__file__).resolve().parents[1]
PKG_DIR = ROOT / "custom_components/skylight"


LIB_DIR = PKG_DIR / "lib"


def load_api_module():
    """The vendored client module (skylight_api.client), imported for real.

    The integration ships the library under lib/ (see lib/VENDORED.md) and its
    tests read the same names the component does. The package imports nothing
    but the standard library and aiohttp — never Home Assistant — so no
    AST shim is needed for it; the shims stay for the HA-dependent modules.
    """
    if str(LIB_DIR) not in sys.path:
        sys.path.insert(0, str(LIB_DIR))
    return importlib.import_module("skylight_api.client")


# Chores the fake frame knows: series id -> how its occurrences are keyed.
TIMED, ALL_DAY, ON_DEMAND = "11111", "22222", "33333"


def fake_skylight(log):
    """Minimal stand-in for the completion and chore routes."""

    async def completions(request):
        chore = request.match_info["chore"]
        body = await request.json()
        log.append((request.method, request.path, body, request.headers.get("Authorization")))
        if not chore.isdigit():
            return web.json_response({"errors": {"id": ["is not a number"]}}, status=422)
        errors = {}
        if chore in (TIMED, ALL_DAY) and not body.get("instance_date"):
            errors["instance_date"] = ["can't be blank"]
        if chore == TIMED and not body.get("instance_time"):
            errors["instance_time"] = ["can't be blank"]
        if chore == ON_DEMAND and "instance_date" in body:
            errors["instance_date"] = ["must be blank"]
        if errors:
            return web.json_response({"errors": errors}, status=422)
        return web.json_response({"data": {"id": chore, "attributes": {"status": body["status"]}}})

    async def update(request):
        body = await request.json()
        log.append((request.method, request.path, body, request.headers.get("Authorization")))
        return web.json_response({"data": {"id": request.match_info["chore"], "attributes": body}})

    async def delete(request):
        log.append((request.method, request.path, None, request.headers.get("Authorization")))
        return web.Response(status=204)

    async def device_action(request):
        # The app's "Sleep now" / wake: POST …/devices/{id}/start_sleep|end_sleep
        # with no body at all (Skylight 2.36.0, updateDeviceSleep). The live
        # response shape is not yet verified, so the "silent" device answers
        # like an endpoint that returns nothing.
        raw = await request.text()
        log.append((request.method, request.path, raw, request.headers.get("Authorization")))
        if request.match_info["device"] == "silent":
            return web.Response(status=204)
        return web.json_response({"data": {"id": request.match_info["device"],
                                           "attributes": {"currently_sleeping": True}}})

    async def message_details(request):
        # One upload's details — the only place a caption lives (web app HAR, 2026-12-15).
        # Shapes by id so the tests can exercise odd-but-200 documents.
        mid = request.match_info["id"]
        log.append((request.method, request.path, None, request.headers.get("Authorization")))
        docs = {
            "1111111": {"data": {"id": "1111111", "type": "message_status", "attributes": {"caption": "Sunday brunch", "sender_name": "Grandma"}}},
            "odd-none": {"data": None},
            "odd-str": {"data": "x"},
            "odd-attrs-str": {"data": {"attributes": "x"}},
            "odd-attrs-none": {"data": {"attributes": None}},
            "odd-empty": {},
        }
        if mid in docs:
            return web.json_response(docs[mid])
        return web.json_response({"error": "not_found"}, status=404)

    async def recipes(request):
        # Row shape as the web app receives it (2026-12-27); one page, no meta.
        log.append((request.method, request.path_qs, None, request.headers.get("Authorization")))
        return web.json_response({
            "data": [{"id": "7654321", "type": "meal_recipe",
                      "attributes": {"summary": "Tomato soup", "description": None},
                      "relationships": {"meal_category": {"data": {"id": "1234567", "type": "meal_category"}}}}],
            "included": [{"id": "1234567", "type": "meal_category", "attributes": {"label": "Dinner"}}],
        })

    async def create_recipe(request):
        # The live reply to a create, wire-verified 2026-12-28: a JSON:API document with a single data object.
        body = await request.json()
        log.append((request.method, request.path_qs, body, request.headers.get("Authorization")))
        if not body["summary"].strip():
            return web.json_response({"errors": {"summary": ["can't be blank"]}}, status=422)
        return web.json_response({"data": {"id": "7654322", "type": "meal_recipe", "attributes": {"summary": body["summary"]}}}, status=201)

    async def delete_message(request):
        # The website's delete for an uploaded photo (captured 2026-12-14):
        # DELETE on the message resource. "gone" answers like an endpoint
        # that returns nothing.
        log.append((request.method, request.path, None, request.headers.get("Authorization")))
        if request.match_info["id"] == "gone":
            return web.Response(status=204)
        return web.json_response({})

    def photo(message_id, caption, asset_type="photo"):
        return {"id": message_id, "type": "message_status",
                "attributes": {"id": message_id, "caption": caption, "asset_type": asset_type,
                               "status": "downloaded", "sender_id": "1234567",
                               "created_at": "2026-12-14T16:08:56.283Z"}}

    async def messages(request):
        # The photo feed, shaped like the live one: items under "data",
        # paging under "meta" (has_next / next_page_token). Validator like a CDN:
        # 304 when If-None-Match matches, so the client's cache path is exercised.
        token = request.query.get("page_token")
        log.append((request.method, request.path, request.query, request.headers.get("If-None-Match")))
        if request.headers.get("If-None-Match") == '"messages-v1"':
            return web.Response(status=304, headers={"ETag": '"messages-v1"'})
        if token == "t2":
            return web.json_response({"data": [photo("3333333", "third")],
                                      "meta": {"has_next": False, "current_page_token": token}},
                                     headers={"ETag": '"messages-v1"'})
        return web.json_response({"data": [photo("1111111", "REPRO cache test"), photo("2222222", "clip", "video")],
                                  "meta": {"has_next": True, "next_page_token": "t2",
                                           "current_page_token": "__START__"}},
                                 headers={"ETag": '"messages-v1"'})

    async def create_list(request):
        # Wire-verified 2026-12-15: lists want a FLAT body. The JSON:API
        # envelope the client used to send reads as blank fields (422), and
        # colour is required — missing or null is refused. So is no body at all.
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001 - not JSON: blank fields
            body = {}
        log.append((request.method, request.path, body, request.headers.get("Authorization")))
        # The server does not unwrap a JSON:API document: it reads blank fields.
        attrs = {} if "data" in body else body
        errors = [f"{field.title()} can't be blank" for field in ("label", "kind", "color") if not attrs.get(field)]
        if not attrs.get("color"):
            errors.append("Color is invalid")
        if errors:
            return web.json_response({"errors": errors}, status=422)
        return web.json_response({"data": {"id": "7001", "type": "list", "attributes": attrs}})

    async def update_list(request):
        # A JSON:API envelope here is accepted and silently ignored: 200, the
        # list unchanged. Only the flat body's attributes come back applied.
        body = await request.json()
        log.append((request.method, request.path, body, request.headers.get("Authorization")))
        attrs = {} if "data" in body else body
        return web.json_response({"data": {"id": request.match_info["list"], "type": "list", "attributes": attrs}})

    app = web.Application()
    app.router.add_put("/api/frames/{frame}/chores/{chore}/completions", completions)
    app.router.add_put("/api/frames/{frame}/chores/{chore}", update)
    app.router.add_delete("/api/frames/{frame}/chores/{chore}", delete)
    app.router.add_post("/api/frames/{frame}/devices/{device}/{action}", device_action)
    app.router.add_delete("/api/frames/{frame}/messages/{id}", delete_message)
    app.router.add_get("/api/frames/{frame}/messages/{id}", message_details)
    app.router.add_get("/api/frames/{frame}/messages", messages)
    app.router.add_post("/api/frames/{frame}/lists", create_list)
    app.router.add_get("/api/frames/{frame}/meals/recipes", recipes)
    app.router.add_post("/api/frames/{frame}/meals/recipes", create_recipe)
    app.router.add_put("/api/frames/{frame}/lists/{list}", update_list)

    async def html(request):
        # A 200 that is not JSON: a captive portal, an HTML maintenance page,
        # a WAF interstitial. Statuses lie; bodies tell. Sends an ETag like a
        # CDN would, so a client that cached before parsing would be caught.
        log.append((request.method, request.path, request.headers.get("If-None-Match"), request.headers.get("Authorization")))
        if request.query.get("charset") == "cp1252":
            # a Windows-1252 smart quote in a page declared utf-8: resp.text() would raise
            status = int(request.query.get("status", "200"))
            return web.Response(body=b"<html>maintenance \x92 page</html>", status=status, content_type="text/html", charset="utf-8", headers={"ETag": "\"portal-v1\""})
        return web.Response(text="<html>maintenance</html>", content_type="text/html", headers={"ETag": "\"portal-v1\""})

    async def not_modified(request):
        # honours If-None-Match like the real CDN: 304 when the validator matches
        log.append((request.method, request.path, dict(request.headers), request.headers.get("Authorization")))
        return web.Response(status=304)

    async def credentials(request):
        log.append((request.method, request.path, None, request.headers.get("Authorization")))
        shape = request.query.get("shape", "ok")
        if shape == "junk":
            # a notice printed before the credentials document: holds live keys
            return web.Response(text='Notice: x{"data": {"credentials": {"access_key_id": "SECRET-KEY"}}}', content_type="text/html")
        if shape == "missing":
            return web.json_response({"data": {"bucket": "b"}})
        if shape == "flat":
            return web.json_response({"credentials": {}})
        if shape == "list":
            return web.json_response([])
        return web.json_response({"data": {"credentials": {"access_key_id": "a", "secret_access_key": "s", "session_token": "t"}, "bucket": "b", "region": "r", "key_prefix": "p/"}})

    async def oauth(request):
        log.append((request.method, request.path, await request.text(), None))
        shape = request.query.get("shape")
        if shape == "list":
            return web.json_response([])
        if shape == "null_refresh":
            return web.json_response({"access_token": "new-access", "refresh_token": None})
        if shape == "error_body":
            # A non-200 reply whose JSON names the error AND carries token-shaped
            # fields. The old client sliced the first 200 chars of it into the
            # exception text, which the config flow logs verbatim.
            return web.json_response(
                {"error": "invalid_grant", "error_description": "refresh token revoked",
                 "access_token": "SECRET-ACCESS", "refresh_token": "SECRET-REFRESH"},
                status=400,
            )
        if shape == "cp1252":
            return web.Response(body=b"<html>sign \x92 in</html>", content_type="text/html", charset="utf-8")
        if shape == "odd_tokens":
            return web.json_response({"access_token": {"a": 1}, "refresh_token": 7})
        if shape in ("junk", "leading", "bom"):
            # A body that holds live tokens yet does not parse: trailing junk,
            # a notice printed BEFORE the json, or a UTF-8 BOM. None of these
            # may ever reach a log line.
            doc = '{"access_token": "SECRET-ACCESS", "refresh_token": "SECRET-REFRESH"}'
            body = {"junk": doc + "<br/>Notice: undefined index",
                    "leading": "Notice: undefined index<br/>" + doc,
                    "bom": "\ufeff" + doc}[shape]
            return web.Response(text=body, content_type="text/html")
        return web.Response(text="<html>sign in</html>", content_type="text/html")

    app.router.add_get("/api/html", html)
    app.router.add_get("/api/frames/{frame}/not_modified", not_modified)
    app.router.add_get("/api/messages/cloud_upload_credentials", credentials)
    app.router.add_post("/oauth/token", oauth)
    return app


@unittest.skipIf(web is None, "aiohttp not installed")
class ApiHttpTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.mod = load_api_module()
        self.log = []
        self.runner = web.AppRunner(fake_skylight(self.log))
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        self._old_base = self.mod.BASE_URL
        self.mod.BASE_URL = f"http://127.0.0.1:{port}"
        self.session = ClientSession()
        self.api = self.mod.SkylightAPI(self.session, "access", "refresh")
        self.split = completion.load_exact_nodes()["split_chore_uid"]

    async def asyncTearDown(self):
        self.mod.BASE_URL = self._old_base
        await self.session.close()
        await self.runner.cleanup()

    async def tick(self, uid, *, done=True):
        """What the todo entity does when a chore is ticked or un-ticked."""
        series, instance_date, instance_time = self.split(uid)
        if done:
            return await self.api.complete_chore(
                "f1", series, "2026-11-11", instance_date, instance_time=instance_time
            )
        return await self.api.uncomplete_chore(
            "f1", series, instance_date, instance_time=instance_time
        )

    async def test_timed_chore_completes_and_uncompletes(self):
        await self.tick(f"{TIMED}-2026-11-11-1400")
        await self.tick(f"{TIMED}-2026-11-11-1400", done=False)
        self.assertEqual(self.log[0][:3], (
            "PUT", f"/api/frames/f1/chores/{TIMED}/completions",
            {"status": "complete", "instance_date": "2026-11-11", "instance_time": "14:00", "completed_on": "2026-11-11"},
        ))
        self.assertEqual(self.log[1][2], {"status": "pending", "instance_date": "2026-11-11", "instance_time": "14:00"})
        self.assertEqual(self.log[0][3], "Bearer access")

    async def test_old_parser_reproduces_issue_18(self):
        """The pre-fix behaviour: whole composite id in the URL, no dates."""
        with self.assertRaises(self.mod.SkylightAPIError) as ctx:
            await self.api.complete_chore("f1", f"{TIMED}-2026-11-11-1400", "2026-11-11", None)
        self.assertIn("422", str(ctx.exception))
        self.assertIn("is not a number", str(ctx.exception))

    async def test_all_day_and_on_demand_chores_unchanged(self):
        await self.tick(f"{ALL_DAY}-2026-11-10")
        await self.tick(ON_DEMAND)
        self.assertEqual(self.log[0][2], {"status": "complete", "instance_date": "2026-11-10", "completed_on": "2026-11-11"})
        self.assertEqual(self.log[1][2], {"status": "complete", "completed_on": "2026-11-11"})

    async def test_update_chore_service_body(self):
        """skylight.update_chore (PR #16) through the real client."""
        scope = completion.load_exact_nodes()
        await scope["_update_chore"](self.api, "f1", {"chore_id": ALL_DAY, "emoji": "🧹", "reward_points": 0})
        self.assertEqual(self.log[0][:3], ("PUT", f"/api/frames/f1/chores/{ALL_DAY}", {"emoji_icon": "🧹", "reward_points": None}))

    async def test_delete_uses_series_id(self):
        await self.api.delete_chore("f1", self.split(f"{TIMED}-2026-11-11-1400").series)
        self.assertEqual(self.log[0][:2], ("DELETE", f"/api/frames/f1/chores/{TIMED}"))

    async def test_a_traversal_id_never_becomes_a_request(self):
        # yarl resolves ".." in a path, so "../chores/1" as a list id used to
        # turn DELETE …/lists/../chores/1 into a delete on the chore route.
        for bad in ("../chores/1", "../../../frames/other/calendar_events/1", "..", "1?x=1"):
            with self.subTest(id=bad), self.assertRaises(self.mod.SkylightAPIError) as ctx:
                await self.api.delete_list("f1", bad)
            self.assertIn("not an identifier", str(ctx.exception))
        self.assertEqual(self.log, [])

    async def test_a_traversal_event_id_never_becomes_a_request(self):
        with self.assertRaises(self.mod.SkylightAPIError):
            await self.api.delete_calendar_event("f1", "../../../frames/other/calendar_events/1")
        self.assertEqual(self.log, [])

    async def test_the_request_boundary_refuses_any_unsafe_path(self):
        # The check that cannot be bypassed by how a caller assembled the
        # string: whatever reaches _request must be /api/ + id-safe segments.
        for bad in ("/api/frames/f1/lists/../chores/1", "/api/frames/f1/lists?x=1",
                    "/api/frames/f1/lists#f", "/api/frames/f1//lists", "/api/frames/f1/lists/",
                    "/api/frames/../../other", "/auth/session", "/api/frames/f1/lists/a.b"):
            with self.subTest(path=bad), self.assertRaises(self.mod.SkylightAPIError) as ctx:
                await self.api._request("DELETE", bad)
            self.assertIn("id-safe segments", str(ctx.exception))
        self.assertEqual(self.log, [])

    async def test_an_id_smuggled_in_through_an_alias_is_still_refused(self):
        # The static guard cannot see aliases; the boundary can. This is the
        # reviewer's end-to-end mutant: the alias hides an id from the AST
        # check, and the request must still never leave.
        lid = "../chores/1"
        path = f"/api/frames/{self.mod._id('f1')}/lists/{lid}"
        with self.assertRaises(self.mod.SkylightAPIError):
            await self.api._request("DELETE", path)
        self.assertEqual(self.log, [])

    async def test_every_real_path_shape_passes_the_boundary(self):
        # The check must not reject any legitimate path the client builds.
        for good in ("/api/frames/f1", "/api/frames/f1/devices", "/api/frames/f1/chores/create_multiple",
                     "/api/frames/f1/meals/recipes/12345-2026-11-11-1400/add_to_grocery_list"):
            with self.subTest(path=good):
                self.assertIsNotNone(self.mod._PATH_RE.fullmatch(good))

    async def test_real_paths_reach_the_server_through_the_boundary(self):
        # Beyond the regex: the boundary itself admits real path shapes. The
        # fake server has no such POST routes, so a 404 or 405 proves the
        # request went out — the boundary would have refused with a different
        # message and no request.
        for good in ("/api/frames/f1/lists", "/api/frames/f1/chores/create_multiple",
                     "/api/frames/f1/meals/recipes/12345-2026-11-11-1400/add_to_grocery_list"):
            with self.subTest(path=good), self.assertRaises(self.mod.SkylightAPIError) as ctx:
                await self.api._request("POST", good)
            self.assertRegex(str(ctx.exception), r"→ 4\d\d:")

    async def test_delete_photo_deletes_the_wire_message_resource(self):
        await self.api.delete_photo("f1", "1111111")
        self.assertEqual(self.log[0][:3], ("DELETE", "/api/frames/f1/messages/1111111", None))
        self.assertEqual(self.log[0][3], "Bearer access")

    async def test_delete_tolerates_an_empty_response(self):
        # Like delete_list / delete_chore: no payload is expected back.
        self.assertIsNone(await self.api.delete_photo("f1", "gone"))

    async def test_a_traversal_photo_id_never_becomes_a_request(self):
        with self.assertRaises(self.mod.SkylightAPIError) as ctx:
            await self.api.delete_photo("f1", "../../frames/other/messages/1")
        self.assertIn("not an identifier", str(ctx.exception))
        self.assertEqual(self.log, [])

    async def test_photos_feed_starts_at_the_first_page(self):
        resp = await self.api.get_photos("f1")
        self.assertEqual(self.log[0][:2], ("GET", "/api/frames/f1/messages"))
        self.assertEqual(self.log[0][2], {"page_token": "__START__"})
        self.assertEqual([item["id"] for item in resp["data"]], ["1111111", "2222222"])
        self.assertEqual(resp["meta"]["next_page_token"], "t2")

    async def test_photos_feed_follows_the_page_token(self):
        resp = await self.api.get_photos("f1", "t2")
        self.assertEqual(self.log[0][2], {"page_token": "t2"})
        self.assertEqual([item["id"] for item in resp["data"]], ["3333333"])
        self.assertFalse(resp["meta"]["has_next"])

    async def test_sleep_now_is_a_bodyless_post_to_start_sleep(self):
        await self.api.set_device_sleeping("f1", "d1", True)
        self.assertEqual(self.log[0][:3], ("POST", "/api/frames/f1/devices/d1/start_sleep", ""))
        self.assertEqual(self.log[0][3], "Bearer access")

    async def test_wake_is_a_bodyless_post_to_end_sleep(self):
        await self.api.set_device_sleeping("f1", "d1", False)
        self.assertEqual(self.log[0][:3], ("POST", "/api/frames/f1/devices/d1/end_sleep", ""))

    async def test_an_empty_response_does_not_raise(self):
        self.assertEqual(await self.api.set_device_sleeping("f1", "silent", True), {})


@unittest.skipIf(web is None, "aiohttp not installed")
class MalformedResponseTests(unittest.IsolatedAsyncioTestCase):
    """A 200 with a non-JSON or mis-shaped body is an API/auth error, never a
    raw traceback (S5). Statuses lie — captive portals, maintenance pages and
    WAF interstitials all answer 200 with HTML."""

    async def asyncSetUp(self):
        self.mod = load_api_module()
        self.log = []
        self.runner = web.AppRunner(fake_skylight(self.log))
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        self._old_base, self._old_oauth = self.mod.BASE_URL, self.mod.OAUTH_URL
        self.mod.BASE_URL = f"http://127.0.0.1:{port}"
        self._fake_oauth = f"http://127.0.0.1:{port}/oauth/token"
        self.mod.OAUTH_URL = self._fake_oauth
        self.session = ClientSession()
        self.api = self.mod.SkylightAPI(self.session, "access", "refresh")

    async def asyncTearDown(self):
        self.mod.BASE_URL, self.mod.OAUTH_URL = self._old_base, self._old_oauth
        await self.session.close()
        await self.runner.cleanup()

    async def test_a_non_json_200_is_an_api_error_naming_the_call(self):
        with self.assertRaises(self.mod.SkylightAPIError) as ctx:
            await self.api._request("GET", "/api/html")
        self.assertIn("GET /api/html", str(ctx.exception))
        self.assertIn("non-JSON", str(ctx.exception))
        self.assertIn("an HTML page", str(ctx.exception))
        self.assertNotIn("<html>", str(ctx.exception))  # described, never echoed

    async def test_a_non_json_200_is_never_cached_for_a_later_304(self):
        with self.assertRaises(self.mod.SkylightAPIError):
            await self.api._request("GET", "/api/html", cacheable=True)
        self.assertEqual(self.api._etags, {})
        # and the next request is unconditional: no validator was kept
        with self.assertRaises(self.mod.SkylightAPIError):
            await self.api._request("GET", "/api/html", cacheable=True)
        self.assertEqual([e[2] for e in self.log if e[1] == "/api/html"], [None, None])

    async def test_a_304_serving_a_cached_body_still_parses(self):
        # Sanity for the cache path: a good body is cached and replayed on 304.
        first = await self.api._request("GET", "/api/frames/f1/messages", cacheable=True)
        self.assertTrue(self.api._etags)
        again = await self.api._request("GET", "/api/frames/f1/messages", cacheable=True)
        self.assertEqual([i["id"] for i in again["data"]], [i["id"] for i in first["data"]])
        # the second request was conditional and the server answered 304 — the
        # replay came from the cache, not from a fresh 200
        validators = [e[3] for e in self.log if e[1] == "/api/frames/f1/messages"]
        self.assertEqual(validators, [None, '"messages-v1"'])

    async def test_mis_shaped_upload_credentials_are_an_api_error(self):
        for shape in ("missing", "flat", "list"):
            with self.subTest(shape=shape):
                # the fake reads the shape from the query; route the request through it
                async def shaped(_shape=shape):
                    return await self.api._request("GET", "/api/messages/cloud_upload_credentials", params={"shape": _shape})
                with unittest.mock.patch.object(self.api, "get_cloud_upload_credentials", shaped), self.assertRaises(self.mod.SkylightAPIError) as ctx:
                    await self.api.upload_media(["f1"], b"bytes", "jpg", "image/jpeg")
                self.assertIn("cloud_upload_credentials", str(ctx.exception))
                self.assertIn("malformed", str(ctx.exception))

    async def test_a_non_json_oauth_refresh_is_an_auth_error(self):
        with self.assertRaises(self.mod.SkylightAuthError) as ctx:
            await self.api._refresh_access_token()
        self.assertIn("non-JSON", str(ctx.exception))

    async def test_bytes_outside_the_declared_charset_are_still_only_an_api_error(self):
        # A portal page with one Windows-1252 byte declared as utf-8: resp.text()
        # itself used to raise UnicodeDecodeError before any handling ran.
        with self.assertRaises(self.mod.SkylightAPIError) as ctx:
            await self.api._request("GET", "/api/html", params={"charset": "cp1252"})
        self.assertIn("an HTML page", str(ctx.exception))
        self.mod.OAUTH_URL = self._fake_oauth + "?shape=cp1252"
        with self.assertRaises(self.mod.SkylightAuthError) as ctx2:
            await self.api._refresh_access_token()
        self.assertIn("non-JSON", str(ctx2.exception))
        with self.assertRaises(self.mod.SkylightAuthError) as ctx3:
            await self.mod.exchange_authorization_code(self.session, "code", "fp")
        self.assertIn("Code exchange", str(ctx3.exception))
        # …and the error-status branch reads the body the same way
        with self.assertRaises(self.mod.SkylightAPIError) as ctx5:
            await self.api._request("GET", "/api/html", params={"charset": "cp1252", "status": "503"})
        self.assertIn("→ 503:", str(ctx5.exception))

    async def test_an_undecodable_s3_error_body_is_an_api_error(self):
        # The S3 PUT's non-200 branch reads the body too; a response whose
        # text() raises unless errors="replace" is passed must still map.
        class FakeResponse:
            status = 403
            headers: ClassVar[dict] = {}

            async def text(self, encoding=None, errors="strict"):
                if errors != "replace":
                    raise UnicodeDecodeError("utf-8", b"\x92", 0, 1, "invalid start byte")
                return "<html>\ufffd AccessDenied</html>"

        class FakePut:
            async def __aenter__(self):
                return FakeResponse()

            async def __aexit__(self, *exc):
                return False

        def fake_put(*args, **kwargs):  # session.put returns a context manager, not a coroutine
            return FakePut()

        async def ok_creds():
            return await self.api._request("GET", "/api/messages/cloud_upload_credentials")

        with (
            unittest.mock.patch.object(self.api._session, "put", fake_put),
            unittest.mock.patch.object(self.api, "get_cloud_upload_credentials", ok_creds),
            self.assertRaises(self.mod.SkylightAPIError) as ctx,
        ):
            await self.api.upload_media(["f1"], b"bytes", "jpg", "image/jpeg")
        self.assertIn("S3 upload failed 403", str(ctx.exception))

    async def test_non_string_tokens_are_an_auth_error_not_a_stored_header(self):
        self.mod.OAUTH_URL = self._fake_oauth + "?shape=odd_tokens"
        with self.assertRaises(self.mod.SkylightAuthError) as ctx:
            await self.api._refresh_access_token()
        self.assertIn("no access_token", str(ctx.exception))
        self.assertEqual(self.api._access_token, "access")  # unchanged
        with self.assertRaises(self.mod.SkylightAuthError) as ctx2:
            await self.mod.exchange_authorization_code(self.session, "code", "fp")
        self.assertIn("missing tokens", str(ctx2.exception))

    async def test_a_json_list_from_oauth_is_an_auth_error(self):
        self.mod.OAUTH_URL = self._fake_oauth + "?shape=list"
        with self.assertRaises(self.mod.SkylightAuthError) as ctx:
            await self.api._refresh_access_token()
        self.assertIn("OAuth refresh", str(ctx.exception))

    async def test_an_oauth_error_never_echoes_a_token(self):
        # Token JSON that does not parse — trailing junk, a notice printed
        # BEFORE it, or a BOM — holds live tokens; the error must describe
        # the body, never print it, on every OAuth path.
        for shape in ("junk", "leading", "bom"):
            with self.subTest(shape=shape):
                self.mod.OAUTH_URL = self._fake_oauth + f"?shape={shape}"
                with self.assertRaises(self.mod.SkylightAuthError) as ctx:
                    await self.api._refresh_access_token()
                self.assertIn("non-JSON", str(ctx.exception))
                self.assertNotIn("SECRET", str(ctx.exception))
                self.assertNotIn("access_token", str(ctx.exception))
                with self.assertRaises(self.mod.SkylightAuthError) as ctx2:
                    await self.mod.exchange_authorization_code(self.session, "code", "fp")
                self.assertIn("Code exchange", str(ctx2.exception))
                self.assertNotIn("SECRET", str(ctx2.exception))
        self.mod.OAUTH_URL = self._old_oauth

    async def test_a_non_200_oauth_error_never_echoes_its_body(self):
        # The one path the junk/leading/bom shapes never reached: an OAuth error
        # reply. The status is named — the log must still tell a revoked token
        # from an outage — but the body, with its token-shaped fields, is not.
        self.mod.OAUTH_URL = self._fake_oauth + "?shape=error_body"
        try:
            with self.assertRaises(self.mod.SkylightAuthError) as ctx:
                await self.api._refresh_access_token()
            with self.assertRaises(self.mod.SkylightAuthError) as ctx2:
                await self.mod.exchange_refresh_token(self.session, "refresh", "fp")
            with self.assertRaises(self.mod.SkylightAuthError) as ctx3:
                await self.mod.exchange_authorization_code(self.session, "code", "fp")
        finally:
            self.mod.OAUTH_URL = self._old_oauth
        for err in (ctx.exception, ctx2.exception, ctx3.exception):
            self.assertIn("400", str(err))
            self.assertNotIn("SECRET", str(err))
            self.assertNotIn("invalid_grant", str(err))
            self.assertNotIn("refresh token revoked", str(err))

    async def test_a_credentials_body_with_leading_junk_is_not_echoed_either(self):
        # Served by the fake as text/html through the real request path.
        async def shaped():
            return await self.api._request("GET", "/api/messages/cloud_upload_credentials", params={"shape": "junk"})
        with unittest.mock.patch.object(self.api, "get_cloud_upload_credentials", shaped), self.assertRaises(self.mod.SkylightAPIError) as ctx:
            await self.api.upload_media(["f1"], b"bytes", "jpg", "image/jpeg")
        self.assertIn("cloud_upload_credentials", str(ctx.exception))
        self.assertIn("non-JSON", str(ctx.exception))
        self.assertNotIn("SECRET", str(ctx.exception))
        self.assertNotIn("access_key_id", str(ctx.exception))

    async def test_the_code_exchange_surfaces_an_html_page_as_an_auth_error(self):
        # The config flow lands here after a re-auth prompt; it must not traceback.
        for shape in (None, "list"):
            with self.subTest(shape=shape):
                self.mod.OAUTH_URL = self._fake_oauth + (f"?shape={shape}" if shape else "")
                with self.assertRaises(self.mod.SkylightAuthError) as ctx:
                    await self.mod.exchange_authorization_code(self.session, "code", "fp")
                self.assertIn("Code exchange", str(ctx.exception))
        self.mod.OAUTH_URL = self._old_oauth

    async def test_a_present_but_null_refresh_token_keeps_the_old_one(self):
        # Served by the fake for real, through the parser it guards.
        self.mod.OAUTH_URL = self._fake_oauth + "?shape=null_refresh"
        seen = []

        async def persist(access, refresh, fingerprint):
            seen.append((access, refresh))

        self.api._token_update_cb = persist
        await self.api._refresh_access_token()
        self.assertEqual(self.api._access_token, "new-access")
        self.assertEqual(self.api._refresh_token, "refresh")
        self.assertEqual(seen, [("new-access", "refresh")])

    async def test_a_credentials_field_of_the_wrong_type_is_an_api_error(self):
        async def shaped():
            return {"data": {"credentials": {"access_key_id": "a", "secret_access_key": "s", "session_token": "t"}, "bucket": "b", "region": "r", "key_prefix": None}}
        with unittest.mock.patch.object(self.api, "get_cloud_upload_credentials", shaped), self.assertRaises(self.mod.SkylightAPIError) as ctx:
            await self.api.upload_media(["f1"], b"bytes", "jpg", "image/jpeg")
        self.assertIn("malformed", str(ctx.exception))

    async def test_a_collection_200_of_the_wrong_shape_is_an_api_error(self):
        calls = {
            "/api/frames": self.api.get_frames,
            "/api/frames/f1/devices": lambda: self.api.get_devices("f1"),
            "/api/frames/f1/devices/d1/alarms": lambda: self.api.get_alarms("f1", "d1"),
        }
        for path, call in calls.items():
            with self.subTest(path=path):
                async def list_body(method, p, **kw):
                    return []
                orig = self.api._request
                self.api._request = list_body  # type: ignore[method-assign]
                try:
                    with self.assertRaises(self.mod.SkylightAPIError) as ctx:
                        await call()
                    self.assertIn("unexpected shape", str(ctx.exception))
                finally:
                    self.api._request = orig

    async def test_rows_that_are_not_objects_are_dropped_not_tracebacks(self):
        calls = {
            self.api.get_frames: "/api/frames",
            (lambda: self.api.get_devices("f1")): "/api/frames/f1/devices",
            (lambda: self.api.get_alarms("f1", "d1")): "/api/frames/f1/devices/d1/alarms",
        }
        for call, path in calls.items():
            with self.subTest(path=path):
                async def odd_rows(method, p, **kw):
                    return {"data": ["x", 42, None, {"id": "ok", "attributes": "bright"}, {"id": "ok2", "attributes": ["a"]}]}
                orig = self.api._request
                self.api._request = odd_rows  # type: ignore[method-assign]
                try:
                    rows = await call()
                finally:
                    self.api._request = orig
                self.assertEqual([r["id"] for r in rows], ["ok", "ok2"])
                if "attributes" in rows[0]:  # get_frames rows are {id, name}
                    self.assertTrue(all(r["attributes"] == {} for r in rows))

    async def test_a_bracketed_bucket_is_an_api_error_not_a_signer_traceback(self):
        async def shaped():
            return {"data": {"credentials": {"access_key_id": "a", "secret_access_key": "s", "session_token": "t"}, "bucket": "a[b", "region": "r", "key_prefix": "p"}}
        with unittest.mock.patch.object(self.api, "get_cloud_upload_credentials", shaped), self.assertRaises(self.mod.SkylightAPIError) as ctx:
            await self.api.upload_media(["f1"], b"bytes", "jpg", "image/jpeg")
        self.assertIn("malformed", str(ctx.exception))




class GetMessageHttpTests(unittest.IsolatedAsyncioTestCase):
    """api.get_message: the path goes through _id(), a 200 without a data/attributes
    object is an API error, a non-2xx passes through as one."""

    async def asyncSetUp(self):
        self.mod = load_api_module()
        self.log = []
        self.runner = web.AppRunner(fake_skylight(self.log))
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        self._old_base = self.mod.BASE_URL
        self.mod.BASE_URL = f"http://127.0.0.1:{port}"
        self.session = ClientSession()
        self.api = self.mod.SkylightAPI(self.session, "access", "refresh")

    async def asyncTearDown(self):
        self.mod.BASE_URL = self._old_base
        await self.session.close()
        await self.runner.cleanup()

    async def test_returns_the_rows_attributes_and_builds_the_path_through_the_id_guard(self):
        attrs = await self.api.get_photo("f1", "1111111")
        self.assertEqual(attrs, {"caption": "Sunday brunch", "sender_name": "Grandma"})
        self.assertEqual([e[:2] for e in self.log if e[1].endswith("/messages/1111111")], [("GET", "/api/frames/f1/messages/1111111")])

    async def test_an_unsafe_photo_id_is_refused_before_any_request(self):
        for bad in ("../frames/other/messages/1", "..", "1?x=1"):
            with self.subTest(id=bad), self.assertRaises(self.mod.SkylightAPIError) as ctx:
                await self.api.get_photo("f1", bad)
            self.assertIn("not an identifier", str(ctx.exception))
        self.assertEqual(self.log, [])

    async def test_a_200_without_an_attributes_object_is_an_api_error(self):
        for mid in ("odd-none", "odd-str", "odd-attrs-str", "odd-attrs-none", "odd-empty"):
            with self.subTest(id=mid), self.assertRaises(self.mod.SkylightAPIError) as ctx:
                await self.api.get_photo("f1", mid)
            self.assertIn("unexpected shape", str(ctx.exception))
            self.assertNotIn("x", str(ctx.exception).split("shape")[-1])  # described, never echoed

    async def test_a_404_is_an_api_error_naming_the_status(self):
        with self.assertRaises(self.mod.SkylightAPIError) as ctx:
            await self.api.get_photo("f1", "9999999")
        self.assertIn("404", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
