"""Bounded worker traffic shares the existing authenticated inference gateway."""
from concurrent.futures import ThreadPoolExecutor
import http.client
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest

from admin import gateway
from admin import probe
from test_stack import FakeBackend, ThreadingHTTPServer, live, REPO, KEY
from llm.deepseek1214.runtime import MODEL

WORKER = "b" * 64


def completion(port, token, content):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        body = json.dumps({"model": MODEL, "messages": [{"role": "user", "content": content}]})
        conn.request("POST", "/v1/chat/completions", body, {"Authorization": f"Bearer {token}"})
        response = conn.getresponse()
        response.read()
        return response.status
    finally:
        conn.close()


class WorkerAccess(unittest.TestCase):
    def test_optional_key_and_smoke(self):
        with self.assertRaises(ValueError):
            gateway.server([30000], KEY, 0, worker_key=KEY)
        with live(ThreadingHTTPServer(("127.0.0.1", 0), FakeBackend)) as node:
            node.model, node.events = MODEL, []
            with live(gateway.server([node.server_port], KEY, 0)) as api:
                self.assertEqual(probe.get(api.server_port, "/v1/models", WORKER)[0], 401)
            with live(gateway.server([node.server_port], KEY, 0, worker_key=WORKER)) as api:
                self.assertEqual(probe.get(api.server_port, "/v1/models", WORKER)[0], 200)
                self.assertEqual(probe.chat("hello", WORKER, port=api.server_port)["characters"], 5)
                self.assertEqual(node.events, [(MODEL, None)])
                api.bridge = True
                self.assertEqual(probe.get(api.server_port, "/v1/models", KEY)[0], 401)
                self.assertEqual(probe.get(api.server_port, "/v1/models", WORKER)[0], 200)
                self.assertEqual(completion(api.server_port, KEY, "private"), 401)
                self.assertEqual(completion(api.server_port, WORKER, "worker"), 200)
                self.assertTrue(gateway.WorkerBridge.verify_request(gateway.WorkerBridge, None, ("172.30.121.3", 8000)))
                self.assertFalse(gateway.WorkerBridge.verify_request(gateway.WorkerBridge, None, ("192.0.2.4", 8000)))

    def test_worker_and_global_limits(self):
        entered = threading.Event()
        resume = threading.Event()

        class BusyBackend(FakeBackend):
            def do_POST(self):
                if not entered.is_set():
                    entered.set()
                    resume.wait(10)
                super().do_POST()

        for limit, expected in [(2, 200), (1, 429)]:
            entered.clear()
            resume.clear()
            with live(ThreadingHTTPServer(("127.0.0.1", 0), BusyBackend)) as node:
                node.model, node.events = MODEL, []
                with live(gateway.server([node.server_port], KEY, 0, limit, worker_key=WORKER,
                                         worker_limit=1, queue_limit=0)) as api, ThreadPoolExecutor(1) as pool:
                    first = pool.submit(completion, api.server_port, WORKER, "busy")
                    try:
                        self.assertTrue(entered.wait(4))
                        self.assertEqual(completion(api.server_port, WORKER, "over"), 429)
                        self.assertEqual(completion(api.server_port, KEY, "interactive"), expected)
                    finally:
                        resume.set()
                    self.assertEqual(first.result(), 200)
                    self.assertEqual(completion(api.server_port, WORKER, "again"), 200)

    @unittest.skipUnless(shutil.which("docker") and subprocess.run(
        ["docker", "compose", "version"], capture_output=True).returncode == 0, "Compose required")
    def test_compose_and_probe_code(self):
        config = subprocess.check_output(
            ["docker", "compose", "-f", str(REPO / "admin/workers/compose.yaml"), "config", "--format", "json"],
            env={**os.environ, "HF_API_GID": "12345"})
        spec = json.loads(config)["services"]["probe"]
        self.assertEqual(spec["cgroup_parent"], "hfworkers.slice")
        self.assertEqual(spec["environment"]["OPENAI_MODEL"], MODEL)
        self.assertTrue(spec["read_only"])
        self.assertFalse(spec.get("ports") or spec.get("gpus") or spec.get("privileged"))
        with live(ThreadingHTTPServer(("127.0.0.1", 0), FakeBackend)) as node:
            node.model, node.events = MODEL, []
            with (live(gateway.server([node.server_port], KEY, 0, worker_key=WORKER)) as api,
                  tempfile.TemporaryDirectory() as tmp):
                path = Path(tmp) / "worker.key"
                path.write_text(WORKER)
                env = dict(spec["environment"], WORKER_KEY_FILE=str(path), NO_PROXY="127.0.0.1",
                           OPENAI_BASE_URL=f"http://127.0.0.1:{api.server_port}/v1")
                subprocess.run([sys.executable, *spec["command"][1:]], check=True, env=env, timeout=8)
