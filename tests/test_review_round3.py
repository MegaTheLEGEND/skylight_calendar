"""#68 review round 1 — the tests that kill the surviving mutations and pin the three fixes."""
from __future__ import annotations

import ast
import asyncio
import logging
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace as NS
from zoneinfo import ZoneInfo

import fake_skylight_auth as fake_mod
import test_password_login as pwd
from test_calendar_entity_writes import load_write_path
from test_calendar_live_window import FakeAPI, Rig

PKG = Path(__file__).resolve().parents[1] / "custom_components/skylight"
CHICAGO = ZoneInfo("America/Chicago")


class PartialNaivePatchTests(unittest.TestCase):
    def test_a_lone_naive_side_is_localised_too(self):
        scope = load_write_path()
        scope["dt_util"] = NS(as_local=lambda v: v.replace(tzinfo=CHICAGO) if v.tzinfo is None else v)
        out = scope["_to_skylight_fields"]({"dtstart": datetime(2026, 12, 20, 18, 0)})
        self.assertEqual(out["starts_at"], "2026-12-20T18:00:00-06:00")
        self.assertNotIn("ends_at", out)
        out = scope["_to_skylight_fields"]({"dtend": datetime(2026, 12, 20, 19, 0)})
        self.assertEqual(out["ends_at"], "2026-12-20T19:00:00-06:00")
        self.assertNotIn("starts_at", out)
        self.assertNotIn("all_day", out)


class SourceFlagTests(unittest.TestCase):
    def test_the_flag_reflects_the_source_fetch(self):
        rig = Rig(FakeAPI())
        data = asyncio.run(rig.coordinator._async_update_data())
        self.assertIs(data["source_calendars_ok"], True)
        rig2 = Rig(FakeAPI())
        err = type("Err", (Exception,), {})

        async def broken(frame_id):
            raise err("down")

        rig2.coordinator.api.get_source_calendars = broken
        rig2.scope["SkylightAPIError"] = err
        data2 = asyncio.run(rig2.coordinator._async_update_data())
        self.assertIs(data2["source_calendars_ok"], False)


class MfaConfigFlowBehaviourTests(unittest.IsolatedAsyncioTestCase):
    """Drive the real async_step_mfa with a stubbed sign-in."""

    def setUp(self):
        # one module instance: `except` matches class identity
        self.mod = pwd.load_password_login()

    def load_flow(self, fetch, answer=None):
        mod = self.mod
        tree = ast.parse((PKG / "config_flow.py").read_text(encoding="utf-8"))
        cls = next(c for c in tree.body if isinstance(c, ast.ClassDef) and any(isinstance(m, ast.AsyncFunctionDef) and m.name == "async_step_mfa" for m in c.body))
        nodes = [m for m in cls.body if isinstance(m, ast.AsyncFunctionDef) and m.name in {"async_step_mfa", "_end_mfa_with_browser"}]
        future = ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0)
        scope = {
            "vol": NS(Required=lambda k: ("required", k), UNDEFINED=..., Schema=lambda d: ("schema", d)),
            "TextSelector": lambda cfg: ("text", cfg), "TextSelectorConfig": lambda **kw: kw,
            "CONF_MFA_CODE": "mfa_code", "OAUTH_REDIRECT_URI": "https://ourskylight.com/welcome",
            "aiohttp": NS(ClientError=type("ClientError", (Exception,), {})),
            "_LOGGER": logging.getLogger("offline"), "TimeoutError": TimeoutError,
            "SkylightInvalidMfaCode": mod.SkylightInvalidMfaCode, "SkylightLoginError": mod.SkylightLoginError,
            "SkylightInvalidCredentials": mod.SkylightInvalidCredentials, "SkylightMfaRequired": mod.SkylightMfaRequired,
            "async_fetch_authorization_code": fetch,
            "async_answer_mfa_challenge": answer if answer is not None else fetch,
        }
        exec(compile(ast.fix_missing_locations(ast.Module(body=[future, *nodes], type_ignores=[])), str(PKG / "config_flow.py"), "exec"), scope)
        detached = []
        session = NS(detach=lambda: detached.append(True))
        flow = NS(
            _mfa_session=session, _email="parent@example.com", _ensure_pkce=lambda: "https://ourskylight.com/oauth/authorize",
            _verifier="v", _challenge="c",
            _mfa_challenge=(mod._Form("/auth/mfa_challenge", "post"), "https://ourskylight.com/auth/mfa_challenge/new"),
        )
        flow.async_step_mfa = scope["async_step_mfa"].__get__(flow)
        flow._end_mfa_with_browser = scope["_end_mfa_with_browser"].__get__(flow)
        async def _user(*a, **k):
            return "USER"

        async def _browser(*a, **k):
            return "BROWSER"

        flow.async_step_user = _user
        flow.async_step_browser = _browser

        async def finish(code, errors):
            return ("DONE", code)

        flow._async_finish_with_code = finish
        flow.async_show_form = lambda **kw: ("FORM", kw)
        return flow, detached

    async def test_a_wrong_code_reshows_the_form_with_its_error(self):
        async def answer(session, challenge, code, **kw):
            raise self.mod.SkylightInvalidMfaCode("again")

        flow, detached = self.load_flow(None, answer)
        out = await flow.async_step_mfa({"mfa_code": "000000"})
        self.assertEqual(out[0], "FORM")
        self.assertEqual(out[1]["errors"], {"base": "invalid_mfa_code"})
        self.assertEqual(out[1]["step_id"], "mfa")
        self.assertEqual(detached, [])

    async def test_a_login_error_goes_to_the_browser_and_detaches(self):
        async def answer(session, challenge, code, **kw):
            raise self.mod.SkylightLoginError("expired")

        flow, detached = self.load_flow(None, answer)
        self.assertEqual(await flow.async_step_mfa({"mfa_code": "123456"}), "BROWSER")
        self.assertEqual(detached, [True])
        self.assertIsNone(flow._mfa_session)
        self.assertIsNone(flow._mfa_challenge)

    async def test_without_a_held_challenge_it_restarts_at_the_user_step(self):
        async def answer(session, challenge, code, **kw):
            raise AssertionError("must not be called")

        flow, detached = self.load_flow(None, answer)
        flow._mfa_challenge = None
        self.assertEqual(await flow.async_step_mfa({"mfa_code": "123456"}), "USER")
        # a half-set invariant must not leave a session held
        self.assertEqual(detached, [True])
        self.assertIsNone(flow._mfa_session)

    async def test_success_finishes_with_the_code_and_detaches(self):
        seen = {}
        authorize_calls = []

        async def fetch(*a, **kw):
            authorize_calls.append(kw)
            raise AssertionError("the code step must never re-fetch the authorize URL")

        async def answer(session, challenge, code, **kw):
            seen.update(session=session, challenge=challenge, code=code, **kw)
            return "the-code"

        flow, detached = self.load_flow(fetch, answer)
        held = flow._mfa_challenge
        self.assertEqual(await flow.async_step_mfa({"mfa_code": " 123456 "}), ("DONE", "the-code"))
        # the held challenge is answered as it was shown: same session, same form, same page
        self.assertIs(seen["challenge"], held[0])
        self.assertEqual(seen["page_url"], held[1])
        self.assertEqual(seen["redirect_uri"], "https://ourskylight.com/welcome")
        self.assertEqual(seen["code"], "123456")
        self.assertNotIn("password", seen)
        self.assertNotIn("email", seen)
        self.assertNotIn("authorize_url", seen)
        self.assertEqual(authorize_calls, [])
        self.assertEqual(detached, [True])
        self.assertIsNone(flow._mfa_session)
        self.assertIsNone(flow._mfa_challenge)

    async def test_without_a_pending_session_it_restarts_at_the_user_step(self):
        async def fetch(session, **kw):
            raise AssertionError("must not be called")

        flow, _ = self.load_flow(fetch)
        flow._mfa_session = None
        self.assertEqual(await flow.async_step_mfa({"mfa_code": "123456"}), "USER")


class ChallengeFormChoiceTests(pwd.MfaFlowTests):
    async def test_a_resend_form_first_on_the_page_is_not_the_challenge(self):
        # the fake's challenge page gets a 'resend code' form before the real one
        original = self.fake._mfa_page

        def page(sess, flash=""):
            token = sess["token"]
            resend = f'<form action="/auth/mfa_challenge/resend" method="post"><input type="hidden" name="authenticity_token" value="{token}" /><button type="submit">Resend</button></form>'
            return original(sess, flash).replace("<form ", resend + "<form ", 1)

        self.fake._mfa_page = page
        code = await self.sign_in(mfa_code=fake_mod.MFA_CODE)
        self.assertEqual((await self.exchange(code))[0], 200)
        self.assertNotIn(("POST", "/auth/mfa_challenge/resend"), self.fake.log)
        self.assertIn(("POST", "/auth/mfa_challenge"), self.fake.log)





class MfaFinishErrorHandoffTests(unittest.IsolatedAsyncioTestCase):
    async def test_an_unfinishable_code_hands_the_error_to_the_user_step(self):
        mod = pwd.load_password_login()
        tree = ast.parse((PKG / "config_flow.py").read_text(encoding="utf-8"))
        cls = next(c for c in tree.body if isinstance(c, ast.ClassDef) and any(isinstance(m, ast.AsyncFunctionDef) and m.name == "async_step_mfa" for m in c.body))
        nodes = [m for m in cls.body if isinstance(m, ast.AsyncFunctionDef) and m.name in {"async_step_mfa", "_end_mfa_with_browser"}]
        future = ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0)
        scope = {
            "vol": NS(Required=lambda k: ("required", k), UNDEFINED=..., Schema=lambda d: ("schema", d)),
            "TextSelector": lambda cfg: ("text", cfg), "TextSelectorConfig": lambda **kw: kw,
            "CONF_MFA_CODE": "mfa_code", "OAUTH_REDIRECT_URI": "https://ourskylight.com/welcome",
            "aiohttp": NS(ClientError=type("ClientError", (Exception,), {})), "_LOGGER": logging.getLogger("offline"),
            "TimeoutError": TimeoutError, "SkylightInvalidMfaCode": mod.SkylightInvalidMfaCode,
            "SkylightLoginError": mod.SkylightLoginError, "SkylightInvalidCredentials": mod.SkylightInvalidCredentials,
            "SkylightMfaRequired": mod.SkylightMfaRequired,
        }

        async def fetch(*a, **kw):
            return "the-code"

        scope["async_fetch_authorization_code"] = fetch
        scope["async_answer_mfa_challenge"] = fetch
        exec(compile(ast.fix_missing_locations(ast.Module(body=[future, *nodes], type_ignores=[])), str(PKG / "config_flow.py"), "exec"), scope)
        detached = []
        flow = NS(_mfa_session=NS(detach=lambda: detached.append(True)), _email="e", _ensure_pkce=lambda: "https://a",
                  _mfa_challenge=(mod._Form("/auth/mfa_challenge", "post"), "https://ourskylight.com/auth/mfa_challenge/new"))
        flow.async_step_mfa = scope["async_step_mfa"].__get__(flow)
        flow._end_mfa_with_browser = scope["_end_mfa_with_browser"].__get__(flow)
        handed = {}

        async def user(user_input=None, *, errors=None):
            handed["errors"] = errors
            return "USER"

        flow.async_step_user = user
        flow.async_step_browser = lambda *a, **k: "BROWSER"
        flow.async_show_form = lambda **kw: ("FORM", kw)

        async def finish(code, errors):
            errors["base"] = "cannot_connect"

        flow._async_finish_with_code = finish
        self.assertEqual(await flow.async_step_mfa({"mfa_code": "123456"}), "USER")
        self.assertEqual(handed["errors"], {"base": "cannot_connect"})
        self.assertEqual(detached, [True])
        self.assertIsNone(flow._mfa_session)


if __name__ == "__main__":
    unittest.main()
