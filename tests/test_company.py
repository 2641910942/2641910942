"""Enterprise admission, authenticated metering and live policy changes on local listeners."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from datetime import date
import http.client
from http.server import ThreadingHTTPServer
from io import BytesIO
import json
from pathlib import Path
import secrets
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from admin import access
from admin.admission import Admission, Ticket
from admin import client_keys
from admin import company
from admin import gateway
from admin.metering import Meter
from admin import panel
from admin import settings
from test_stack import FakeBackend, live


def office_at(root):
    for name in ("control", "guard", "usage", "identity"):
        (root/name).mkdir(parents=True)
    db = company.Company(root)
    db.initialize()
    db.init_staff()
    db.init_usage()
    return db


def call(port, path, key="", data=None, headers=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=8)
    try:
        hdr = {"Authorization": "Bearer " + key, "Content-Type": "application/json"}
        conn.request("GET" if data is None else "POST", path,
                     None if data is None else json.dumps(data), hdr | (headers or {}))
        r = conn.getresponse()
        body = r.read()
        return r.status, body, r.headers
    finally:
        conn.close()


def wait_for(test):
    stop = time.monotonic()+4
    while not test():
        if time.monotonic() > stop:
            raise AssertionError("condition not met")
        time.sleep(0.01)


class Backend(FakeBackend):
    def do_POST(self):
        doc = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.events.append(doc)
        if doc.get("hold"):
            self.server.release.wait(5)
        reply = dict(choices=[], usage=dict(prompt_tokens=101, completion_tokens=22,
                                            prompt_tokens_details=dict(cached_tokens=80)))
        if not doc.get("stream"):
            self.reply(json.dumps(reply).encode(), "application/json")
        else:
            usage = "data: "+json.dumps(reply)+"\r\n\r\n" if doc["stream_options"]["include_usage"] else ""
            self.reply(('data: {"choices":[{}]}\n\n'+usage+'data: [DONE]\n\n').encode(), "text/event-stream")


class CompanyFlow(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        tmp = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.db = office_at(tmp)
        stack.enter_context(patch.multiple(access, KEY=tmp/"api.key", FILE=tmp/"access.json"))
        stack.enter_context(patch.multiple(settings, DRAIN=tmp/"drain", LIVE=tmp/"live"))
        self.primary, self.admin = secrets.token_hex(32), secrets.token_hex(32)
        access.KEY.write_text(self.primary)
        access.KEY.chmod(0o640)
        node = stack.enter_context(live(ThreadingHTTPServer(("127.0.0.1", 0), Backend)))
        node.model, node.events, node.release = gateway.MODEL, [], threading.Event()
        self.node = node
        self.api = stack.enter_context(live(gateway.server(
            (node.server_port,), self.primary, 0, binding=access.DEFAULT, office=company.Company(tmp))))
        self.console = stack.enter_context(live(panel.server(None, self.admin, 0, office=company.Company(tmp))))
        self.who = self.db.login("corp", "union-a", "a", "员工甲")
        self.token = self.db.claim(self.who, "")
        self.other = self.db.login("corp", "union-b", "b", "员工乙")
        self.second = self.db.claim(self.other, "")

    def chat(self, key=None, **args):
        return call(self.api.server_port, "/v1/chat/completions", key or self.token,
                    dict(model=gateway.MODEL, max_tokens=100, **args))

    def snapshot(self):
        settings.write_json(settings.LIVE, self.api.traffic.snapshot("tp8"))
        status, data, _ = call(self.console.server_port, "/api/company?period=day", self.admin)
        self.assertEqual(status, 200)
        return json.loads(data)

    def change(self, account="", op="save", **changes):
        cfg = company.DEFAULT | changes
        rule = {k: cfg[k] for k in company.PERSONAL} if account else cfg
        payload = dict(op=op, account=account, revision=self.db.policy()["revision"], rule=rule)
        status, data, _ = call(self.console.server_port, "/api/company", self.admin, payload)
        self.assertEqual(status, 200, data)
        self.assertEqual(self.db.policy()["revision"], json.loads(data)["revision"])
        self.assertEqual(call(self.console.server_port, "/api/company", self.admin, payload)[0], 400)

    def row(self, who):
        return next(r for r in self.snapshot()["rows"] if r["account"] == who)

    def test_usage_streams_and_rotation(self):
        self.assertEqual(self.chat()[0], 200)
        self.assertEqual(self.chat(stream=True)[1], b'data: {"choices":[{}]}\n\ndata: [DONE]\n\n')
        self.assertTrue(self.node.events[-1]["stream_options"]["include_usage"])
        self.assertIn(b'"usage"', self.chat(stream=True, stream_options=dict(include_usage=True))[1])
        wait_for(lambda: self.row(self.who)["usage"]["requests"] == 3)
        totals = self.row(self.who)["usage"]
        self.assertEqual((totals["input"], totals["output"], totals["cached"], totals["missing"]), (303, 66, 240, 0))
        self.assertEqual(self.row(self.other)["usage"]["requests"], 0)
        self.assertEqual(self.db.login("corp", "union-a", "a2", "改名"), self.who)
        new = self.db.claim(self.who, client_keys.digest(self.token)[:12])
        self.assertEqual(self.chat()[0], 401)
        self.assertEqual(self.chat(new)[0], 200)
        wait_for(lambda: self.row(self.who)["usage"]["requests"] == 4)
        self.assertNotIn(new, json.dumps(self.snapshot()))
        self.assertNotIn(client_keys.digest(new), json.dumps(self.snapshot()))
        self.assertNotIn(self.token.encode(), self.db.staff.read_bytes())
        self.assertEqual(call(self.console.server_port, "/api/company?period=day", new)[0], 401)

    def test_live_borrowing_limits_and_queue(self):
        self.snapshot()
        self.change(base=1, burst=2, queue=1, rate=2, failures=2)
        self.assertFalse(self.db.report(settings.live_gateway(), "day")["synced"])
        with ThreadPoolExecutor(3) as pool:
            try:
                pending = [pool.submit(self.chat, hold=True) for _ in range(3)]
                wait_for(lambda: self.row(self.who)["live"].get("waiting") == 1)
                self.assertTrue(self.snapshot()["synced"])
                self.assertEqual(self.row(self.who)["live"]["borrowed"], 1)
                self.assertEqual(self.chat()[0], 429)
                self.assertEqual(self.chat()[2]["Retry-After"], "2")
                self.assertEqual(self.chat(self.second)[0], 200)
                self.change(self.who, base=1, burst=3, priority=2)
                wait_for(lambda: self.row(self.who)["live"]["active"] == 3)
                self.change(base=1, burst=3, borrow=False, rate=2, failures=2)
                self.assertFalse(self.row(self.who)["rule"]["borrow"])
                self.assertEqual(self.row(self.who)["live"]["active"], 3)
                self.change(self.who, op="reset")
                self.assertIsNone(self.row(self.who)["custom"])
            finally:
                self.node.release.set()
            self.assertEqual([p.result()[0] for p in pending], [200]*3)
        wait_for(lambda: self.row(self.who)["usage"]["requests"] == 5)
        self.assertEqual(self.row(self.who)["usage"]["rejected"], 2)
        self.assertTrue({"高频", "错误集中", "疑似重试"} <= set(self.row(self.who)["live"]["flags"]))

    def test_64_concurrent_with_four_accounts(self):
        keys = [self.token, self.second]
        for member in ("c", "d"):
            keys.append(self.db.claim(self.db.login("corp", "union-"+member, member, member), ""))
        gate = self.api.traffic.gate
        gate.update(self.node.server_port, dict(total_kv_tokens=32_000_000, free_kv_tokens=32_000_000,
                                               active_requests=0, free_request_slots=64), time.monotonic())
        with ThreadPoolExecutor(64) as pool:
            try:
                jobs = []
                for i in range(64):
                    jobs.append(pool.submit(self.chat, keys[i % 4], stream=True, hold=True))
                    time.sleep(0.005)
                wait_for(lambda: gate.snapshot()["running"] == 64)
                self.assertEqual(gate.snapshot()["waiting"], 0)
                rows = self.snapshot()["rows"]
                self.assertEqual(len(rows), 4)
                for row in rows:
                    self.assertEqual((row["live"]["active"], row["live"]["borrowed"]), (16, 12))
            finally:
                self.node.release.set()
            for job in jobs:
                code, response, _ = job.result()
                self.assertEqual(code, 200)
                self.assertTrue(response.endswith(b"data: [DONE]\n\n"))
        wait_for(lambda: sum(r["usage"]["requests"] for r in self.snapshot()["rows"]) == 64)
        for row in self.snapshot()["rows"]:
            self.assertEqual(row["usage"]["input"], 101*16)
            self.assertEqual(row["usage"]["output"], 22*16)

    def test_broken_policy_fails_closed_without_reusing_last_limit(self):
        self.change(base=2)
        self.assertEqual(self.chat()[0], 200)
        policy = self.db.policy()
        for doc in ([], dict(policy, people=None), dict(policy, people={self.who: {"enabled": 1}})):
            settings.write_json(self.db.path, doc)
            self.assertEqual(self.chat()[0], 503)
            self.assertEqual(self.chat(self.primary)[0], 200)
        settings.write_json(self.db.path, policy)
        self.assertEqual(self.chat()[0], 200)

    def test_legacy_install_requires_review_and_keeps_disabled_accounts(self):
        self.change(self.who, op="disable")
        legacy = dict(self.db.policy())
        legacy.pop("installation")
        settings.write_json(self.db.path, legacy)
        self.db.guard.unlink()
        with company.database(self.db.staff, write=True) as cx:
            cx.execute("DROP TABLE binding")
        with self.assertRaises(ValueError):
            self.db.initialize()
        self.db.initialize(reviewed=True)
        with self.assertRaises(ValueError):
            self.db.init_staff()
        self.db.init_staff(reviewed=True)
        self.db.initialize()
        self.assertIsNone(self.db.authenticate(self.token))
        self.assertEqual(self.db.authenticate(self.second), self.other)

    def test_partial_restore_cannot_authorize_revoked_key(self):
        prior = self.db.path.read_bytes()
        self.change(self.who, op="disable")
        current = self.db.path.read_bytes()
        root = self.db.staff.parents[1]
        self.db.path.unlink()
        cold = company.Company(root)
        with self.assertRaises(ValueError):
            cold.initialize()
        with self.assertRaises(ValueError):
            cold.authenticate(self.token)
        with self.assertRaises(ValueError):
            cold.claim(self.other, client_keys.digest(self.second)[:12])
        self.assertEqual(self.chat()[0], 503)
        self.assertEqual(self.chat(self.primary)[0], 200)
        self.db.path.write_bytes(prior)
        with self.assertRaises(ValueError):
            company.Company(root).authenticate(self.token)
        self.db.path.write_bytes(current)
        self.assertIsNone(cold.authenticate(self.token))
        self.assertEqual(cold.authenticate(self.second), self.other)
        other = office_at(root / "separate")
        other.staff = self.db.staff
        with self.assertRaises(ValueError):
            other.authenticate(self.token)
        self.db.guard.unlink()
        with self.assertRaises(ValueError):
            company.Company(root).initialize(reviewed=True)

    def test_disable_and_revoke(self):
        self.change(self.who, op="disable")
        self.assertEqual(self.chat()[0], 401)
        fp = client_keys.digest(self.token)[:12]
        with self.assertRaises(ValueError):
            self.db.claim(self.who, fp)
        self.change(self.who, op="enable")
        self.assertEqual(self.chat()[0], 401)
        self.assertEqual(self.chat(self.db.claim(self.who, fp))[0], 200)
        self.assertEqual(self.chat(self.second)[0], 200)

    def test_manual_legacy_key_keeps_limits_and_usage(self):
        secret = secrets.token_hex(24)
        legacy = dict(name="old", digest=client_keys.digest(secret), enabled=True, expires=0)
        client_keys.save([legacy])
        who = client_keys.account(legacy)
        self.assertEqual(self.chat(secret)[0], 200)
        wait_for(lambda: self.row(who)["usage"]["requests"] == 1)
        self.change(who, base=2, borrow=False)
        other = secrets.token_hex(24)
        client_keys.save(client_keys.change([legacy], dict(op="rotate", id=legacy["digest"][:12], days=1), other))
        self.assertEqual(self.chat(secret)[0], 401)
        self.assertEqual(self.chat(other)[0], 200)
        wait_for(lambda: self.row(who)["usage"]["requests"] == 2)
        self.assertEqual(self.row(who)["rule"]["base"], 2)

    def test_missing_receipts_and_validation(self):
        self.db.record(self.who, 200, False, None)
        self.db.record(self.who, 502, True, None)
        self.db.record(self.who, 503, False, None)
        self.assertEqual(self.row(self.who)["usage"]["missing"], 2)
        self.assertEqual(self.row(self.who)["usage"]["errors"], 2)
        for changes in (dict(base=True), dict(priority=6), dict(burst=1), dict(fair=1), dict(age=0)):
            with self.assertRaises(ValueError):
                company.validate(company.DEFAULT | changes)
        with self.assertRaises(ValueError):
            self.db.edit(dict(revision="initial", op="disable", account="dd-fake"), {})
        with self.assertRaises(ValueError):
            access.endpoint("http://127.0.0.1:8788/v1")


class Scheduler(unittest.TestCase):
    @staticmethod
    def ticket(name, tokens=10, entered=98):
        return Ticket(False, 10, lambda: False, account=name, entered=entered, ports=(1,), tokens=tokens)

    def test_base_then_borrower_short_and_aging(self):
        gate = Admission((1,), 16, 1, 10, 60, 60)
        gate.policy["defaults"].update(base=1, burst=2)
        gate.running[self.ticket("a")] = 1
        a = self.ticket("a", entered=72)
        b = self.ticket("b", 100000, 95)
        short = self.ticket("b")
        gate.waiting = [a, b, short]
        self.assertEqual(gate._eligible(a, 100), ())
        self.assertEqual(gate._eligible(short, 100), (1,))
        self.assertEqual(gate._eligible(b, 111), (1,))
        gate.waiting = [a]
        self.assertEqual(gate._eligible(a, 111), (1,))
        gate.policy["defaults"]["borrow"] = False
        self.assertEqual(gate._eligible(a, 111), ())

    def test_weighted_turns(self):
        gate = Admission((1,), 1, 1, 12, 5, 5)
        gate.policy["people"]["a"] = dict(rule=dict(priority=2))
        order = []

        def job(name):
            with gate.request(False, 10, lambda: False, name) as ticket:
                gate.acquire(ticket, {"max_tokens": 100}, (1,), lambda _: SimpleNamespace(port=1))
                order.append(name)

        with ThreadPoolExecutor(12) as pool:
            with gate.request(False, 10, lambda: False) as block:
                gate.acquire(block, {"max_tokens": 100}, (1,), lambda _: SimpleNamespace(port=1))
                futures = [pool.submit(job, name) for name in "aaaaaabbbbbb"]
                wait_for(lambda: gate.snapshot()["waiting"] == 12)
            for task in futures:
                task.result()
        self.assertEqual(order[:6].count("a"), 4)
        self.assertEqual(order[:6].count("b"), 2)

    def test_period_and_oversized_lines(self):
        self.assertEqual(company.period_start("week", date(2026, 1, 1)), date(2025, 12, 29))
        self.assertEqual(company.period_start("month", date(2026, 3, 31)), date(2026, 3, 1))
        body = b"data: "+b"x"*(2 << 20)+b"\r\n\r\ndata: [DONE]\n\n"
        self.assertEqual(b"".join(Meter().chunks(BytesIO(body), True)), body)
