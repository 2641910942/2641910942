from contextlib import contextmanager, ExitStack, redirect_stdout
from io import StringIO
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import http.client
import json
import os
from pathlib import Path
from types import SimpleNamespace
import subprocess as sp
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from admin import gateway
from llm.deepseek1214 import prepare
from admin import probe
from llm.deepseek1214 import runtime as rt
from admin import settings

REPO = Path(__file__).resolve().parents[1]
HERE = REPO / "llm/deepseek1214"
KEY = "c" * 64
RAM = [(768, 768)] * 2


def cards():
    return "\n".join(f"{n}, NVIDIA RTX PRO 6000 D, 00000000:{n+1:02x}:00.0, 85500, 0, 12.0"
                     for n in reversed(range(8)))


def group(csv):
    return rt.parse_cards(csv, lambda bdf: (int(bdf[5:7], 16) - 1) % 2)


class Planning(unittest.TestCase):
    def test_two_profiles_and_launch_scripts(self):
        for mode, count, reserve, concurrency in [("tp4", 2, 167.2, 16), ("tp8", 1, 275.2, 64)]:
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

    def test_export_and_launch_match_each_tp8_capacity(self):
        files = set()
        for size, tokens, graph, budget in [(32, 256, 96, 160), (48, 320, 112, 240), (64, 320, 112, 240)]:
            cfg = dict(settings.DEFAULT, tp8=dict(settings.DEFAULT["tp8"], capacity=size))
            instance, = rt.plan("tp8", group(cards()), RAM, cfg)
            args = prepare.export_args("tp8", instance.gpus, cfg)
            self.assertEqual(args[args.index("--max-concurrency")+1], str(size))
            self.assertEqual(args[args.index("--speculative-token-capacity")+1], str(tokens))
            self.assertEqual(args[args.index("--speculative-graph-budget")+1], str(graph))
            cmd = sp.check_output([HERE / "start-tp8.sh", "--plan", str(size)], text=True)
            self.assertIn(f"--max-concurrency {size} ", cmd)
            self.assertIn(f"--mtp-max-verification-token-budget {budget} ", cmd)
            self.assertIn(str(rt.core("tp8", size)), cmd)
            files.add(rt.core("tp8", size))
        self.assertEqual(len(files), 3)
        self.assertEqual(rt.core("tp8", 32).name, rt.MODEL + "-tp8.safetensors")
        for mode, action, size in [("tp8", "--plan", 56), ("tp4", "--plan", 32), ("tp8", "--start", 64)]:
            self.assertEqual(sp.run([HERE / f"start-{mode}.sh", action, str(size)]).returncode, 2)

    def test_preflight_checks_export_args_before_switch(self):
        with (tempfile.TemporaryDirectory() as home, patch.object(rt, "ROOT", Path(home)),
              patch.object(rt, "GIB", 1), patch.object(rt, "FLARE", Path(sys.executable)),
              patch.object(rt, "placement", return_value=group(cards())) as placement):
            path = rt.core("tp8", 48)
            path.parent.mkdir()
            path.write_bytes(bytes(401))
            cfg = dict(settings.DEFAULT, tp8=dict(settings.DEFAULT["tp8"], capacity=48))
            gpus = ",".join(group(cards()))
            record = dict(mode="tp8", model=rt.MODEL, revision=rt.REVISION, engine=rt.ENGINE, recipes=rt.RECIPES,
                          flash=rt.FLASH, upstream=rt.PIN, patches=rt.patch_ids("tp8"), bytes=401, mtime_ns=path.stat().st_mtime_ns)
            for args in [rt.export_args("tp8", gpus, settings.DEFAULT), rt.export_args("tp8", "0,1,2,3,4,5,6,7", cfg)]:
                settings.write_json(path.with_suffix(".json"), dict(record, args=args))
                with self.assertRaisesRegex(ValueError, "Export options"):
                    rt.artifact("tp8", cfg)
            settings.write_json(path.with_suffix(".json"), dict(record, args=rt.export_args("tp8", gpus, cfg)))
            rt.artifact("tp8", cfg)
            placement.assert_called_with(idle=False)
            settings.write_json(path.with_suffix(".json"), dict(
                record, args=rt.export_args("tp8", gpus, cfg), patches={}))
            with self.assertRaisesRegex(ValueError, "Core missing"):
                rt.artifact("tp8", cfg)

    def test_invalid_inventory(self):
        for data in ("", cards().replace(", 0, 12.0", ", 2049, 12.0"),
                     cards().replace("01:00.0", "02:00.0"), cards().replace("85500", "70000"),
                     cards().replace("85500", "N/A")):
            with self.assertRaises(ValueError):
                group(data)

    def test_panel_and_startup_share_socket_limits(self):
        for ram, free, cache, ok in [(32, 755, 384, False), (48, 768, 384, False),
                                     (32, 755, 352, True), (32, 768, 384, True)]:
            cfg = dict(settings.DEFAULT, ram=ram, tp4=dict(settings.DEFAULT["tp4"], cache=cache))
            nodes = [(768, free), (768, 768)]
            mem = dict(total=1536, nodes=nodes, resident=0)
            if ok:
                settings.check_host("tp4", cfg, mem)
                rt.plan("tp4", group(cards()), nodes, cfg)
            else:
                with self.assertRaises(ValueError):
                    settings.check_host("tp4", cfg, mem)
                with self.assertRaises(ValueError):
                    rt.plan("tp4", group(cards()), nodes, cfg)
        with self.assertRaises(ValueError):
            settings.check_host("tp8", settings.DEFAULT, dict(total=1536, nodes=[]))

    def test_only_credit_resident_engine_pages_per_socket(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            for i in range(2):
                node = folder / f"node{i}"
                node.mkdir()
                (node / "meminfo").write_text("MemTotal: 805306368 kB\nMemFree: 104857600 kB\n"
                                              "FilePages: 2097152 kB\nShmem: 1048576 kB\n")
            group_path = folder / "system-test.slice/hf-engine@tp8.service"
            group_path.mkdir(parents=True)
            (group_path / "memory.numa_stat").write_text(
                f"anon N0={rt.GIB} N1=0\nfile N0={rt.GIB} N1=0\nshmem N0=0 N1={2*rt.GIB}\n")
            self.assertEqual(settings.restart_memory("tp8", folder, folder), [(768, 102), (768, 103)])
            self.assertEqual(settings.restart_memory("tp4", folder, folder), [(768, 101), (768, 101)])

    def test_budget_and_placement(self):
        with self.assertRaises(ValueError):
            rt.plan("tp4", ["0", "1,2,3,4,5,6,7"], RAM)
        for mode in rt.PORTS:
            with self.assertRaises(ValueError):
                rt.plan(mode, group(cards()), [(768, 520), (768, 760)])

    def test_worker_growth_and_numa_margin(self):
        groups = group(cards())
        for mode in rt.PORTS:
            memory = [(768, 730)] * 2
            with self.assertRaises(ValueError):
                rt.plan(mode, groups, memory)
            rt.plan(mode, groups, memory, worker_used=32)
        with self.assertRaises(ValueError):
            rt.plan("tp4", groups, [(768, 750), (768, 768)])
        with (tempfile.TemporaryDirectory() as tmp, patch.object(settings, "CGROUP", Path(tmp)),
              patch.object(rt, "inventory", return_value=(groups, memory))):
            with self.assertRaises(ValueError):
                rt.live_plan("tp8", settings.DEFAULT)
            stats = Path(tmp) / "memory.stat"
            stats.write_text(f"anon 0\nfile {32*rt.GIB}\nshmem 0\n")
            with self.assertRaises(ValueError):
                rt.live_plan("tp8", settings.DEFAULT)
            stats.write_text(f"anon {30*rt.GIB}\nshmem {2*rt.GIB}\n")
            rt.live_plan("tp8", settings.DEFAULT)

    def test_service_and_peers_use_nvml_uuid_order(self):
        ids = [f"GPU-00000000-0000-0000-0000-{i:012x}" for i in range(8)]
        pairs = "\n".join(f"{i}, {ids[i]}" for i in reversed(range(8)))
        seen = []

        def observe(*_args):
            seen.append(os.environ.get("CUDA_VISIBLE_DEVICES"))
            return True

        torch = SimpleNamespace(cuda=SimpleNamespace(can_device_access_peer=observe))
        for mode in rt.PORTS:
            for action in ("serve", "peers"):
                with (patch.dict(os.environ), patch.dict(rt.sys.modules, torch=torch),
                      patch.object(rt.sys, "argv", ["runtime.py", action, mode]),
                      patch.object(rt, "inventory", return_value=(group(cards()), RAM)),
                      patch.object(rt, "artifact"), patch.object(rt.sp, "run"),
                      patch.object(rt.sp, "check_output", return_value=pairs),
                      patch.object(rt, "supervise", side_effect=observe)):
                    seen.clear()
                    rt.main()
                    self.assertEqual(set(seen), {",".join(ids)})
        for invalid in [pairs.replace(ids[7], ids[0]), pairs.split("\n", 1)[1]]:
            with patch.object(rt.sp, "check_output", return_value=invalid), self.assertRaises(ValueError):
                rt.gpu_visibility()

    def test_lock(self):
        with (tempfile.TemporaryDirectory() as home, patch.object(rt, "ROOT", Path(home)),
              rt.lock(), self.assertRaises(BlockingIOError), rt.lock()):
            self.fail()

    def test_exit_of_peer(self):
        with patch.object(rt.signal, "signal"), self.assertRaises(RuntimeError):
            rt.supervise([["sleep", "30"], ["true"]])

    def test_refuse_bad_receipt(self):
        with tempfile.TemporaryDirectory() as home, patch.object(rt, "ROOT", Path(home)):
            target = rt.core("tp8")
            target.parent.mkdir()
            target.with_suffix(".json").write_text('{"mode":"tp4"}')
            with self.assertRaises(ValueError):
                rt.artifact("tp8", settings.DEFAULT)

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

    def test_benchmark_peaks_distinguish_waiting_from_execution(self):
        with (patch.object(probe, "wait", side_effect=[SimpleNamespace(not_done=True), SimpleNamespace(not_done=False)]),
              patch.object(settings, "live_gateway", return_value=dict(mode="tp4", time=10, admission=dict(running=31, waiting=33))),
              patch.object(probe.engine_metrics, "metrics", side_effect=[dict(active_requests=10), dict(active_requests=15)])):
            self.assertEqual(probe.sample_load("tp4", [], 9), dict(engine_peak=25, gateway_peak=31, queue_peak=33))
        self.assertEqual(probe.sample_load("tp8", [], 0), dict(engine_peak=None, gateway_peak=None, queue_peak=None))

    def test_other_model_not_published(self):
        with live(ThreadingHTTPServer(("127.0.0.1", 0), FakeBackend)) as node:
            node.model = "unapproved"
            with live(gateway.server([node.server_port], KEY, 0)) as api:
                self.assertEqual(probe.get(api.server_port, "/v1/models", KEY)[0], 503)


class Benchmark(unittest.TestCase):
    def test_mixed_and_all_failed_batches_preserve_report_then_stop(self):
        ok = dict(generated=3, prompt_tokens=42, ttft_s=0.3)
        for replies in ([ok, probe.ProbeFailure("http_429"), TimeoutError(), ok],
                        [ConnectionResetError(), dict(ok, generated=None)]):
            output = StringIO()
            with (patch.object(probe, "sample_load", return_value={}), patch.object(probe, "chat", side_effect=replies),
                  redirect_stdout(output), self.assertRaises(SystemExit)):
                probe.batch("tp8", KEY, len(replies), "private text", "sample", "first")
            report = json.loads(output.getvalue())
            self.assertEqual(report["failed"], 2)
            self.assertEqual(report["successful"], len(replies)-2)
            self.assertEqual(len(report["rows"]), len(replies)-2)
            self.assertNotIn(KEY, output.getvalue())
            self.assertNotIn("private text", output.getvalue())
            if len(replies) == 4:
                self.assertEqual(report["p95_ttft_s"], 0.3)
                self.assertEqual(report["failures"], {"http_429": 1, "timeout": 1})
            else:
                self.assertIsNone(report["p95_ttft_s"])
                self.assertEqual(report["failures"], {"incomplete": 1, "missing_usage": 1})


class WeightChecks(unittest.TestCase):
    def test_local_import_no_second_copy_or_implicit_network(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "models" / rt.MODEL
            source.mkdir(parents=True)
            (source / "config.json").write_text('{"architectures":["DeepseekV41ForCausalLM"]}')
            (source / "model.safetensors.index.json").write_text('{"weight_map":{"a":"a.safetensors"}}')
            shard = source / "a.safetensors"
            shard.write_bytes(b"sample")
            files = {p.name: dict(size=p.stat().st_size, lfs=True, digest=prepare.sha(p)) for p in source.iterdir()}
            manifest = dict(repo=prepare.REPO, revision=rt.REVISION, files=files)
            trusted = root / "trusted.json"
            cache = root / "hub"
            target = cache / ("models--" + prepare.REPO.replace("/", "--")) / "snapshots" / rt.REVISION
            with (patch.multiple(prepare, ROOT=root, HUB=cache),
                  patch.object(prepare, "official_manifest", return_value=manifest) as lookup):
                with self.assertRaisesRegex(ValueError, "import-dir"):
                    prepare.download()
                trusted.write_text(json.dumps(dict(manifest, revision="main")))
                with self.assertRaisesRegex(ValueError, "identity"):
                    prepare.download(True, source, trusted)
                trusted.write_text(json.dumps(manifest))
                shard.unlink()
                with self.assertRaisesRegex(ValueError, "shards"):
                    prepare.download(True, source, trusted)
                shard.write_bytes(b"broken")
                with self.assertRaisesRegex(ValueError, "digest"):
                    prepare.download(True, source, trusted)
                self.assertFalse(target.exists())
                shard.write_bytes(b"sample")
                prepare.download(True, source, trusted)
                prepare.download(True)
                lookup.assert_not_called()
                prepare.download(False, source)
                lookup.assert_called_once()
                self.assertTrue((target / shard.name).samefile(shard))
                self.assertFalse(source.is_symlink())
                self.assertEqual(shard.read_bytes(), b"sample")

    def test_real_gitlink_matches_registered_model(self):
        entry = sp.check_output(["git", "-c", f"safe.directory={REPO}", "ls-files", "-s", "weights/" + rt.MODEL], cwd=HERE, text=True)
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
            script = Path(tmp) / HERE.relative_to(REPO) / "ops/control.sh"
            script.parent.mkdir(parents=True)
            source = (HERE / "ops/control.sh").read_text()
            source = source.replace("$EUID == 0", "1 == 1").replace("/src/admin/data/control.lock", "control.lock")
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
