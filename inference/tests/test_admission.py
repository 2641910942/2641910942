"""Real loopback HTTP with controlled KV samples, admission, cancellation and SSE."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import http.client
import json
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import time
import unittest
from unittest.mock import patch

import admission
import gateway
import settings as s
from test_stack import FakeBackend, KEY, live, rt, ThreadingHTTPServer
from test_workers import WORKER

M = admission.CONTEXT


def gauge(total, free, cached=0):
    return dict(total_kv_tokens=total, free_kv_tokens=free, cached_kv_tokens=cached)


def body(name, output=512):
    return json.dumps(dict(model=rt.MODEL, max_completion_tokens=output, stream=True,
                           messages=[dict(role="user", content=name)],
                           tools=[{"type": "function", "function": {"name": "lookup"}}])).encode()


class Recorder(FakeBackend):
    def do_POST(self):
        self.server.events.append(self.rfile.read(int(self.headers["Content-Length"])))
        self.reply(b'data: {"choices":[]}\n\ndata: [DONE]\n\n', "text/event-stream")


class Queuing(unittest.TestCase):
    def setUp(self):
        ctx = self.ctx = ExitStack()
        self.addCleanup(ctx.close)
        tmp = Path(ctx.enter_context(tempfile.TemporaryDirectory()))
        ctx.enter_context(patch.multiple(s, ACTIVE=tmp / "config", DRAIN=tmp / "drain"))

    def serve(self, count=1, **options):
        self.nodes = []
        for _ in range(count):
            node = self.ctx.enter_context(live(ThreadingHTTPServer(("127.0.0.1", 0), Recorder)))
            node.model, node.events = rt.MODEL, []
            self.nodes.append(node)
        ports = [node.server_port for node in self.nodes]
        api = self.ctx.enter_context(live(gateway.server(ports, KEY, 0, worker_key=WORKER, **options)))
        self.port = api.server_port
        self.gate = api.traffic.gate
        self.pool = self.ctx.enter_context(ThreadPoolExecutor(4))
        self.ctx.callback(s.DRAIN.touch)  # release blocked handlers even on assertion failure

    def update(self, free, cached=0, index=0, total=8*M):
        self.gate.update(self.nodes[index].server_port, gauge(total, free, cached), time.monotonic())

    def connect(self, raw, key=KEY):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=4)
        conn.request("POST", "/v1/chat/completions", raw, {"Authorization": "Bearer " + key})
        return conn

    def send(self, raw, key=KEY):
        conn = self.connect(raw, key)
        try:
            response = conn.getresponse()
            return response.status, response.getheader("Retry-After"), response.read()
        finally:
            conn.close()

    def pending(self, n):
        end = time.monotonic() + 2
        while self.gate.snapshot()["waiting"] != n:
            if time.monotonic() >= end:
                self.fail(self.gate.snapshot())
            time.sleep(0.01)

    def test_queue_preserves_tool_payload_and_sse(self):
        self.serve(queue_limit=1)
        self.update(0)
        raw = body("confidential", M)
        wait = self.pool.submit(self.send, raw)
        self.pending(1)
        snap = self.gate.snapshot()
        self.assertNotIn("confidential", str(snap))
        self.assertEqual(snap["running"], 0)
        self.assertEqual(self.send(body("overflow"))[:2], (429, "2"))
        self.assertEqual(self.nodes[0].events, [])
        self.update(0, cached=5*M)
        status, _, stream = wait.result()
        self.assertEqual(status, 200)
        self.assertTrue(stream.endswith(b"data: [DONE]\n\n"))
        self.assertEqual(self.nodes[0].events, [raw])
        self.pending(0)
        self.assertEqual(self.gate.snapshot()["rejected"], 1)

    def test_short_request_can_pass_when_long_one_needs_more_kv(self):
        self.serve()
        self.update(M)
        long = self.pool.submit(self.send, body("large", M))
        self.pending(1)
        self.assertEqual(self.send(body("short"))[0], 200)
        self.assertFalse(long.done())
        self.update(5*M)
        self.assertEqual(long.result()[0], 200)
        self.assertEqual(self.nodes[0].events, [body("short"), body("large", M)])

    def test_tp4_uses_only_the_eligible_pool(self):
        self.serve(count=2)
        self.update(0)
        self.update(5*M, index=1)
        self.assertEqual(self.send(body("same", M))[0], 200)
        self.update(0, index=1)
        self.update(5*M)
        self.assertEqual(self.send(body("same", M))[0], 200)
        self.assertEqual([len(node.events) for node in self.nodes], [1, 1])

    def test_priority_then_worker_and_separate_timeouts(self):
        self.serve(limit=1, api_wait=0.5, worker_wait=2)
        self.update(0)
        worker = self.pool.submit(self.send, body("worker"), WORKER)
        self.pending(1)
        self.assertEqual(self.send(body("timeout"))[:2], (429, "2"))
        self.assertEqual(self.gate.snapshot()["expired"], 1)
        human = self.pool.submit(self.send, body("human"))
        self.pending(2)
        self.update(5*M)
        self.assertEqual((human.result()[0], worker.result()[0]), (200, 200))
        self.assertEqual(self.nodes[0].events, [body("human"), body("worker")])

    def test_disconnect_and_drain_drop_waiters(self):
        self.serve()
        self.update(0)
        conn = self.connect(body("aborted"))
        self.pending(1)
        conn.close()
        self.pending(0)
        self.assertEqual(self.gate.snapshot()["cancelled"], 1)
        wait = self.pool.submit(self.send, body("maintenance"))
        self.pending(1)
        s.DRAIN.touch()
        self.assertEqual(wait.result()[0], 503)
        self.pending(0)
        self.assertFalse(self.nodes[0].events)

    def test_atomic_per_port_reservations_and_projected_caps(self):
        # Keep all leases open until the last attempt to exercise a burst between scrapes.
        for ports, size, cap in [((1,), 512, 32), ((1, 2), 512, 32),
                                 ((1,), M, 24), ((1, 2), M, 16)]:
            gate = admission.Admission(ports, 32, 8, 0, 120, 600)
            for port in ports:
                gate.update(port, gauge(32*M, 32*M), time.monotonic())
            with self.subTest(ports=ports, size=size), ExitStack() as held:
                for _ in range(cap):
                    ticket = held.enter_context(gate.request(False, size, lambda: False))
                    gate.acquire(ticket, {}, ports, lambda allowed: SimpleNamespace(port=allowed[0]))
                snap = gate.snapshot()
                self.assertEqual(snap["running"], cap)
                self.assertTrue(all(p["active"] <= 16 for p in snap["pools"].values()) if len(ports) == 2
                                else snap["running"] <= 32)
                with self.assertRaises(admission.Rejected) as refused, gate.request(False, size, lambda: False) as extra:
                    gate.acquire(extra, {}, ports, lambda allowed: SimpleNamespace(port=allowed[0]))
                self.assertEqual(refused.exception.status, 429)
            self.assertEqual(gate.snapshot()["running"], 0)

    def test_poll_loop_updates_metrics(self):
        self.serve()
        done = threading.Event()

        def sample(port):
            self.assertEqual(port, self.nodes[0].server_port)
            done.set()
            return gauge(10*M, 2*M)

        with patch.object(admission.engine_metrics, "metrics", side_effect=sample):
            self.gate.monitor(done)
        state = self.gate.snapshot()["pools"][self.nodes[0].server_port]
        self.assertEqual((state["budget"], state["available"], state["fresh"]), (8*M, M, True))

    def test_limits_and_legacy_config(self):
        legacy = {k: v for k, v in s.DEFAULT.items() if k not in s.QUEUE_DEFAULTS}
        s.write_json(s.ACTIVE, legacy)
        self.assertEqual(s.load(), s.DEFAULT)
        for bad in [dict(queueLimit=129), dict(limit=33), dict(limit=0), dict(apiWait=True), dict(workerWait=0)]:
            with self.assertRaises(ValueError):
                s.validate({**s.DEFAULT, **bad})
        self.serve()
        self.update(32*M, total=32*M)
        port = self.nodes[0].server_port
        self.assertEqual(self.gate.snapshot()["pools"][port]["budget"], 24*M)
        self.gate.update(port, gauge(32*M, 32*M), time.monotonic() - 10)
        self.assertEqual(self.gate.snapshot()["pools"][port]["budget"], 16*M)
        self.assertFalse(self.gate.snapshot()["pools"][port]["fresh"])
        with patch.object(admission, "MAX_BUFFERED", 100):
            self.assertEqual(self.send(body("big"))[:2], (429, "2"))
        self.assertEqual(self.send(body("ok"))[0], 200)
