"""#68 review round 1 — the tests that kill the surviving mutations and pin the three fixes."""
from __future__ import annotations

import ast
import asyncio
import logging
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace as NS

import test_password_login as pwd
from test_calendar_entity_writes import load_write_path
from test_calendar_live_window import FakeAPI, Rig
from test_calendar_recurrence import (
    CHICAGO,
    CalendarEvent,
    load,
)

PKG = Path(__file__).resolve().parents[1] / "custom_components/skylight"


class RruleFixTests(unittest.TestCase):
    def setUp(self):
        self.scope = load()
        self.parse = self.scope["_parse_rrule"]
        self.occ = lambda *a, **k: list(self.scope["_occurrences"](*a, **k))

    def test_weekly_without_byday_is_the_anchors_weekday(self):
        # RFC 5545: no BYDAY ⇒ the same weekday as DTSTART — not every day
        rule = self.parse("FREQ=WEEKLY")
        anchor = datetime(2027, 1, 18, 8, 30, tzinfo=CHICAGO)  # a Monday
        got = [s for s, _ in self.occ(anchor, anchor + timedelta(minutes=30), rule, datetime(2027, 2, 1, tzinfo=CHICAGO))]
        self.assertEqual([s.strftime("%a %m-%d") for s in got], ["Mon 01-18", "Mon 01-25"])
        every_other = self.parse("FREQ=WEEKLY;INTERVAL=2")
        self.assertEqual([s.strftime("%m-%d") for s, _ in self.occ(anchor, anchor, every_other, datetime(2027, 2, 15, tzinfo=CHICAGO))], ["01-18", "02-01"])

    def test_all_day_series_with_a_utc_datetime_until(self):
        # Outlook writes UNTIL=...T000000Z for all-day events; this used to be a raw TypeError
        rule = self.parse("FREQ=WEEKLY;UNTIL=20270131T000000Z")
        anchor = date(2027, 1, 16)
        got = self.occ(anchor, date(2027, 1, 17), rule, date(2027, 3, 1))
        self.assertEqual([s for s, _ in got], [date(2027, 1, 16), date(2027, 1, 23), date(2027, 1, 30)])
        naive_until = self.parse("FREQ=WEEKLY;UNTIL=20270131T000000")
        self.assertEqual(len(self.occ(anchor, date(2027, 1, 17), naive_until, date(2027, 3, 1))), 3)

    def test_datetime_until_is_inclusive_to_the_second(self):
        anchor = datetime(2027, 1, 18, 8, 30, tzinfo=CHICAGO)  # 14:30Z
        exact = self.parse("FREQ=WEEKLY;UNTIL=20270125T143000Z")  # == the Jan 25 occurrence start
        self.assertEqual([s.day for s, _ in self.occ(anchor, anchor + timedelta(minutes=30), exact, datetime(2027, 3, 1, tzinfo=CHICAGO))], [18, 25])
        just_before = self.parse("FREQ=WEEKLY;UNTIL=20270125T142959Z")
        self.assertEqual([s.day for s, _ in self.occ(anchor, anchor + timedelta(minutes=30), just_before, datetime(2027, 3, 1, tzinfo=CHICAGO))], [18])

    def test_byday_straddling_the_week_start_with_interval_two(self):
        anchor = datetime(2027, 1, 16, 9, 0, tzinfo=CHICAGO)  # a Saturday
        horizon = datetime(2027, 2, 2, tzinfo=CHICAGO)
        wkst_mo = self.parse("FREQ=WEEKLY;WKST=MO;INTERVAL=2;BYDAY=SA,SU")
        # weeks run Mon..Sun from the anchor week (Jan 11): Jan 16+17, then Jan 30+31
        self.assertEqual([s.strftime("%m-%d") for s, _ in self.occ(anchor, anchor, wkst_mo, horizon)], ["01-16", "01-17", "01-30", "01-31"])
        wkst_su = self.parse("FREQ=WEEKLY;WKST=SU;INTERVAL=2;BYDAY=SA,SU")
        # weeks run Sun..Sat from Jan 10: Sat Jan 16 alone (Sun 17 is next week), then Sun Jan 24 + Sat Jan 30
        self.assertEqual([s.strftime("%m-%d") for s, _ in self.occ(anchor, anchor, wkst_su, horizon)], ["01-16", "01-24", "01-30"])

    def test_a_far_future_view_still_shows_a_long_daily_series(self):
        # the 366 cap must be spent on the view, not on the year before it
        anchor = datetime(2027, 1, 1, 8, 0, tzinfo=CHICAGO)
        rule = self.parse("FREQ=DAILY")
        ev = CalendarEvent(start=anchor, end=anchor + timedelta(hours=1), summary="Pills", uid="1", rrule="FREQ=DAILY")
        out = self.scope["_expand_event"](ev, rule, datetime(2028, 1, 20, tzinfo=CHICAGO), datetime(2028, 2, 20, tzinfo=CHICAGO))
        # Jan 20 .. Feb 19: a Feb 20 08:00 start is not inside a view that ends Feb 20 00:00
        self.assertEqual(len(out), 31)
        self.assertEqual(out[0].start.strftime("%Y-%m-%d"), "2028-01-20")

    def test_next_occurrence_far_ahead_of_the_anchor(self):
        anchor = datetime(2027, 1, 1, 8, 0, tzinfo=CHICAGO)
        rule = self.parse("FREQ=DAILY")
        ev = CalendarEvent(start=anchor, end=anchor + timedelta(hours=1), summary="Pills", uid="1", rrule="FREQ=DAILY")
        nxt = self.scope["_next_occurrence"](ev, rule, datetime(2028, 1, 20, 12, 0, tzinfo=CHICAGO))
        self.assertEqual(nxt.start.strftime("%Y-%m-%d"), "2028-01-21")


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

    def load_flow(self, fetch):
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
        }
        exec(compile(ast.fix_missing_locations(ast.Module(body=[future, *nodes], type_ignores=[])), str(PKG / "config_flow.py"), "exec"), scope)
        detached = []
        session = NS(detach=lambda: detached.append(True))
        flow = NS(
            _mfa_session=session, _email="parent@example.com", _ensure_pkce=lambda: "https://ourskylight.com/oauth/authorize",
            _verifier="v", _challenge="c",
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
        async def fetch(session, **kw):
            raise self.mod.SkylightInvalidMfaCode("again")

        flow, detached = self.load_flow(fetch)
        out = await flow.async_step_mfa({"mfa_code": "000000"})
        self.assertEqual(out[0], "FORM")
        self.assertEqual(out[1]["errors"], {"base": "invalid_mfa_code"})
        self.assertEqual(out[1]["step_id"], "mfa")
        self.assertEqual(detached, [])

    async def test_a_login_error_goes_to_the_browser_and_detaches(self):
        async def fetch(session, **kw):
            raise self.mod.SkylightLoginError("expired")

        flow, detached = self.load_flow(fetch)
        self.assertEqual(await flow.async_step_mfa({"mfa_code": "123456"}), "BROWSER")
        self.assertEqual(detached, [True])
        self.assertIsNone(flow._mfa_session)

    async def test_success_finishes_with_the_code_and_detaches(self):
        seen = {}

        async def fetch(session, **kw):
            seen.update(kw)
            return "the-code"

        flow, detached = self.load_flow(fetch)
        self.assertEqual(await flow.async_step_mfa({"mfa_code": " 123456 "}), ("DONE", "the-code"))
        self.assertEqual(seen["mfa_code"], "123456")
        self.assertEqual(seen["password"], "")
        self.assertEqual(seen["email"], "parent@example.com")
        self.assertEqual(detached, [True])
        self.assertIsNone(flow._mfa_session)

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


import fake_skylight_auth as fake_mod

if __name__ == "__main__":
    unittest.main()


class RoundTwoFixTests(unittest.TestCase):
    """Round 2 of the #68 review: the all-day UNTIL zone shift, the view-end slot, the mfa error hand-off."""

    def setUp(self):
        self.scope = load()
        # a faithful as_local: the fix must not depend on which zone the host runs in
        faithful = dict(vars(self.scope["dt_util"]))
        faithful["as_local"] = lambda v: v.astimezone(CHICAGO)
        self.scope["dt_util"] = NS(**faithful)
        self.parse = self.scope["_parse_rrule"]
        self.occ = lambda *a, **k: list(self.scope["_occurrences"](*a, **k))

    def test_an_all_day_utc_until_keeps_its_own_calendar_date_west_of_utc(self):
        # ...T000000Z read in CST is the previous evening: the series must not lose its last day
        daily = self.parse("FREQ=DAILY;UNTIL=20270116T000000Z")
        self.assertEqual([s for s, _ in self.occ(date(2027, 1, 16), date(2027, 1, 17), daily, date(2027, 2, 1))], [date(2027, 1, 16)])
        sundays = self.parse("FREQ=WEEKLY;BYDAY=SU;UNTIL=20270131T000000Z")
        self.assertEqual([s for s, _ in self.occ(date(2027, 1, 17), date(2027, 1, 18), sundays, date(2027, 2, 10))], [date(2027, 1, 17), date(2027, 1, 24), date(2027, 1, 31)])
        naive_form = self.parse("FREQ=WEEKLY;BYDAY=SU;UNTIL=20270131T000000")
        self.assertEqual(len(self.occ(date(2027, 1, 17), date(2027, 1, 18), naive_form, date(2027, 2, 10))), 3)
        bare = self.parse("FREQ=WEEKLY;BYDAY=SU;UNTIL=20270131")
        self.assertEqual(len(self.occ(date(2027, 1, 17), date(2027, 1, 18), bare, date(2027, 2, 10))), 3)

    def test_all_day_until_equal_to_the_anchor_keeps_that_one_day(self):
        rule = self.parse("FREQ=DAILY;UNTIL=20270116T000000Z")
        ev = CalendarEvent(start=date(2027, 1, 16), end=date(2027, 1, 17), summary="One", uid="1", rrule="FREQ=DAILY;UNTIL=20270116T000000Z")
        out = self.scope["_expand_event"](ev, rule, datetime(2027, 1, 1, tzinfo=CHICAGO), datetime(2027, 2, 1, tzinfo=CHICAGO))
        self.assertEqual([e.start for e in out], [date(2027, 1, 16)])

    def test_an_occurrence_starting_exactly_at_the_view_end_is_not_a_slot(self):
        rule = self.parse("FREQ=DAILY")
        ev = CalendarEvent(start=date(2027, 1, 20), end=date(2027, 1, 21), summary="Daily", uid="1", rrule="FREQ=DAILY")
        out = self.scope["_expand_event"](ev, rule, datetime(2027, 1, 20, tzinfo=CHICAGO), datetime(2027, 1, 27, tzinfo=CHICAGO))
        self.assertEqual([e.start for e in out], [date(2027, 1, 20) + timedelta(days=i) for i in range(7)])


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

        async def fetch(session, **kw):
            return "the-code"

        scope["async_fetch_authorization_code"] = fetch
        exec(compile(ast.fix_missing_locations(ast.Module(body=[future, *nodes], type_ignores=[])), str(PKG / "config_flow.py"), "exec"), scope)
        detached = []
        flow = NS(_mfa_session=NS(detach=lambda: detached.append(True)), _email="e", _ensure_pkce=lambda: "https://a")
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
