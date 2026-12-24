"""Private, single-model Chat Completions API. Put TLS ingress in front."""
from contextvars import ContextVar
import hmac
import ipaddress
import re
import select
import socket
import sys
import threading
import time

import access
import employee_keys
from admission import Admission, Rejected
import settings
from traffic import Traffic
from runtime import MODEL, PORTS
from sources import UP

sys.path.insert(0, str(UP / "deploy"))
import standalone_4x2_router as upstream
import tf500_dual_proxy as dp

KEY = access.KEY
WORKER_KEY = KEY.with_name("workers.key")
WORKER_LIMIT = settings.DEFAULT["jobs"]
MAX_BYTES = 16 * 1024 * 1024


def read_key(path=KEY):
    value = path.read_text(encoding="ascii").strip()
    if path.stat().st_mode & 0o007:
        raise ValueError("Incorrect key file permissions")
    if path == KEY:
        return access.validate_key(value)
    if not re.fullmatch(r"[a-f0-9]{64}", value):
        raise ValueError("Generate a private 256-bit hex API key; check permissions")
    return value


class LocalGateway(upstream.StreamingRouterHTTPServer):
    def verify_request(self, request, client_address):
        peer = client_address[0]
        return peer == "127.0.0.1" or access.private(peer)


class ModelProbe(dp.BackendModeProbe):
    def _probe_models(self, port, auth_key=None):
        ok, name = super()._probe_models(port, auth_key)
        return ok and name == MODEL, name


def gate_options(mode, cfg):
    return dict(limit=settings.gateway_limit(mode, cfg), worker_limit=cfg["jobs"], queue_limit=cfg["queueLimit"],
                api_wait=cfg["apiWait"], worker_wait=cfg["workerWait"])


def server(ports, key, listen=8000, limit=settings.DEFAULT["limit"], *, host="127.0.0.1",
           worker_key=None, worker_limit=WORKER_LIMIT, queue_limit=settings.DEFAULT["queueLimit"],
           api_wait=settings.DEFAULT["apiWait"], worker_wait=settings.DEFAULT["workerWait"],
           employee_db=employee_keys.DB):
    if not key:
        raise ValueError("Missing API key")
    if worker_key is not None and (not worker_key or worker_key == key):
        raise ValueError("Use a separate, nonempty worker key")
    gate = Admission(ports, limit, worker_limit, queue_limit, api_wait, worker_wait)
    traffic = Traffic(gate)
    probe = ModelProbe(host="127.0.0.1", tp8_port=0, hf_ports=ports, cache_ttl_s=2)
    current = ContextVar("gateway_request")

    class Router(dp.HyperFlareDualRouter):
        def acquire(self, path, payload, *, healthy_ports, raw_len, headers):
            if not isinstance(payload, dict) or payload.get("model") != MODEL:
                raise Rejected(400, f"expected JSON for {MODEL}")
            route = super().acquire

            def choose(eligible):
                return route(path, payload, healthy_ports=eligible, raw_len=raw_len, headers=headers)

            return gate.acquire(current.get(), payload, healthy_ports, choose)

    router = Router(ports=ports, max_inflight=gate.per_port)
    probe.on_backend_switch(router.reset)
    base = upstream.make_streaming_router_handler(probe, router, api_key=key)

    class Handler(base):
        def setup(self):
            super().setup()
            traffic.change(self.client_address[0], "open")

        def handle(self):
            try:
                super().handle()
            except (ConnectionResetError, BrokenPipeError):
                # A client can close an idle keep-alive connection between requests.
                self.close_connection = True

        def finish(self):
            try:
                super().finish()
            finally:
                traffic.change(self.client_address[0], "close")

        def send_response(self, code, message=None):
            self.status_code = code
            super().send_response(code, message)
            if code == 429 and getattr(self, "overloaded", False):
                self.send_header("Retry-After", "2")

        def _check_auth(self):
            # Called again by the upstream handler. Re-evaluate each keep-alive request.
            auth = self.headers.get("Authorization", "")
            supplied = (auth[7:] if auth.lower().startswith("bearer ")
                        else self.headers.get("x-api-key", "")).strip()
            if not supplied.isascii():
                return False
            self.worker = worker_key is not None and hmac.compare_digest(supplied, worker_key)
            if getattr(self.server, "bridge", False):
                return self.worker
            if self.worker:
                return self.client_address[0] == "127.0.0.1"
            if super()._check_auth():
                return True
            return employee_keys.accepts(supplied, employee_db)

        def _handle(self):
            self.connection.settimeout(65)
            if not self._check_auth():
                return self._send_json(401, {"error": "authentication required"})
            if self.command == "GET" and self.path == "/v1/models":
                if not probe.detect()["online"]:
                    return self._send_json(503, {"error": "model not ready"})
                return self._send_json(200, {"object": "list", "data": [{"id": MODEL, "object": "model"}]})
            if self.command != "POST" or self.path != "/v1/chat/completions":
                return self._send_json(404, {"error": "unknown route"})
            lengths = self.headers.get_all("Content-Length", [])
            if ("Transfer-Encoding" in self.headers or len(lengths) != 1
                    or not re.fullmatch("[0-9]{1,10}", lengths[0])):
                return self._send_json(400, {"error": "single Content-Length required"})
            size = int(lengths[0])
            if not 0 < size <= MAX_BYTES:
                return self._send_json(413, {"error": "invalid request size"})
            start = time.monotonic()
            ip = self.client_address[0]
            self.status_code = 0
            traffic.change(ip, "start", self.worker)
            try:
                return self._admit(size)
            finally:
                traffic.change(ip, "end", self.worker, self.status_code, time.monotonic() - start)

        def _admit(self, size):
            # Count the request before checking maintenance so drain cannot miss it.
            if settings.DRAIN.exists():
                return self._send_json(503, {"error": "model maintenance"})
            poll = select.poll()
            poll.register(self.connection, select.POLLRDHUP | select.POLLHUP | select.POLLERR)
            try:
                with gate.request(self.worker, size, lambda: bool(poll.poll(0))) as ticket:
                    token = current.set(ticket)
                    try:
                        # The upstream handler parses once and passes the original bytes
                        # through unchanged, including tools, message history and SSE flags.
                        return super()._handle()
                    finally:
                        current.reset(token)
            except Rejected as exc:
                if exc.status == 499:
                    self.status_code = 499
                    self.close_connection = True
                    return
                self.overloaded = exc.status == 429
                self._send_json(exc.status, {"error": str(exc)})
            except RecursionError:
                self._send_json(400, {"error": "JSON nesting too deep"})

    if host != "127.0.0.1" and not access.private(host):
        raise ValueError("Only a local or private address is allowed")
    api = LocalGateway((host, listen), Handler)
    api.traffic = traffic
    return api


class WorkerBridge(upstream.StreamingRouterHTTPServer):
    bridge = True
    subnet = ipaddress.ip_network("172.30.121.0/24")

    def server_bind(self):
        self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, b"br-hf-workers\x00")
        super().server_bind()

    def verify_request(self, request, client_address):
        return ipaddress.ip_address(client_address[0]) in self.subnet


def serve_workers(handler):
    # Use a second socket on the same handler to preserve the container IP, quotas and sticky routing.
    while True:
        try:
            with WorkerBridge(("172.30.121.1", 18000), handler) as bridge:
                bridge.serve_forever()
        except OSError as exc:
            print(f"worker bridge unavailable: {exc}", flush=True)
            time.sleep(30)


if __name__ == "__main__":
    workers = read_key(WORKER_KEY) if WORKER_KEY.exists() else None
    mode = sys.argv[1]
    binding, key, cfg = access.load(), read_key(), settings.load()
    host, port = access.check_local(binding["base"])
    with server(PORTS[mode], key, listen=port, host=host, worker_key=workers, **gate_options(mode, cfg)) as api:
        api.traffic.access = access.identity(binding, key)
        api.traffic.jobs = cfg["jobs"]
        stop = threading.Event()
        threading.Thread(target=api.traffic.gate.monitor, args=(stop,), daemon=True).start()
        if settings.LIVE.parent.exists():
            threading.Thread(target=api.traffic.record, args=(mode,), daemon=True).start()
        if workers:
            threading.Thread(target=serve_workers, args=(api.RequestHandlerClass,), daemon=True).start()
        try:
            api.serve_forever()
        finally:
            stop.set()
