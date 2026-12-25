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

from admin import admission
from admin import gateway
from admin import settings as s
from test_stack import FakeBackend, KEY, live, rt, ThreadingHTTPServer
from test_workers import WORKER

M = admission.CONTEXT


def gauge(total, free, cached=0):
    return dict(total_kv_tokens=total, free_kv_tokens=free, cached_kv_tokens=cached,
                active_requests=0, free_request_slots=64)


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

    def serve(self, count=1, handler=Recorder, **options):
        self.nodes = []
        for _ in range(count):
            node = self.ctx.enter_context(live(ThreadingHTTPServer(("127.0.0.1", 0), handler)))
            node.model, node.events = rt.MODEL, []
            self.nodes.append(node)
        ports = [node.server_port for node in self.nodes]
        api = self.ctx.enter_context(live(gateway.server(ports, KEY, 0, worker_key=WORKER, **options)))
        self.port = api.server_port
        self.gate = api.traffic.gate
        self.traffic = api.traffic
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

    def test_backend_outage_releases_waiter_without_post(self):
        self.serve(2, api_wait=3.6)
        self.update(0)
        self.update(0, index=1)
        pending = self.pool.submit(self.send, body("first"))
        self.pending(1)
        for node in self.nodes:
            node.model = "offline"
        self.assertEqual(pending.result(timeout=4)[0], 503)
        self.assertFalse(any(n.events for n in self.nodes))

    def test_waiter_uses_recovered_replica_without_another_request(self):
        self.serve(2, api_wait=3.6)
        a, b = self.nodes
        b.model = "loading"
        self.update(0)
        pending = self.pool.submit(self.send, body("first"))
        self.pending(1)
        b.model = rt.MODEL
        self.update(8*M, index=1)
        self.assertEqual(pending.result(timeout=4)[0], 200)
        self.assertEqual((a.events, b.events), ([], [body("first")]))

    def test_lost_headers_never_replay_post(self):
        class LostHeaders(Recorder):
            def do_POST(self):
                self.server.events.append(self.rfile.read(int(self.headers["Content-Length"])))
                self.close_connection = True

        self.serve(count=2, handler=LostHeaders)
        raw = body("already accepted")
        self.assertEqual(self.send(raw)[0], 502)
        self.assertEqual([item for n in self.nodes for item in n.events], [raw])
        with self.gate.condition:
            self.assertTrue(self.gate.condition.wait_for(lambda: not self.gate.running, timeout=2))

    def test_partial_streams_fail_and_split_done_succeeds(self):
        class Stream(Recorder):
            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                for chunk in self.server.chunks:
                    self.wfile.write(f"{len(chunk):x}\r\n".encode() + chunk + b"\r\n")
                self.close_connection = True

        self.serve(handler=Stream)
        first = b'data: {"choices":[]}\r\n\r\n'
        for chunks in [[first], [first, b""]]:
            self.nodes[0].chunks = chunks
            with self.assertRaises(http.client.IncompleteRead):
                self.send(body("cut"))
        self.nodes[0].chunks = [first, b"data: [DO", b"NE]\r\n\r\n", b""]
        self.assertEqual(self.send(body("ok"))[2], first + b"data: [DONE]\r\n\r\n")
        end = time.monotonic() + 2
        while (row := self.traffic.snapshot("tp8")["peers"][0])["active"] and time.monotonic() < end:
            time.sleep(0.01)
        self.assertEqual((row["requests"], row["errors"], row["incomplete"]), (3, 2, 2))

    def test_json_response_is_not_an_interrupted_stream(self):
        class NonStreaming(Recorder):
            def do_POST(self):
                self.server.events.append(self.rfile.read(int(self.headers["Content-Length"])))
                self.reply(b'{"choices":[]}', "application/json")

        self.serve(handler=NonStreaming)
        raw = json.dumps({"model": rt.MODEL, "stream": False, "max_tokens": 10}).encode()
        self.assertEqual(self.send(raw), (200, None, b'{"choices":[]}'))
        self.assertEqual(self.nodes[0].events, [raw])
        self.assertEqual(self.traffic.snapshot("tp8")["peers"][0]["incomplete"], 0)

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
        for ports, size, cap in [((1,), 512, 64), ((1, 2), 512, 32),
                                 ((1,), M, 24), ((1, 2), M, 16)]:
            gate = admission.Admission(ports, 64, 8, 0, 120, 600)
            for port in ports:
                gate.update(port, gauge(32*M, 32*M), time.monotonic())
            with self.subTest(ports=ports, size=size), ExitStack() as held:
                for _ in range(cap):
                    ticket = held.enter_context(gate.request(False, size, lambda: False))
                    gate.acquire(ticket, {"max_tokens": 512}, ports, lambda allowed: SimpleNamespace(port=allowed[0]))
                snap = gate.snapshot()
                self.assertEqual(snap["running"], cap)
                self.assertTrue(all(p["active"] <= 16 for p in snap["pools"].values()) if len(ports) == 2
                                else snap["running"] <= 64)
                with self.assertRaises(admission.Rejected) as refused, gate.request(False, size, lambda: False) as extra:
                    gate.acquire(extra, {"max_tokens": 512}, ports, lambda allowed: SimpleNamespace(port=allowed[0]))
                self.assertEqual(refused.exception.status, 429)
            self.assertEqual(gate.snapshot()["running"], 0)

    def test_legacy_core_and_tp4_cannot_inherit_64_slots(self):
        old = s.load()
        old["tp8"].pop("capacity")
        old["limit"] = 27
        s.write_json(s.ACTIVE, old)
        self.assertEqual(s.load()["tp8"]["capacity"], 32)
        self.assertEqual(gateway.gate_options("tp8", s.load())["limit"], 27)
        for size, expected in [(32, 32), (48, 48), (64, 56)]:
            cfg = dict(s.DEFAULT, limit=56, tp8=dict(s.DEFAULT["tp8"], capacity=size))
            self.assertEqual(gateway.gate_options("tp8", cfg)["limit"], expected)
            self.assertEqual(gateway.gate_options("tp4", cfg)["limit"], 32)
        for invalid in [16, 56, 64.0, True, "64"]:
            with self.assertRaises(ValueError):
                s.validate(dict(s.DEFAULT, tp8=dict(s.DEFAULT["tp8"], capacity=invalid)))

    def test_stale_data_blocks_new_slots_but_keeps_old_leases(self):
        gate = admission.Admission((1,), 64, 8, 0, 120, 600)
        row = gauge(32*M, 32*M)
        gate.update(1, row, time.monotonic())
        with ExitStack() as held:
            def acquire():
                ticket = held.enter_context(gate.request(False, 1, lambda: False))
                gate.acquire(ticket, {"max_tokens": 512}, (1,), lambda _: SimpleNamespace(port=1))

            for _ in range(40):
                acquire()
            gate.update(1, row, time.monotonic() - 10)
            with self.assertRaises(admission.Rejected):
                acquire()
            self.assertEqual(gate.snapshot()["running"], 40)
            self.assertEqual(gate.snapshot()["pools"][1]["slots"], 32)
            gate.update(1, row, time.monotonic())
            acquire()
            self.assertEqual(gate.snapshot()["running"], 41)

    def test_reported_slots_can_only_lower_engine_limit(self):
        gate = admission.Admission((1,), 48, 8, 0, 120, 600)
        row = gauge(32*M, 32*M)
        for free, expected in [(60, 48), (None, 32), (30, 38), (0, 8), (None, 8)]:
            row.update(active_requests=8, free_request_slots=free)
            if free is None:
                del row["free_request_slots"]
            gate.update(1, row, time.monotonic())
            self.assertEqual(gate.snapshot()["pools"][1]["slots"], expected)

    def test_expired_pressure_cannot_release_queue(self):
        self.serve(queue_limit=1)
        port = self.nodes[0].server_port
        for free, slots in [(0, 64), (32*M, 0), (0, 0)]:
            row = dict(gauge(32*M, free), free_request_slots=slots)
            self.gate.update(port, row, time.monotonic())
            job = self.pool.submit(self.send, body("waiting"))
            self.pending(1)
            self.gate.update(port, row, time.monotonic() - 7)
            pool = self.gate.snapshot()["pools"][port]
            self.assertFalse(pool["fresh"])
            self.assertEqual(min(pool["slots"], pool["available"]), 0)
            self.assertFalse(job.done())
            self.update(32*M, total=32*M)
            self.assertEqual(job.result()[0], 200)

    def test_unspecified_output_requires_whole_window(self):
        self.serve(queue_limit=0)
        self.update(M, total=2*M)  # less than a full window after the guard
        payload = json.loads(body("unbounded"))
        del payload["max_completion_tokens"]
        for limit in ({}, {"max_tokens": None}, {"max_completion_tokens": None}):
            raw = json.dumps(payload | limit).encode()
            self.assertEqual(self.send(raw)[0], 429)
        self.assertEqual(self.send(body("bounded", 1024))[0], 200)
        self.update(2*M, total=2*M)
        self.assertEqual(self.send(raw)[0], 200)
        self.assertEqual(self.nodes[0].events[-1], raw)

    def test_64_short_streams_delivered_exactly_once(self):
        release = threading.Event()

        class Held(Recorder):
            def do_POST(self):
                release.wait(10)
                super().do_POST()

        # The standard library test backend only queues five incoming connects by default.
        with patch.object(ThreadingHTTPServer, "request_queue_size", 128):
            self.serve(handler=Held)
        self.update(32*M, total=32*M)
        raw = [body(str(i)) for i in range(64)]
        with ThreadPoolExecutor(64) as pool:
            try:
                jobs = [pool.submit(self.send, item) for item in raw]
                end = time.monotonic() + 3
                while self.gate.snapshot()["running"] < 64 and time.monotonic() < end:
                    time.sleep(0.01)
                self.assertEqual(self.gate.snapshot()["running"], 64)
            finally:
                release.set()
            for job in jobs:
                status, _, stream = job.result()
                self.assertEqual(status, 200)
                self.assertTrue(stream.endswith(b"data: [DONE]\n\n"))
        self.assertCountEqual(self.nodes[0].events, raw)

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
        for bad in [dict(queueLimit=129), dict(limit=65), dict(limit=0), dict(apiWait=True), dict(workerWait=0)]:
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
