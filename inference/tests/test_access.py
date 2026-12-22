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
import time
import unittest
from unittest.mock import patch

import access
import apply_settings as control
import gateway
import panel
import probe
import runtime
import settings as s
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
        api = self.restarter.enter_context(live(gateway.server(runtime.PORTS["tp8"], key, port, host=host, worker_limit=s.load()["jobs"])))
        self.api = api
        api.traffic.access = access.identity(cfg, key)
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
            self.assertIn("probe.py", args)
            if self.failure and "--backends-only" in args:
                self.failure = False
                raise RuntimeError("Simulated readiness failure")
            probe.smoke("tp8", gateway.read_key(access.KEY), 0, "--backends-only" in args)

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
        self.assertEqual(panel.read_json(s.RESULT)["status"], "ok")

    def submit(self, change=None, secret="", action="access", token=None, old=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.console, timeout=5)
        try:
            body = {"action": action, "from": "tp8", "before": old or access.snapshot(panel.read_json(s.LIVE)),
                    "newKey": secret, "access": change or self.before}
            conn.request("POST", "/api/access", json.dumps(body), {"Authorization": "Bearer "+(token or self.admin),
                                                                   "Content-Type": "application/json"})
            response = conn.getresponse()
            response.read()
            return response.status
        finally:
            conn.close()

    def test_change_then_recover(self):
        old_port = self.api.server_port
        old_identity = access.snapshot(panel.read_json(s.LIVE))
        new = dict(base=free_base(), client="https://llm.example.com/v1")
        credential = "sk-hf-"+secrets.token_hex(32)
        self.assertEqual(self.submit(new, credential, token=self.initial), 401)
        self.assertEqual(self.submit(new, self.admin), 400)
        self.assertEqual(self.submit(new, credential), 202)
        self.assertNotIn(credential, s.JOB.read_text())
        self.assertEqual(self.submit(new, credential), 409)
        control.main()
        self.assertEqual(panel.read_json(s.RESULT)["status"], "ok")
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
        self.assertEqual(panel.read_json(s.RESULT)["status"], "failed")
        self.assertEqual(access.load()["base"], new["base"])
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
        self.assertEqual(panel.read_json(s.RESULT)["status"], "failed")
        self.assertEqual(gateway.read_key(access.KEY), self.initial)
