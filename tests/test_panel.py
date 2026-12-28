import copy
from email.message import Message
import json
from pathlib import Path
import tempfile
import time
import unittest
import http.client
from unittest.mock import patch

from admin import apply_settings as controller
from admin import gateway
from llm.deepseek1214.engine_metrics import parse
from admin import panel
from admin import probe
from llm.deepseek1214 import runtime
from admin import settings as s
from test_stack import live, FakeBackend, ThreadingHTTPServer, KEY, RAM

DATA = """# HELP flare_prefill_tokens_total Prefill
flare_prefill_tokens_total 600
flare_generated_tokens_total 125
flare_cache_hits_total 7
flare_cache_lookups_total 10
flare_total_kv_tokens 20000
flare_free_kv_tokens 4000
flare_host_cache_memory_bytes 1073741824
flare_http_requests_total{api="chat"} 5
"""


class Metrics(unittest.TestCase):
    def test_kv_tiers_use_per_backend_page_sizes_and_report_unknown(self):
        a = parse("flare_kv_page_tokens 128\nflare_device_kv_pages 40\nflare_free_device_kv_pages 4\n"
                  "flare_host_kv_pages 60\nflare_free_host_kv_pages 6\nflare_cached_kv_tokens 384")
        b = dict(a, kv_page_tokens=64, host_kv_pages=0, free_host_kv_pages=0)
        row = panel.aggregate({1: a, 2: b}, {}, 10)
        self.assertEqual((row["deviceKv"], row["deviceUsed"]), (7680, 6912))
        self.assertEqual((row["extendedKv"], row["extendedUsed"], row["cachedKv"]), (7680, 6912, 768))
        self.assertIsNone(panel.aggregate({1: a, 2: {}}, {}, 10)["deviceKv"])

    def test_client_ip_needs_verified_local_proxy(self):
        headers = Message()
        headers["X-HF-Client-IP"] = "192.0.2.7"
        headers["X-Forwarded-For"] = "192.0.2.99"
        self.assertIsNone(gateway.client_ip("127.0.0.1", headers, KEY))
        headers["X-HF-Proxy"] = KEY
        self.assertIsNone(gateway.client_ip("10.0.0.1", headers, KEY))
        self.assertIsNone(gateway.client_ip("127.0.0.1", headers, None))
        self.assertEqual(gateway.client_ip("127.0.0.1", headers, KEY), "192.0.2.7")
        headers["X-HF-Client-IP"] = "192.0.2.8"
        self.assertIsNone(gateway.client_ip("127.0.0.1", headers, KEY))

    def test_two_ports_and_counter_resets(self):
        row = parse(DATA)
        self.assertNotIn("http_requests_total", row)
        first = panel.aggregate({1: row, 2: row}, {}, 10)
        self.assertIsNone(first["prefill"])
        self.assertEqual((first["kv"], first["ramUsed"], first["hit"]), (40000, 2, 70))
        more = dict(row, generated_tokens_total=135, prefill_tokens_total=650)
        second = panel.aggregate({1: more, 2: more}, first, 15)
        self.assertEqual((second["decode"], second["prefill"], second["tokens"]), (4, 20, 270))
        partial = panel.aggregate({1: more, 2: {}}, second, 20)
        self.assertIsNone(partial["decode"])
        self.assertIsNone(partial["kv"])
        reset = panel.aggregate({1: row, 2: more}, partial, 25)
        self.assertEqual(reset["tokens"], 395)
        self.assertIsNone(reset["decode"])

    def test_traffic_has_counts_not_prompt_or_key(self):
        with live(ThreadingHTTPServer(("127.0.0.1", 0), FakeBackend)) as node:
            node.model, node.events = runtime.MODEL, []
            with live(gateway.server([node.server_port], KEY, 0)) as api:
                probe.chat("confidential", KEY, port=api.server_port)
                snap = api.traffic.snapshot("tp8")
                self.assertEqual(snap["peers"][0]["ip"], "127.0.0.1")
                self.assertEqual(snap["peers"][0]["requests"], 1)
                self.assertNotIn(KEY, json.dumps(snap))
                self.assertNotIn("confidential", json.dumps(snap))


class Tuning(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        primary = self.tmp / "api.key"
        primary.touch(mode=0o640)
        self.enterContext(patch.object(controller.access, "KEY", primary))
        for k in ("ACTIVE", "LIVE", "JOB", "DRAIN", "RESULT"):
            ctx = patch.object(s, k, self.tmp / k)
            ctx.start()
            self.addCleanup(ctx.stop)
        self.before = copy.deepcopy(s.DEFAULT)
        self.config = copy.deepcopy(self.before)
        self.config["tp8"]["cache"] = 960
        s.write_json(s.LIVE, dict(mode="tp8", time=time.time(), peers=[], tcp=1, workers=0, active=0))

    def test_demo_and_private_login(self):
        with live(panel.server(None, KEY, 0)) as api:
            for path, marker in (("/", b'data-mode="login"'), ("/demo", b'data-mode="demo"')):
                code, html = probe.get(api.server_port, path)
                self.assertEqual(code, 200)
                self.assertIn(marker, html.split(b"<head>")[0])
                self.assertNotIn(KEY.encode(), html)
            self.assertEqual(probe.get(api.server_port, "/api/state")[0], 401)
        self.assertIn(b'data-mode="demo"', panel.HTML.read_bytes().split(b"<head>")[0])

    def test_rejected_job_preserves_manual_maintenance(self):
        s.DRAIN.write_text("manual")
        req = dict(mode="tp8", source="tp8", config=self.config, before=self.before, at=time.time())
        s.write_json(s.JOB, req, 0o600)
        with patch.object(s, "ROOT", self.tmp), patch.object(controller, "deploy") as deploy:
            controller.main()
        deploy.assert_not_called()
        self.assertEqual(s.DRAIN.read_text(), "manual")
        self.assertFalse(s.JOB.exists())
        self.assertEqual(s.read_json(s.RESULT)["status"], "failed")

    def test_pause_only_removes_its_own_marker(self):
        with self.assertRaises(RuntimeError), controller.paused():
            self.assertTrue(s.DRAIN.exists())
            raise RuntimeError("start failed")
        self.assertFalse(s.DRAIN.exists())
        with controller.paused():
            s.write_atomic(s.DRAIN, "manual", 0o600)
        self.assertEqual(s.DRAIN.read_text(), "manual")

    def test_maintenance_rejects_chat_without_leaking_inflight_count(self):
        s.DRAIN.touch()
        with (live(ThreadingHTTPServer(("127.0.0.1", 0), FakeBackend)) as node,
              live(gateway.server([node.server_port], KEY, 0)) as api):
            node.model, node.events = runtime.MODEL, []
            conn = http.client.HTTPConnection("127.0.0.1", api.server_port, timeout=3)
            try:
                conn.request("POST", "/v1/chat/completions", json.dumps({"model": runtime.MODEL}),
                             {"Authorization": "Bearer " + KEY})
                self.assertEqual(conn.getresponse().status, 503)
            finally:
                conn.close()
        self.assertEqual(node.events, [])
        snap = api.traffic.snapshot("tp8")
        self.assertEqual(snap["active"], 0)
        self.assertEqual(snap["peers"][0]["requests"], 1)

    def test_atomic_failure_keeps_original_config_and_no_temp_file(self):
        s.write_json(s.ACTIVE, self.before)
        files = set(self.tmp.iterdir())
        with patch.object(s.os, "replace", side_effect=OSError("write failed")), self.assertRaises(OSError):
            s.write_json(s.ACTIVE, self.config)
        self.assertEqual(s.load(), self.before)
        self.assertEqual(set(self.tmp.iterdir()), files)

    def test_invalid_or_stale_telemetry_is_unavailable(self):
        for mode, stamp in ((["tp4"], time.time()), ("tp8", time.time() - 30), ("tp8", None)):
            s.write_json(s.LIVE, dict(mode=mode, time=stamp))
            self.assertEqual(s.live_gateway(), {})

    def test_worker_cgroup_checks(self):
        with patch.object(s, "CONFIG", self.tmp), patch.object(controller, "CGROUP", self.tmp), \
                patch.object(controller, "run"):
            for name, number in {"cpu.max": "1600000 100000", "memory.max": 32 * runtime.GIB,
                                 "memory.high": 24 * runtime.GIB, "memory.swap.max": 0}.items():
                (self.tmp / name).write_text(str(number))
            controller.workers(self.before)
            self.assertIn("MemoryMax=32G", (self.tmp / "workers.conf").read_text())
            with self.assertRaises(RuntimeError):
                controller.workers(dict(self.before, cpu=3))

    def test_saved_plan(self):
        self.assertEqual(s.budget("tp8", self.before), 243.2)
        self.assertEqual(s.budget("tp4", self.before), 302.4)
        self.config["tp8"].update(reserve=4, policy="throughput")
        cmd, = runtime.commands("tp8", runtime.plan("tp8", ["0,1,2,3","4,5,6,7"], RAM, self.config))
        self.assertIn("960G", cmd)
        self.assertIn("-4G", cmd)
        self.assertIn("throughput", cmd)
        self.config["tp8"]["policy"] = "anything"
        with self.assertRaises(ValueError):
            s.validate(self.config)

    def test_authenticated_api_and_persistence(self):
        db = self.tmp / "panel.sqlite"
        collector = panel.Collector(db)
        with patch.object(panel, "metrics", return_value=parse(DATA)), patch.object(panel, "gpus", return_value=[]), \
                patch.object(panel, "host", return_value=dict(total=1536, workers=2)):
            collector.sample()
        self.assertEqual(panel.Collector(db).previous["tokens"], 125)
        point, = collector.view(300)["history"]
        self.assertEqual(point[-1], 125)
        with live(panel.server(collector, KEY, 0)) as api:
            port = api.server_port
            self.assertEqual(probe.get(port, "/api/state")[0], 401)
            self.assertEqual(probe.get(port, "/api/state", KEY)[0], 200)
            def post(cfg, key=KEY):
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
                try:
                    body = json.dumps({"mode": "tp8", "from": "tp8", "before": self.before, "config": cfg})
                    conn.request("POST", "/api/apply", body, {"Authorization":"Bearer "+key,
                                                            "Content-Type":"application/json"})
                    return conn.getresponse().status
                finally:
                    conn.close()
            self.assertEqual(post(self.config, "bad"), 401)
            self.assertEqual(post(self.before), 400)
            self.assertEqual(post(dict(self.before, tp4=dict(self.before["tp4"], cache=352))), 400)
            self.assertEqual(post(dict(self.before, ram=128)), 400)
            self.assertEqual(post(dict(self.before, jobs=-1)), 400)
            s.DRAIN.touch()
            self.assertEqual(post(self.config), 409)
            s.DRAIN.unlink()
            self.assertFalse(s.JOB.exists())
            self.assertEqual(post(self.config), 202)
            self.assertEqual(post(self.config), 409)
            self.assertEqual(json.loads(s.JOB.read_text())["config"], self.config)

    def test_missing_plain_fallback_blocks_dcp_before_drain(self):
        self.config = copy.deepcopy(self.before)
        self.config["tp4"]["dcp"] = True
        s.write_json(s.LIVE, dict(mode="tp4", time=time.time(), peers=[], tcp=1, workers=0, active=0))
        req = dict(mode="tp4", source="tp4", before=self.before, config=self.config, at=time.time())
        with (patch.object(controller, "host", return_value={"total": 1536, "workers": 8}),
              patch.object(controller, "run", side_effect=[None, FileNotFoundError]) as run,
              patch.object(controller, "deploy") as deploy, self.assertRaises(FileNotFoundError)):
            controller.apply(req)
        self.assertEqual([c.args[-1] for c in run.call_args_list], ["--dcp", "--no-dcp"])
        deploy.assert_not_called()
        self.assertFalse(s.DRAIN.exists())
        self.assertEqual(s.load(), self.before)

    def test_missing_capacity_never_stops_original_service(self):
        self.config["tp8"]["capacity"] = 48
        req = dict(mode="tp8", source="tp8", config=self.config, before=self.before, at=time.time())
        with (patch.object(controller, "host", return_value={"total": 1536, "workers": 8}),
              patch.object(controller, "run", side_effect=FileNotFoundError) as run,
              patch.object(controller, "stop") as stop, self.assertRaises(FileNotFoundError)):
            controller.apply(req)
        self.assertEqual(run.call_args.args[-4:], ("artifact", "tp8", "--capacity", "48"))
        stop.assert_not_called()
        self.assertFalse(s.DRAIN.exists())
        self.assertEqual(s.load(), self.before)

    def test_rollback_preserves_pause_when_status_write_fails(self):
        markers = []

        def launch(mode, full):
            markers.append(s.DRAIN.stat().st_ino)
            if len(markers) == 1:
                raise RuntimeError("failed restart")

        with (patch.object(controller, "result", side_effect=[None, None, OSError(), None]),
              patch.object(controller, "drain"), patch.object(controller, "stop"),
              patch.object(controller, "start", side_effect=launch), patch.object(controller, "check")):
            controller.deploy("tp8", "tp8", lambda: None, lambda: None, restart=True, full=True, success="ok")
        self.assertEqual(len(markers), 2)
        self.assertEqual(markers[0], markers[1])
        self.assertFalse(s.DRAIN.exists())

    def test_restore_after_losing_new_gateway(self):
        req = dict(mode="tp8", source="tp8", config=self.config, before=self.before, at=time.time())

        def lose_target(mode, full):
            s.LIVE.unlink(missing_ok=True)

        with (patch.object(controller, "host", return_value={"total": 1536, "workers": 8}),
              patch.object(controller, "artifact"), patch.object(controller, "stop"),
              patch.object(controller, "check", side_effect=[None, RuntimeError("SSE failed"), None]),
              patch.object(controller, "start", side_effect=lose_target) as start,
              patch.object(controller.time, "sleep")):
            s.write_json(s.LIVE, dict(mode="tp8", time=time.time()+2, active=0))
            controller.apply(req)
        self.assertEqual(start.call_count, 2)
        self.assertEqual(s.load(), self.before)
        self.assertFalse(s.DRAIN.exists())
        self.assertEqual(s.read_json(s.RESULT)["status"], "failed")

    def test_failed_sse_rolls_back_without_a_second_drain(self):
        req = dict(mode="tp8", source="tp8", config=self.config, before=self.before, at=time.time())
        backup = s.ACTIVE.with_name("rollback.json")
        checks = []
        snapshots = []

        def verify(mode, *, maintenance=False):
            checks.append((maintenance, s.DRAIN.exists()))
            if len(checks) == 2:
                snapshots.append((s.read_json(backup)["config"], backup.stat().st_mode & 0o777))
                raise RuntimeError("target stream failed")

        with (patch.object(controller, "host", return_value={"total": 1536, "workers": 8}),
              patch.object(controller, "artifact"), patch.object(controller, "stop"),
              patch.object(controller, "start"), patch.object(controller, "check", side_effect=verify),
              patch.object(controller, "drain", side_effect=[None, RuntimeError("timeout")]) as drain):
            controller.apply(req)
        drain.assert_called_once_with("tp8")
        self.assertEqual(snapshots, [(self.before, 0o600)])
        self.assertEqual(checks, [(False, False), (True, True), (True, True)])
        self.assertEqual(s.load(), self.before)
        self.assertFalse(s.DRAIN.exists() or backup.exists())
        self.assertEqual(s.read_json(s.RESULT)["status"], "failed")

    def test_recovery_failure_preserves_backup_and_blocks_traffic(self):
        req = dict(mode="tp8", source="tp8", config=self.config, before=self.before, at=time.time())
        s.write_json(s.JOB, req, 0o600)
        with (patch.object(s, "ROOT", self.tmp),
              patch.object(controller, "host", return_value={"total": 1536, "workers": 8}),
              patch.object(controller, "artifact"), patch.object(controller, "stop"),
              patch.object(controller, "start"), patch.object(controller, "drain"),
              patch.object(controller, "check", side_effect=[None, RuntimeError(), RuntimeError()]),
              self.assertRaises(controller.RecoveryError)):
            controller.main()
        self.assertTrue(s.DRAIN.exists())
        self.assertFalse(s.probe_nonce())
        self.assertEqual(s.read_json(s.ACTIVE.with_name("rollback.json"))["config"], self.before)
        self.assertEqual(s.read_json(s.RESULT)["status"], "failed")
        self.assertIn("恢复", s.read_json(s.RESULT)["message"])

    def test_success_and_rollback(self):
        req = dict(mode="tp8", source="tp8", config=self.config, before=self.before, at=time.time())
        with patch.object(controller, "host", return_value={"total":1536, "workers":8}), \
                patch.object(controller, "artifact"), patch.object(controller, "check"), \
                patch.object(controller, "drain"), patch.object(controller, "stop"), \
                patch.object(controller, "start", side_effect=[RuntimeError(), None, None]) as start:
            controller.apply(req)
            self.assertEqual(s.load(), self.before)
            self.assertEqual(start.call_count, 2)
            self.assertEqual(s.read_json(s.RESULT)["status"], "failed")
            controller.apply(req)
            self.assertEqual(s.load(), self.config)
            self.assertEqual(s.read_json(s.RESULT)["status"], "ok")
            with self.assertRaises(ValueError):
                controller.apply(req)
