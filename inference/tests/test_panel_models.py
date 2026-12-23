"""Loopback fixtures only. No weights, GPU, systemd or inference requests."""
from contextlib import closing
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

import panel
import panel_models as models
import probe
import settings as s
from test_stack import KEY, live


class ModelAPI(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def do_GET(self):
        self.server.paths.append(self.path)
        if self.headers.get("Authorization") != "Bearer fixture-token":
            self.send_error(401)
            return
        if self.path == "/v1/models":
            data = b'{"data":[{"id":"test/alpha"},{"id":"test/beta"}]}'
        elif self.path == "/metrics":
            data = b'''vllm:prompt_tokens_total{model_name="test/alpha"} 120.0
vllm:generation_tokens_total{engine="0",model_name="test/alpha"} 45
vllm:generation_tokens_total{model_name="test/alpha",engine="1"} 5
vllm:num_requests_running{model_name="test/alpha"} 3
vllm:num_requests_waiting{model_name="test/alpha"} 1
vllm:generation_tokens_total{model_name="test/beta"} 90
vllm:prompt_tokens_total{model_name="test/beta"} 300
vllm:generation_tokens_total{other_model_name="test/alpha"} 800
vllm:generation_tokens_total 900
vllm:generation_tokens_total{model_name="test/alpha"} NaN
'''
        else:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class Catalog(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = self.root / "models.json"
        self.item = dict(key="alpha", model="test/alpha", port=8200)

    def test_default_and_documented_example(self):
        with patch.object(s, "QUEUE", self.root), patch.object(models, "FILE", self.path):
            native, observers = panel.collectors(self.root, KEY)
            self.assertEqual(native.db, self.root / "history.sqlite")
            self.assertEqual(observers, [])
            self.path.write_text(panel.HTML.with_name("models.example.json").read_text())
            native, observers = panel.collectors(self.root, KEY)
            self.assertEqual([o.target.metrics for o in observers], ["vllm", "none"])
            self.assertTrue(all(o.machine is native for o in observers))
            self.assertIsNone(observers[1].db)
            self.assertFalse((self.root / observers[1].target.history).exists())

    def test_missing_credential_is_local_to_one_service(self):
        items = [dict(self.item, credential=True), dict(self.item, key="beta", port=8300)]
        self.path.write_text(json.dumps(dict(native=False, models=items)))
        with patch.object(s, "QUEUE", self.root), patch.object(models, "FILE", self.path), \
                patch.object(panel, "host", return_value=dict(total=1536)), patch.object(panel, "gpus", return_value=[]), \
                patch.object(models, "probe", return_value=(True, "OK", {})) as check:
            native, (first, second) = panel.collectors(self.root, KEY)
            self.assertIsNone(native)
            first.sample()
            second.sample()
            check.assert_called_once_with(second.target, {})
            self.assertIn("凭据", first.view(300)["note"])
            self.assertTrue(second.view(300)["online"])
            self.assertEqual(second.view(300)["history"], [])
            self.assertFalse(list(self.root.glob("*.sqlite")))

    def test_validate_and_separate_histories(self):
        self.path.write_text(json.dumps(dict(native=False, models=[self.item])))
        native, (item,) = models.load(self.path)
        self.assertFalse(native)
        self.assertEqual(item.address["base"], "http://127.0.0.1:8200/v1")
        self.assertEqual(item.headers(self.root, KEY), {})
        for change in (dict(port=8201), dict(model="new"), dict(metrics="vllm")):
            self.assertNotEqual(item.history, models.Model(**(self.item | change)).history)

    def test_bad_config_cannot_become_a_probe(self):
        for changes in (dict(key="native"), dict(key="../etc"), dict(model="x'"), dict(port="8000"),
                        dict(port=8787), dict(port=True), dict(client="http://example.com/v1"),
                        dict(metrics="other"), dict(token="secret"), dict(credential="yes"),
                        dict(host="example.com")):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.path.write_text(json.dumps(dict(native=True, models=[self.item | changes])))
                models.load(self.path)
        for items in ([], [self.item, dict(self.item, port=9000)], [self.item, dict(self.item, key="two")]):
            self.path.write_text(json.dumps(dict(native=False, models=items)))
            with self.assertRaises(ValueError):
                models.load(self.path)
        self.path.write_text('{"native":true,"native":false,"models":[]}')
        with self.assertRaises(ValueError):
            models.load(self.path)

    def test_loopback_identity_auth_and_metrics(self):
        with live(ThreadingHTTPServer(("127.0.0.1", 0), ModelAPI)) as api:
            api.paths = []
            item = models.Model("alpha", "test/alpha", api.server_port, metrics="vllm", credential=True)
            self.assertFalse(models.probe(item, {})[0])
            path = self.root / "model-alpha.key"
            path.write_text(KEY)
            with self.assertRaises(ValueError):
                item.headers(self.root, KEY)
            path.write_text("fixture-token\n")
            headers = item.headers(self.root, KEY)
            wrong = models.Model("other", "test/a", api.server_port, metrics="vllm")
            self.assertFalse(models.probe(wrong, headers)[0])
            self.assertEqual(api.paths, ["/v1/models", "/v1/models"])
            ok, _, counters = models.probe(item, headers)
            self.assertTrue(ok)
            self.assertEqual(counters, dict(generated_tokens_total=50, prefill_tokens_total=120,
                                            active_requests=3, pending_requests=1))
            self.assertEqual(api.paths[-2:], ["/v1/models", "/metrics"])
            basic = models.Model("basic", "test/beta", api.server_port)
            self.assertTrue(models.probe(basic, headers)[0])
            self.assertEqual(api.paths[-1], "/v1/models")

    def test_missing_metrics_and_offline(self):
        item = models.Model(**self.item, metrics="vllm")
        with patch.object(models, "read", side_effect=['{"data":[{"id":"test/alpha"}]}', TimeoutError]):
            online, note, values = models.probe(item, {})
            self.assertTrue(online)
            self.assertIn("指标", note)
            self.assertEqual(values, {})
        for invalid in (TimeoutError, "{}", "[]", '{"data":null}', "no service"):
            with patch.object(models, "read", side_effect=[invalid]):
                self.assertFalse(models.probe(item, {})[0])

    def test_only_shared_data_is_hardware(self):
        with live(ThreadingHTTPServer(("127.0.0.1", 0), ModelAPI)) as api:
            api.paths = []
            first, second = [models.Model(k, "test/" + k, api.server_port, metrics="vllm")
                             for k in ("alpha", "beta")]
            headers = {"Authorization": "Bearer fixture-token"}
            a = panel.Observer(self.root, first, headers)
            b = panel.Observer(self.root, second, headers, a)
            with patch.object(panel, "host", return_value=dict(total=1536)), \
                    patch.object(panel, "gpus", return_value=[]) as cards:
                a.sample()
                b.sample()
                cards.assert_called_once()
            with live(panel.server(None, KEY, 0, extra=[a, b])) as console:
                port = console.server_port
                self.assertEqual(probe.get(port, "/api/state?target=beta")[0], 401)
                for query in ("?target=native", "?target=", "?target=alpha&target=beta"):
                    self.assertEqual(probe.get(port, "/api/state" + query, KEY)[0], 404)
                for query, item, total in (("", first, 50), ("?target=beta&span=3600", second, 90)):
                    status, raw = probe.get(port, "/api/state" + query, KEY)
                    self.assertEqual(status, 200)
                    self.assertNotIn(b"fixture-token", raw)
                    data = json.loads(raw)
                    self.assertEqual((data["target"], data["tokens"], data["history"][0][-1]),
                                     (item.key, total, total))
                    self.assertEqual(data["host"]["total"], 1536)
                    self.assertNotIn("config", data)
                    self.assertNotIn("job", data)
                    self.assertNotIn("peers", data)
                self.assertEqual(self.post(port, "apply", {"target": "native"}), 403)
            self.assertNotIn(b"fixture-token", (self.root / first.history).read_bytes())

    @staticmethod
    def post(port, route, data):
        with closing(HTTPConnection("127.0.0.1", port, timeout=3)) as connection:
            connection.request("POST", "/api/" + route, json.dumps(data),
                               {"Authorization": "Bearer " + KEY, "Content-Type": "application/json"})
            return connection.getresponse().status

    def test_write_requires_explicit_native_on_mixed_panel(self):
        native = panel.Collector(self.root / "db")
        native.latest = dict(time=int(time.time()), online=True, mode="tp8", host=dict(total=1536))
        observer = panel.Observer(self.root, models.Model(**self.item), {}, native)
        with patch.multiple(s, JOB=self.root/"job", ACTIVE=self.root/"settings", RESULT=self.root/"result",
                            DRAIN=self.root/"drain"), live(panel.server(native, KEY, 0, extra=[observer])) as console:
            port = console.server_port
            for route in ("apply", "access"):
                for data in ({}, {"target": "alpha"}, {"target": "unknown"}):
                    self.assertEqual(self.post(port, route, data), 403)
            self.assertFalse(s.JOB.exists())
            data = {"target": "native", "from": "tp8", "mode": "tp8", "before": s.load(), "config": s.load()}
            data["config"]["tp8"]["cache"] = 960
            self.assertEqual(self.post(port, "apply", data), 202)
            self.assertEqual(s.read_json(s.JOB)["config"]["tp8"]["cache"], 960)
