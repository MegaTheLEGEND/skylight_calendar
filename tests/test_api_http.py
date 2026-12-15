"""HTTP-level tests of the real SkylightAPI client against a local fake server.

The client code in api.py runs unmodified and makes real HTTP requests; only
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
from pathlib import Path

try:
    from aiohttp import ClientSession, web
except ImportError:  # pragma: no cover
    web = None

import test_chore_completion as completion

ROOT = Path(__file__).resolve().parents[1]
PKG_DIR = ROOT / "custom_components/skylight"


def load_api_module():
    """Import const.py and api.py as a package without running __init__.py."""
    name = "_skylight_offline"
    if f"{name}.api" in sys.modules:
        return sys.modules[f"{name}.api"]
    pkg = types.ModuleType(name)
    pkg.__path__ = [str(PKG_DIR)]
    sys.modules[name] = pkg
    for sub in ("const", "api"):
        spec = importlib.util.spec_from_file_location(f"{name}.{sub}", PKG_DIR / f"{sub}.py")
        module = importlib.util.module_from_spec(spec)
        sys.modules[f"{name}.{sub}"] = module
        spec.loader.exec_module(module)
    return sys.modules[f"{name}.api"]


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
        # paging under "meta" (has_next / next_page_token).
        token = request.query.get("page_token")
        log.append((request.method, request.path, request.query, request.headers.get("Authorization")))
        if token == "t2":
            return web.json_response({"data": [photo("3333333", "third")],
                                      "meta": {"has_next": False, "current_page_token": token}})
        return web.json_response({"data": [photo("1111111", "REPRO cache test"), photo("2222222", "clip", "video")],
                                  "meta": {"has_next": True, "next_page_token": "t2",
                                           "current_page_token": "__START__"}})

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
    app.router.add_get("/api/frames/{frame}/messages", messages)
    app.router.add_post("/api/frames/{frame}/lists", create_list)
    app.router.add_put("/api/frames/{frame}/lists/{list}", update_list)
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

    async def test_delete_photo_deletes_the_message_resource(self):
        await self.api.delete_message("f1", "1111111")
        self.assertEqual(self.log[0][:3], ("DELETE", "/api/frames/f1/messages/1111111", None))
        self.assertEqual(self.log[0][3], "Bearer access")

    async def test_delete_tolerates_an_empty_response(self):
        # Like delete_list / delete_chore: no payload is expected back.
        self.assertIsNone(await self.api.delete_message("f1", "gone"))

    async def test_a_traversal_message_id_never_becomes_a_request(self):
        with self.assertRaises(self.mod.SkylightAPIError) as ctx:
            await self.api.delete_message("f1", "../../frames/other/messages/1")
        self.assertIn("not an identifier", str(ctx.exception))
        self.assertEqual(self.log, [])

    async def test_messages_feed_starts_at_the_first_page(self):
        resp = await self.api.get_messages("f1")
        self.assertEqual(self.log[0][:2], ("GET", "/api/frames/f1/messages"))
        self.assertEqual(self.log[0][2], {"page_token": "__START__"})
        self.assertEqual([item["id"] for item in resp["data"]], ["1111111", "2222222"])
        self.assertEqual(resp["meta"]["next_page_token"], "t2")

    async def test_messages_feed_follows_the_page_token(self):
        resp = await self.api.get_messages("f1", "t2")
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


if __name__ == "__main__":
    unittest.main()
