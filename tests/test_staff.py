"""Employee login, privacy and credential lifecycle without using any live tenant or secrets."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from admin import access
from admin import company
from admin import dingtalk
from admin import settings
from admin import staff
from test_company import call, office_at
from test_stack import live

ORIGIN = "https://staff.example.invalid"


class Provider:
    origin = ORIGIN
    corp = "example"

    def authorize(self, state):
        return self.origin + "/staff/callback?authCode=test&state=" + state

    def exchange(self, code):
        if code == "outsider":
            raise dingtalk.Denied
        return "union-"+code, code, "员工 "+code


class Staff(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        tmp = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.db = office_at(tmp)
        self.port = stack.enter_context(live(staff.server(self.db, Provider(), 0))).server_port
        stack.enter_context(patch.object(access, "FILE", tmp/"access.json"))
        stack.enter_context(patch.object(settings, "LIVE", tmp/"live.json"))

    def begin(self):
        code, _, hdr = call(self.port, "/staff/login")
        self.assertEqual(code, 303)
        for flag in ("Secure", "HttpOnly", "SameSite=Lax"):
            self.assertIn(flag, hdr["Set-Cookie"])
        return hdr["Location"].removeprefix(ORIGIN), {"Cookie": hdr["Set-Cookie"].split(";")[0]}

    def login(self):
        callback, headers = self.begin()
        code, _, hdr = call(self.port, callback, headers=headers)
        self.assertEqual((code, hdr["Location"]), (303, "/staff/"))
        headers["Cookie"] = hdr.get_all("Set-Cookie")[-1].split(";")[0]
        status, body, hdr = call(self.port, "/staff/me", headers=headers)
        self.assertEqual(status, 200)
        self.assertEqual(hdr["Cache-Control"], "no-store")
        headers.update({"Origin": ORIGIN, "X-CSRF": json.loads(body)["csrf"]})
        return headers

    def test_one_time_browser_bound_state_and_foreign_member(self):
        self.assertEqual(call(self.port, "/staff/me")[0], 401)
        callback, headers = self.begin()
        self.assertTrue(call(self.port, callback)[2]["Location"].endswith("error=state"))
        _, _, hdr = call(self.port, callback.replace("authCode=test", "code=outsider"), headers=headers)
        self.assertTrue(hdr["Location"].endswith("error=member"))
        self.assertTrue(call(self.port, callback, headers=headers)[2]["Location"].endswith("error=state"))
        self.assertFalse(self.db.directory({}))
        self.assertIsNone(call(self.port, "/staff/login")[2].get("Access-Control-Allow-Origin"))

    def test_personal_report_isolation_claim_csrf_and_logout(self):
        other = self.db.login("example", "foreign", "b", "SecretTeam")
        self.db.record(other, 200, False, (88888, 12, 0))
        headers = self.login()
        self.assertEqual(call(self.port, "/api/company", headers=headers)[0], 404)
        self.assertEqual(call(self.port, "/staff/me?account="+other, headers=headers)[0], 400)
        for invalid in ({"X-CSRF": "no"}, {"Origin": "https://untrusted.invalid"}):
            self.assertEqual(call(self.port, "/staff/claim", data={"previous": ""}, headers=headers | invalid)[0], 403)
        self.assertEqual(call(self.port, "/staff/claim", data=dict(previous="", account=other), headers=headers)[0], 400)
        code, body, _ = call(self.port, "/staff/claim", data={"previous": ""}, headers=headers)
        self.assertEqual(code, 200)
        key = json.loads(body)["key"]
        who = self.db.authenticate(key)
        self.assertTrue(who and who != other)
        self.db.record(who, 200, False, (42, 5, 31))
        self.assertEqual(call(self.port, "/staff/claim", data={"previous": ""}, headers=headers)[0], 409)
        for period in ("day", "week", "month"):
            code, raw, _ = call(self.port, "/staff/me?period="+period, headers=headers)
            self.assertEqual(code, 200)
            self.assertEqual(json.loads(raw)["me"]["usage"]["input"], 42)
            for private in (key, other, "SecretTeam", "88888", "union-test"):
                self.assertNotIn(private, raw.decode())
        self.assertEqual(call(self.port, "/staff/logout", data={}, headers=headers)[0], 200)
        self.assertEqual(call(self.port, "/staff/me", headers=headers)[0], 401)

    def test_callback_inactive_revokes_key_and_old_session_even_after_return(self):
        headers = self.login()
        key = json.loads(call(self.port, "/staff/claim", data={"previous": ""}, headers=headers)[1])["key"]
        who = self.db.authenticate(key)
        provider = dingtalk.DingTalk(dict(origin=ORIGIN, clientId="app", clientSecret="test", corpId="example"))
        with patch.object(Provider, "exchange", side_effect=provider.exchange):
            callback, cookies = self.begin()
            with patch("admin.dingtalk.request", side_effect=TimeoutError):
                self.assertIn("error=login", call(self.port, callback, headers=cookies)[2]["Location"])
            self.assertEqual(self.db.authenticate(key), who)
            callback, cookies = self.begin()
            replies = [dict(accessToken="user"), dict(unionId="union-test"),
                       dict(accessToken="app", expireIn=7200), dict(userid="test", contact_type=0),
                       dict(active=False, name="staff", userid="test", unionid="union-test")]
            with patch("admin.dingtalk.request", side_effect=replies):
                self.assertIn("error=member", call(self.port, callback, headers=cookies)[2]["Location"])
        self.assertIsNone(self.db.authenticate(key))
        self.login()
        self.assertEqual(call(self.port, "/staff/claim", data={"previous": ""}, headers=headers)[0], 409)
        self.assertEqual(call(self.port, "/staff/me", headers=headers)[0], 401)
        self.assertIsNone(self.db.authenticate(key))

    def test_confirmed_absent_directory_user_is_scoped_to_verified_union(self):
        provider = dingtalk.DingTalk(dict(origin=ORIGIN, clientId="app", clientSecret="test", corpId="example"))
        other = self.db.login("example", "different", "other", "other")
        other_key = self.db.claim(other, "")
        headers = self.login()
        key = json.loads(call(self.port, "/staff/claim", data={"previous": ""}, headers=headers)[1])["key"]
        callback, cookies = self.begin()
        with (patch.object(Provider, "exchange", side_effect=provider.exchange),
              patch("admin.dingtalk.request", side_effect=[dict(accessToken="user"), dict(unionId="union-test"),
                                                          dict(accessToken="app", expireIn=7200), dingtalk.Denied()])):
            self.assertIn("error=member", call(self.port, callback, headers=cookies)[2]["Location"])
        self.assertIsNone(self.db.authenticate(key))
        self.assertEqual(self.db.authenticate(other_key), other)

    def test_stale_or_unrelated_denial_does_not_revoke_newer_login(self):
        started = time.time_ns()
        who = self.db.login("example", "union-test", "test", "staff")
        key = self.db.claim(who, "")
        self.db.deactivate("example", "union-test", "test", started)
        self.db.deactivate("example", "union-test", "other", time.time_ns())
        self.assertEqual(self.db.authenticate(key), who)

    def test_simultaneous_claim(self):
        headers = self.login()
        with ThreadPoolExecutor(2) as pool:
            codes = list(pool.map(lambda _: call(self.port, "/staff/claim", data={"previous": ""}, headers=headers)[0],
                                  range(2)))
        self.assertEqual(sorted(codes), [200, 409])

    def test_membership_expiry_refresh_and_revocation(self):
        headers = self.login()
        key = json.loads(call(self.port, "/staff/claim", data={"previous": ""}, headers=headers)[1])["key"]
        who = self.db.authenticate(key)
        with company.database(self.db.staff, write=True) as cx:
            cx.execute("UPDATE accounts SET checked=?", (int(time.time())-company.STALE,))
        self.assertIsNone(self.db.authenticate(key))
        provider = Provider()
        provider.member = lambda uid: ("union-"+uid, "Renewed")
        staff.refresh(self.db, provider)
        self.assertEqual(self.db.authenticate(key), who)
        with company.database(self.db.staff, write=True) as cx:
            cx.execute("UPDATE accounts SET checked=1")
        provider.member = lambda uid: ("mismatch", "Other")
        staff.refresh(self.db, provider)
        self.assertEqual(call(self.port, "/staff/me", headers=headers)[0], 401)
        self.assertIsNone(self.db.authenticate(key))
        self.login()
        self.assertIsNone(self.db.authenticate(key))


class DingTalk(unittest.TestCase):
    def test_server_side_lookup_and_member_checks(self):
        cfg = dict(origin=ORIGIN, clientId="example", clientSecret="example", corpId="corp")
        with self.assertRaises(ValueError):
            dingtalk.DingTalk(cfg | dict(origin="http://localhost"))
        for field, expected in (({}, None), ({"active": False}, dingtalk.Denied),
                                ({"unionid": "other"}, dingtalk.Denied), ({"active": None}, ValueError)):
            provider = dingtalk.DingTalk(cfg)
            url = urlsplit(provider.authorize("state"))
            self.assertEqual(url.hostname, "login.dingtalk.com")
            self.assertEqual(parse_qs(url.query)["redirect_uri"], [ORIGIN+"/staff/callback"])
            results = [dict(accessToken="user"), dict(unionId="union"), dict(accessToken="app", expireIn=7200),
                       dict(userid="member", contact_type=0),
                       dict(active=True, name="staff", userid="member", unionid="union") | field]
            with patch("admin.dingtalk.request", side_effect=results) as send:
                if expected:
                    with self.assertRaises(expected):
                        provider.exchange("code")
                else:
                    self.assertEqual(provider.exchange("code"), ("union", "member", "staff"))
                self.assertEqual(send.call_args_list[1].kwargs, dict(user_token="user"))
                self.assertEqual(send.call_args_list[-1].kwargs, dict(app_token="app"))
                self.assertEqual(send.call_args_list[-1].args, ("/topapi/v2/user/get", {"userid": "member"}))
