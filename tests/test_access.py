"""Exercise real HTTP listeners, auth, SSE, command-line checks and the controller without systemd."""
from contextlib import ExitStack
import http.client
import json
import os
from pathlib import Path
import secrets
import socket
import tempfile
import threading
import unittest
from unittest.mock import patch

from admin import access
from admin import apply_settings as control
from admin import client_keys
from admin import gateway
from admin import panel
from admin import probe
from llm.deepseek1214 import runtime
from admin import settings as s
from test_stack import live, FakeBackend, ThreadingHTTPServer, RAM


def free_base():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return f"http://127.0.0.1:{sock.getsockname()[1]}/v1"


class Safety(unittest.TestCase):
    def test_address_and_secret_policy(self):
        for address in ("http://0.0.0.0:8000/v1", "http://8.8.8.8:8000/v1", "http://172.30.121.1:8000/v1",
                        "http://127.0.0.1:8787/v1", "http://127.0.0.1:30001/v1", "http://127.0.0.1:123/v1",
                        "http://127.0.0.1:8000/v1?key=test", "http://localhost:9000/v1"):
            with self.assertRaises(ValueError):
                access.endpoint(address)
        for alias in ("http://insecure/v1", "https://user@host/v1", "https://host:80000/v1", "https://host/v1?a=b"):
            with self.assertRaises(ValueError):
                access.validate(dict(access.DEFAULT, client=alias))
        for key in ("", "abcd", "x" * 129, "x"*32 + "\n"):
            with self.assertRaises(ValueError):
                access.validate_key(key)
        self.assertEqual(access.endpoint("http://10.20.30.40:8010/v1"), ("10.20.30.40", 8010))
        with patch.object(access.subprocess, "check_output", return_value=b"[]"), self.assertRaises(ValueError):
            access.check_local("http://10.20.30.40:8010/v1")

    def test_live_process_args(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(control.sp, "check_output", return_value="42"):
            proc = Path(tmp)
            main = proc / "42/task/42"
            main.mkdir(parents=True)
            for mode in runtime.PORTS:
                commands = runtime.commands(mode, runtime.plan(mode, ["0,1,2,3", "4,5,6,7"], RAM))
                (main / "children").write_text(" ".join(str(100+i) for i in range(len(commands))))
                for i, cmd in enumerate(commands):
                    child = proc / str(100+i)
                    child.mkdir(exist_ok=True)
                    (child / "cmdline").write_bytes("\0".join(cmd[cmd.index(str(runtime.FLARE)):]).encode())
                control.verify_launch(mode, s.DEFAULT, proc)
                wrong = dict(s.DEFAULT)
                wrong[mode] = dict(wrong[mode], cache=64)
                with self.assertRaises(RuntimeError):
                    control.verify_launch(mode, wrong, proc)


class AccessFlow(unittest.TestCase):
    def setUp(self):
        self.context = ExitStack()
        self.addCleanup(self.context.close)
        self.tmp = tmp = Path(self.context.enter_context(tempfile.TemporaryDirectory()))
        self.context.enter_context(patch.multiple(s, ROOT=tmp, ACTIVE=tmp/"settings.json", LIVE=tmp/"live.json",
                                                  JOB=tmp/"request.json", DRAIN=tmp/"drain", RESULT=tmp/"result.json"))
        self.context.enter_context(patch.multiple(access, KEY=tmp/"api.key", FILE=tmp/"access.json",
                                                  RECEIVER_UID=os.getuid()))
        self.context.enter_context(patch.object(gateway, "KEY", access.KEY))
        self.initial, self.admin = secrets.token_hex(32), secrets.token_hex(32)
        access.KEY.write_text(self.initial)
        access.KEY.chmod(0o640)
        (tmp/"panel.key").write_text(self.admin)
        self.before = dict(access.DEFAULT, base=free_base())
        s.write_json(access.FILE, self.before)
        node = self.context.enter_context(live(ThreadingHTTPServer(("127.0.0.1", 0), FakeBackend)))
        node.model, node.events = runtime.MODEL, []
        self.context.enter_context(patch.dict(runtime.PORTS, tp8=(node.server_port,)))
        self.context.enter_context(patch.object(control, "run", side_effect=self.local_run))
        self.failure = False
        self.allow_engine = False
        self.launch = None
        self.api = None
        self.restarter = ExitStack()
        self.context.callback(self.restarter.close)
        self.activate()
        self.collector = panel.Collector(tmp/"telemetry.db")
        with patch.object(panel, "host", return_value=dict(total=1536, workers=8, free=240)), \
                patch.object(panel, "metrics", return_value={"generated_tokens_total": 80, "prefill_tokens_total": 50}), \
                patch.object(panel, "gpus", return_value=[]):
            self.collector.sample()
        self.console = self.context.enter_context(live(panel.server(self.collector, self.admin, 0))).server_port

    def activate(self):
        cfg, key = access.load(), gateway.read_key(access.KEY)
        host, port = access.check_local(cfg["base"])
        api = self.restarter.enter_context(live(gateway.server(
            runtime.PORTS["tp8"], key, port, host=host, binding=cfg, **gateway.gate_options("tp8", s.load()))))
        self.api = api
        api.traffic.jobs = s.load()["jobs"]
        stop = threading.Event()

        def poll():
            while not stop.wait(0.1):
                s.write_json(s.LIVE, api.traffic.snapshot("tp8"))
        s.write_json(s.LIVE, api.traffic.snapshot("tp8"))
        thread = threading.Thread(target=poll, daemon=True)
        thread.start()
        self.restarter.callback(thread.join)
        self.restarter.callback(stop.set)

    def local_run(self, *args):
        if args[0] == "systemctl":
            if self.allow_engine:
                self.assertEqual(set(args[2:]), {"hf-engine@tp8", "hf-api@tp8"})
                if args[1] == "start":
                    plan = runtime.plan("tp8", ["0,1,2,3", "4,5,6,7"], RAM, s.load())
                    cmd, = runtime.commands("tp8", plan)
                    cmd[cmd.index("--port")+1] = str(runtime.PORTS["tp8"][0])
                    self.launch = cmd[cmd.index(str(runtime.FLARE)):]
            else:
                self.assertEqual(args[2:], ("hf-api@tp8",))
            if args[1] == "stop":
                self.restarter.close()
            else:
                self.activate()
        else:
            self.assertIn("admin.probe", args)
            if self.failure and "--backends-only" in args:
                self.failure = False
                raise RuntimeError("Simulated readiness failure")
            probe.smoke("tp8", gateway.read_key(access.KEY), 0, "--backends-only" in args,
                        maintenance="--maintenance-probe" in args)

    def apply_model_fixture(self):
        """Exercise the real planner and launch verifier with a simulated systemd process tree."""
        proc = self.tmp / "proc"
        main = proc / "42/task/42"
        main.mkdir(parents=True)
        (main / "children").write_text("43")
        (proc / "43").mkdir()
        verify = control.verify_launch

        def inspect(mode, cfg):
            (proc / "43/cmdline").write_bytes("\0".join(self.launch).encode())
            with patch.object(control.sp, "check_output", return_value="42"):
                verify(mode, cfg, proc)

        self.allow_engine = True
        with patch.object(control, "artifact"), patch.object(control, "verify_launch", side_effect=inspect), \
                patch.object(control, "host", return_value=dict(total=1536, workers=8)):
            control.main()
        self.allow_engine = False
        self.assertEqual(s.read_json(s.RESULT)["status"], "ok")

    def submit(self, change=None, secret="", action="access", token=None, old=None, **edit):
        conn = http.client.HTTPConnection("127.0.0.1", self.console, timeout=5)
        try:
            body = {"action": action, "from": "tp8", "before": old or access.snapshot(s.read_json(s.LIVE)),
                    "newKey": secret, "access": change or self.before, **edit}
            conn.request("POST", "/api/access", json.dumps(body), {"Authorization": "Bearer "+(token or self.admin),
                                                                   "Content-Type": "application/json"})
            response = conn.getresponse()
            response.read()
            return response.status
        finally:
            conn.close()

    def test_maintenance_only_admits_local_primary_canary(self):
        client = secrets.token_hex(32)
        self.hot("create", client, name="client", days=1)
        port = self.api.server_port
        with control.paused():
            nonce = s.probe_nonce()
            self.assertTrue(nonce)
            self.assertEqual(s.DRAIN.stat().st_mode & 0o777, 0o640)
            for key, header in ((client, nonce), (self.initial, ""), (self.initial, "wrong")):
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
                try:
                    conn.request("POST", "/v1/chat/completions", json.dumps({"model": runtime.MODEL}),
                                 {"Authorization": "Bearer " + key, "X-HF-Probe": header})
                    self.assertEqual(conn.getresponse().status, 503)
                finally:
                    conn.close()
            probe.smoke("tp8", self.initial, 0, maintenance=True)
        self.assertEqual(s.probe_nonce(), "")

    def test_failed_rebind_and_failed_rollback_leave_private_snapshot(self):
        rotated = secrets.token_hex(32)
        self.assertEqual(self.submit(dict(self.before, base=free_base()), rotated), 202)
        with (patch.object(control, "check", side_effect=[None, RuntimeError(), RuntimeError()]),
              patch.object(control, "start"), patch.object(control, "stop"), patch.object(control, "drain"),
              self.assertRaises(control.RecoveryError)):
            control.main()
        backup = access.KEY.with_name("rollback.json")
        self.assertEqual(backup.stat().st_mode & 0o777, 0o600)
        self.assertEqual(s.read_json(backup)["primary"], self.initial)
        self.assertEqual(s.read_json(backup)["access"], self.before)
        self.assertTrue(s.DRAIN.exists())
        self.assertEqual(s.probe_nonce(), "")
        for file in (s.RESULT, s.LIVE, s.DRAIN, access.FILE):
            self.assertNotIn(self.initial, file.read_text())
            self.assertNotIn(rotated, file.read_text())

    def test_change_then_recover(self):
        old_port = self.api.server_port
        old_identity = access.snapshot(s.read_json(s.LIVE))
        new = dict(base=free_base(), client="https://llm.example.com/v1")
        credential = "sk-hf-"+secrets.token_hex(32)
        self.assertEqual(self.submit(new, credential, token=self.initial), 401)
        self.assertEqual(self.submit(new, self.admin), 400)
        self.assertEqual(self.submit(new, credential), 202)
        self.assertNotIn(credential, s.JOB.read_text())
        self.assertEqual(self.submit(new, credential), 409)
        control.main()
        self.assertEqual(s.read_json(s.RESULT)["status"], "ok")
        self.assertFalse(s.DRAIN.exists() or s.JOB.exists())
        self.assertNotEqual(old_port, self.api.server_port)
        self.assertEqual(self.api.server_port, access.endpoint(new["base"])[1])
        self.assertEqual(probe.get(self.api.server_port, "/v1/models", self.initial)[0], 401)
        self.assertEqual(probe.get(self.api.server_port, "/v1/models", credential)[0], 200)
        self.assertEqual(access.KEY.stat().st_mode & 0o777, 0o640)
        self.assertEqual(self.submit(old=old_identity), 400)
        code, body = probe.get(self.console, "/api/state", self.admin)
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(body)["access"]["client"], new["client"])
        for value in (self.admin, self.initial, credential):
            self.assertNotIn(value.encode(), body)
            for file in [s.LIVE, s.RESULT, access.FILE, self.collector.db]:
                self.assertNotIn(value.encode(), file.read_bytes())
        active = self.api
        self.assertEqual(self.submit(action="test"), 202)
        control.main()
        self.assertIs(self.api, active)
        self.assertEqual(self.submit(dict(new, client="")), 202)
        control.main()
        self.assertIs(self.api, active)
        self.assertEqual(access.load()["client"], "")
        self.failure = True
        self.assertEqual(self.submit(dict(new, base=free_base()), secrets.token_hex(32)), 202)
        control.main()
        self.assertEqual(s.read_json(s.RESULT)["status"], "failed")
        self.assertEqual(access.load()["base"], new["base"])
        self.assertFalse(access.KEY.with_name("rollback.json").exists())
        self.assertEqual(gateway.read_key(access.KEY), credential)
        self.assertEqual(probe.get(self.api.server_port, "/v1/models", credential)[0], 200)
        self.assertFalse(s.DRAIN.exists() or s.JOB.exists())

    def test_refuse_occupied_port_and_reused_worker_secret(self):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            busy = dict(self.before, base=f"http://127.0.0.1:{sock.getsockname()[1]}/v1")
            self.assertEqual(self.submit(busy), 400)
        worker = secrets.token_hex(32)
        (self.tmp/"workers.key").write_text(worker)
        self.assertEqual(self.submit(secret=worker), 202)
        control.main()
        self.assertEqual(s.read_json(s.RESULT)["status"], "failed")
        self.assertEqual(gateway.read_key(access.KEY), self.initial)

    def hot(self, op, secret="", **edit):
        api = self.api
        self.assertEqual(self.submit(action="keys", op=op, secret=secret, **edit), 202)
        if secret:
            self.assertNotIn(secret, s.JOB.read_text())
        with patch.object(control, "run") as run, patch.object(control, "drain") as drain:
            control.main()
        run.assert_not_called()
        drain.assert_not_called()
        self.assertIs(self.api, api)
        self.assertEqual(s.read_json(s.RESULT)["status"], "ok")

    def status(self, secret):
        return probe.get(self.api.server_port, "/v1/models", secret)[0]

    def test_key_control_survives_engine_metric_outage(self):
        token = secrets.token_hex(32)
        uid = client_keys.digest(token)[:12]
        self.hot("create", token, name="test", days=1)
        self.collector.latest.update(online=False, time=0, mode=None)
        self.assertEqual(self.collector.view(300)["accessMode"], "tp8")
        self.assertEqual(self.submit(action="test"), 400)
        self.assertEqual(self.submit(dict(base=free_base(), client="")), 400)
        self.assertEqual(self.submit(action="keys", op="revoke", id=uid, token=token), 401)
        with patch.object(s, "live_gateway", return_value={}):
            self.assertEqual(self.submit(action="keys", op="revoke", id=uid), 400)
        self.assertEqual(self.status(token), 200)
        self.hot("disable", id=uid)
        self.assertEqual(self.status(token), 401)
        self.hot("enable", id=uid)
        self.hot("revoke", id=uid)
        self.assertEqual(self.status(token), 401)

    def test_hot_client_lifecycle_and_primary_rotation(self):
        a, b, c, primary = (secrets.token_hex(32) for _ in range(4))
        aid = client_keys.digest(a)[:12]
        old = access.snapshot(s.live_gateway())
        self.hot("create", a, name="研发", days=7)
        self.assertEqual(self.submit(action="keys", old=old, op="disable", id=aid), 400)
        self.hot("create", b, name="知识库", days=0)
        self.assertEqual([self.status(k) for k in (a, b, self.initial, self.admin, None)], [200, 200, 200, 401, 401])
        self.assertEqual(probe.chat("test", b, port=self.api.server_port)["characters"], 5)
        self.assertEqual(probe.get(self.console, "/api/state", b)[0], 401)
        code, state = probe.get(self.console, "/api/state", self.admin)
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(state)["clients"][0]["id"], aid)
        self.assertEqual(client_keys.path().stat().st_mode & 0o777, 0o640)
        for secret in (a, b):
            self.assertNotIn(secret.encode(), state)
            self.assertNotIn(client_keys.digest(secret).encode(), state)
            for file in (client_keys.path(), s.RESULT, s.LIVE, self.collector.db):
                self.assertNotIn(secret.encode(), file.read_bytes())
        self.api.bridge = True
        self.assertEqual(self.status(a), 401)
        self.api.bridge = False
        self.hot("disable", id=aid)
        self.assertEqual((self.status(a), self.status(b)), (401, 200))
        self.hot("enable", id=aid)
        self.assertEqual(self.status(a), 200)
        self.hot("rotate", c, id=aid, days=30)
        self.assertEqual([self.status(k) for k in (a, b, c)], [401, 200, 200])
        api = self.api
        self.assertEqual(self.submit(secret=primary), 202)
        control.main()
        self.assertIs(self.api, api)
        self.assertEqual([self.status(k) for k in (self.initial, primary, b, c)], [401, 200, 200, 200])
        self.hot("revoke", id=client_keys.digest(c)[:12])
        self.restarter.close()
        self.activate()
        self.assertEqual([self.status(k) for k in (a, b, c, primary)], [401, 200, 401, 200])

    def test_revoke_mid_stream_rechecks_keepalive(self):
        secret = secrets.token_hex(32)
        self.hot("create", secret, name="流式测试", days=1)
        resume = threading.Event()

        def stream(handler):
            handler.rfile.read(int(handler.headers["Content-Length"]))
            handler.send_response(200)
            handler.send_header("Content-Type", "text/event-stream")
            handler.end_headers()
            handler.wfile.write(b"data: first\n\n")
            handler.wfile.flush()
            resume.wait(10)
            handler.wfile.write(b"data: [DONE]\n\n")

        conn = http.client.HTTPConnection("127.0.0.1", self.api.server_port, timeout=5)
        self.addCleanup(conn.close)
        with patch.object(FakeBackend, "do_POST", stream):
            conn.request("POST", "/v1/chat/completions", json.dumps({"model": runtime.MODEL}),
                         {"x-api-key": secret, "Connection": "keep-alive"})
            resp = conn.getresponse()
            try:
                self.assertEqual(resp.readline(), b"data: first\n")
                self.hot("revoke", id=client_keys.digest(secret)[:12])
                self.assertEqual(self.status(secret), 401)
            finally:
                resume.set()
            self.assertIn(b"data: [DONE]", resp.read())
            sock = conn.sock
            self.assertIsNotNone(sock)
            conn.request("GET", "/v1/models", headers={"x-api-key": secret})
            self.assertIs(conn.sock, sock)
            self.assertEqual(conn.getresponse().status, 401)

    def test_expiry_bad_files_and_empty_set_fail_closed(self):
        secret = secrets.token_hex(32)
        self.hot("create", secret, name="过期测试", days=1)
        rows = client_keys.load()
        with patch.object(client_keys.time, "time", return_value=rows[0]["expires"]):
            self.assertEqual(self.status(secret), 401)
        self.assertEqual(self.status(secret), 200)
        client_keys.path().chmod(0o644)
        self.assertEqual(self.status(secret), 401)
        client_keys.save(rows)
        self.assertEqual(self.status(secret), 200)
        client_keys.path().write_text('{"version":1,"keys":[')
        self.assertEqual((self.status(secret), self.status(self.initial)), (401, 200))
        client_keys.path().unlink()
        self.assertEqual((self.status(secret), self.status(None)), (401, 401))
        access.KEY.write_text("")
        self.assertEqual((self.status(self.initial), self.status(None)), (401, 401))

    def test_reject_duplicate_role_conflicts_and_bad_edits(self):
        worker, a = secrets.token_hex(32), secrets.token_hex(32)
        (self.tmp/"workers.key").write_text(worker)
        self.hot("create", a, name="a", days=0)
        for name, days, secret in [("b", True, a), ("c", 15, a), ("bad\nname", 1, a), ("d", 1, self.admin)]:
            self.assertEqual(self.submit(action="keys", op="create", name=name, days=days, secret=secret), 400)
        for secret in (a, worker, self.initial):
            self.assertEqual(self.submit(action="keys", op="create", name="b", days=1, secret=secret), 202)
            control.main()
            self.assertEqual(s.read_json(s.RESULT)["status"], "failed")
        self.assertEqual(self.submit(secret=a), 202)
        control.main()
        self.assertEqual(s.read_json(s.RESULT)["status"], "failed")
        self.assertEqual(len(client_keys.load()), 1)
        self.assertEqual((self.status(a), self.status(self.initial)), (200, 200))

    def test_missing_receipt_never_resurrects_revoked_client(self):
        a, b = secrets.token_hex(32), secrets.token_hex(32)
        self.hot("create", a, name="a", days=0)
        self.assertEqual(self.submit(action="keys", op="create", secret=b, name="b", days=1), 202)
        with patch.object(control, "wait_keys", side_effect=[RuntimeError(), None]):
            control.main()
        self.assertEqual((self.status(a), self.status(b)), (200, 401))
        self.assertEqual(self.submit(action="keys", op="revoke", id=client_keys.digest(a)[:12]), 202)
        with patch.object(control, "wait_keys", side_effect=RuntimeError()):
            control.main()
        self.assertEqual(s.read_json(s.RESULT)["status"], "failed")
        self.assertEqual(self.status(a), 401)
