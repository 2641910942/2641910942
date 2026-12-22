from contextlib import contextmanager, ExitStack
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import http.client
import json
from pathlib import Path
import subprocess as sp
import tempfile
import threading
import unittest
from unittest.mock import patch

import gateway
import prepare
import probe
import runtime as rt

HERE = Path(__file__).resolve().parents[1]
KEY = "c" * 64
RAM = [(768, 768)] * 2


def cards():
    return "\n".join(f"{n}, NVIDIA RTX PRO 6000 D, 00000000:{n+1:02x}:00.0, 85500, 0, 12.0"
                     for n in reversed(range(8)))


def group(csv):
    return rt.parse_cards(csv, lambda bdf: (int(bdf[5:7], 16) - 1) % 2)


class Planning(unittest.TestCase):
    def test_two_profiles_and_launch_scripts(self):
        for mode, count, reserve, concurrency in [("tp4", 2, 167.2, 16), ("tp8", 1, 275.2, 32)]:
            instances = rt.plan(mode, group(cards()), RAM)
            self.assertEqual(len(instances), count)
            self.assertEqual(instances[0].projected_free_ram_gib, reserve)
            self.assertEqual(instances[0].max_concurrency, concurrency)
            self.assertEqual([i.port for i in instances], list(rt.PORTS[mode]))
            gpus = "0,2,4,6" + (",1,3,5,7" if count == 1 else "")
            self.assertEqual(instances[0].gpus, gpus)
            self.assertEqual(prepare.export_args(mode, gpus)[1], "deepseek-v4.1-flash-1214")
            s = sp.check_output([HERE / f"start-{mode}.sh", "--plan"], text=True)
            self.assertEqual(s.count("flare run"), count)
            self.assertNotIn("--bypass-performance-check", s)
            self.assertNotIn("1017", s)
            self.assertIn("1214", s)
            self.assertIn("--host 127.0.0.1", s)

    def test_invalid_inventory(self):
        for data in ("", cards().replace(", 0, 12.0", ", 2049, 12.0"),
                     cards().replace("01:00.0", "02:00.0"), cards().replace("85500", "70000"),
                     cards().replace("85500", "N/A")):
            with self.assertRaises(ValueError):
                group(data)

    def test_budget_and_placement(self):
        with self.assertRaises(ValueError):
            rt.plan("tp4", ["0", "1,2,3,4,5,6,7"], RAM)
        for mode in rt.PORTS:
            with self.assertRaises(ValueError):
                rt.plan(mode, group(cards()), [(768, 520), (768, 760)])

    def test_lock(self):
        with tempfile.TemporaryDirectory() as home, patch.object(rt, "ROOT", Path(home)):
            with rt.lock(), self.assertRaises(BlockingIOError), rt.lock():
                self.fail()

    def test_exit_of_peer(self):
        with patch.object(rt.signal, "signal"):
            with self.assertRaises(RuntimeError):
                rt.supervise([["sleep", "30"], ["true"]])

    def test_refuse_bad_receipt(self):
        with tempfile.TemporaryDirectory() as home, patch.object(rt, "ROOT", Path(home)):
            target = rt.core("tp8")
            target.parent.mkdir()
            target.with_suffix(".json").write_text('{"mode":"tp4"}')
            with self.assertRaises(ValueError):
                rt.artifact("tp8")

    def test_secrets(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "key"
            for secret in ("", "small", KEY):
                p.write_text(secret)
                p.chmod(0o644 if secret == KEY else 0o640)
                with self.assertRaises(ValueError):
                    gateway.read_key(p)
            p.chmod(0o640)
            self.assertEqual(gateway.read_key(p), KEY)


class FakeBackend(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def reply(self, raw, mime):
        self.send_response(200)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        self.reply(json.dumps({"data": [{"id": self.server.model}]}).encode(), "application/json")

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.events.append((body["model"], self.headers.get("Authorization")))
        data = {"model": self.server.model, "choices": [{"delta": {"content": "READY"}}]}
        self.reply(f"data: {json.dumps(data)}\n\ndata: [DONE]\n\n".encode(), "text/event-stream")


@contextmanager
def live(server):
    with server:
        worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
        worker.start()
        try:
            yield server
        finally:
            server.shutdown()
            worker.join()


class API(unittest.TestCase):
    def test_gateway(self):
        for n in (1, 2):
            with ExitStack() as stack:
                nodes = [stack.enter_context(live(ThreadingHTTPServer(("127.0.0.1", 0), FakeBackend)))
                         for _ in range(n)]
                for node in nodes:
                    node.model, node.events = rt.MODEL, []
                ports = [node.server_port for node in nodes]
                port = stack.enter_context(live(gateway.server(ports, KEY, 0))).server_port
                probe.ready(ports, KEY, port)
                self.assertEqual(probe.get(port, "/health", KEY)[0], 404)
                for _ in range(2):
                    self.assertEqual(probe.chat("hello", KEY, port=port)["characters"], 5)
                self.assertEqual(sum([p.events for p in nodes], []), [(rt.MODEL, None)] * 2)
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
                conn.request("POST", "/v1/chat/completions", '{"model":"other"}',
                             {"Authorization": "Bearer " + KEY})
                self.assertEqual(conn.getresponse().status, 400)
                conn.close()

    def test_other_model_not_published(self):
        with live(ThreadingHTTPServer(("127.0.0.1", 0), FakeBackend)) as node:
            node.model = "unapproved"
            with live(gateway.server([node.server_port], KEY, 0)) as api:
                self.assertEqual(probe.get(api.server_port, "/v1/models", KEY)[0], 503)


class WeightChecks(unittest.TestCase):
    def test_real_gitlink_matches_registered_model(self):
        entry = sp.check_output(["git", "-c", f"safe.directory={HERE.parent}", "ls-files", "-s", "weights/" + rt.MODEL], cwd=HERE, text=True)
        self.assertTrue(entry.startswith(f"160000 {rt.REVISION} "))
        self.assertEqual(prepare.REPO, "deepseek-ai/DeepSeek-V4.1-Flash-1214")

    def test_bad_revision_and_corruption(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            (path / "config.json").write_text('{"architectures":["DeepseekV41ForCausalLM"]}')
            (path / "model.safetensors.index.json").write_text('{"weight_map":{"a":"a.safetensors"}}')
            part = path / "a.safetensors"
            part.write_bytes(b"ok")
            files = {p.name: dict(size=p.stat().st_size, lfs=True, digest=prepare.sha(p)) for p in path.iterdir()}
            manifest = dict(repo=prepare.REPO, revision=rt.REVISION, files=files)
            prepare.verify_snapshot(path, manifest)
            with self.assertRaises(ValueError):
                prepare.verify_snapshot(path, dict(manifest, revision="main"))
            part.write_bytes(b"no")
            with self.assertRaises(ValueError):
                prepare.verify_snapshot(path, manifest)


class Switching(unittest.TestCase):
    def simulate(self, mode, action, failure):
        # Run the controller with no actual privilege, service manager, API or GPUs.
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / "ops/control.sh"
            script.parent.mkdir()
            source = (HERE / "ops/control.sh").read_text()
            source = source.replace("$EUID == 0", "1 == 1").replace("/srv/hf/control.lock", "control.lock")
            source = source.replace("stop_mode() {", """
systemctl() {
    echo "ctl $*"
    if [[ $1 == is-active ]]; then [[ $3 == "hf-engine@$ACTIVE" ]]; fi
}
runuser() {
    echo "probe $*"
    if [[ $* == *--wait* && $* == *"$FAIL"* ]]; then return 1; fi
    return 0
}
stop_mode() {""")
            script.write_text(source)
            return sp.run(["bash", str(script), mode, action], capture_output=True, text=True,
                          env={"PATH": "/usr/bin:/bin", "ACTIVE": "tp4" if mode == "tp8" else "tp8",
                               "FAIL": failure})

    def test_explicit_switch_only(self):
        for mode in rt.PORTS:
            denied = self.simulate(mode, "--start", "never")
            self.assertNotEqual(denied.returncode, 0)
            self.assertNotIn("ctl stop", denied.stdout)
            success = self.simulate(mode, "--switch", "never")
            self.assertEqual(success.returncode, 0, success.stderr)
            self.assertIn("ctl start hf-engine@" + mode, success.stdout)

    def test_restore_when_probe_fails(self):
        for mode, other in [("tp4", "tp8"), ("tp8", "tp4")]:
            failed = self.simulate(mode, "--switch", mode)
            self.assertEqual(failed.returncode, 1)
            self.assertIn(f"Restoring {other}", failed.stderr)
            self.assertIn("ctl start hf-engine@" + other, failed.stdout)
