"""Private, single-model Chat Completions API. Put TLS ingress in front."""
import hmac
import http.client
import ipaddress
import json
import re
import select
import socket
import sqlite3
import sys
import threading
import time

from admin import access
from admin import client_keys
from admin import company
from admin.admission import Admission, Rejected
from admin.metering import Meter, Monitor
from admin import settings
from admin.traffic import Traffic
from llm.deepseek1214 import MODEL, PORTS
from llm.deepseek1214.backend import ModelProbe, dp, upstream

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


def proxy_key():
    path = KEY.with_name("proxy.conf")
    if not path.exists():
        return None
    match = re.fullmatch(r"proxy_set_header X-HF-Proxy ([a-f0-9]{64});", path.read_text().strip())
    if not match or path.stat().st_mode & 0o027:
        raise ValueError("Invalid trusted proxy configuration")
    return match[1]


def client_ip(peer, headers, token):
    if not token or peer != "127.0.0.1":
        return None
    proofs = headers.get_all("X-HF-Proxy", [])
    addresses = headers.get_all("X-HF-Client-IP", [])
    if (len(proofs) != 1 or len(addresses) != 1 or not proofs[0].isascii()
            or not hmac.compare_digest(proofs[0], token)):
        return None
    try:
        return str(ipaddress.ip_address(addresses[0])) if "%" not in addresses[0] else None
    except ValueError:
        return None


class LocalGateway(upstream.StreamingRouterHTTPServer):
    def verify_request(self, request, client_address):
        peer = client_address[0]
        return peer == "127.0.0.1" or access.private(peer)


def gate_options(mode, cfg):
    return dict(limit=settings.gateway_limit(mode, cfg), worker_limit=cfg["jobs"], queue_limit=cfg["queueLimit"],
                api_wait=cfg["apiWait"], worker_wait=cfg["workerWait"])


def server(ports, key, listen=8000, limit=settings.DEFAULT["limit"], *, host="127.0.0.1",
           binding=None, office=None, proxy_token=None, worker_key=None, worker_limit=WORKER_LIMIT, queue_limit=settings.DEFAULT["queueLimit"],
           api_wait=settings.DEFAULT["apiWait"], worker_wait=settings.DEFAULT["workerWait"]):
    if not key:
        raise ValueError("Missing API key")
    if worker_key is not None and (not worker_key or worker_key == key):
        raise ValueError("Use a separate, nonempty worker key")
    gate = Admission(ports, limit, worker_limit, queue_limit, api_wait, worker_wait)
    keys = client_keys.HotKeys(binding, worker_key) if binding else None
    traffic = Traffic(gate, keys)
    monitor = Monitor(office, gate) if office else None
    traffic.monitor = monitor
    probe = ModelProbe(host="127.0.0.1", tp8_port=0, hf_ports=ports, cache_ttl_s=2)
    router = dp.HyperFlareDualRouter(ports=ports, max_inflight=gate.per_port)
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
            # Re-evaluate each keep-alive request.
            self.account = ""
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
            if not keys:
                return super()._check_auth()
            identity = keys.identify(supplied)
            if identity == "primary":
                return True
            if monitor:
                monitor.refresh()
                if not identity and re.fullmatch(r"sk-dd-[\w-]{43}", supplied, re.ASCII):
                    identity = office.authenticate(supplied)
            self.account = identity or ""
            return bool(identity)

        def _handle(self):
            self.connection.settimeout(65)
            try:
                authenticated = self._check_auth()
            except (OSError, ValueError, TypeError, KeyError, sqlite3.Error):
                return self._send_json(503, {"error": "account service unavailable"})
            if not authenticated:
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
            self.incomplete = False
            self.signature = None
            self.meter = Meter() if monitor and self.account else None
            client = client_ip(ip, self.headers, proxy_token)
            traffic.change(ip, "start", self.worker, client=client)
            try:
                return self._admit(size)
            finally:
                if self.meter:
                    monitor.finish(self.account, self.status_code, self.incomplete, self.meter, self.signature)
                traffic.change(ip, "end", self.worker, self.status_code, time.monotonic() - start,
                               incomplete=self.incomplete, client=client)

        def _maintenance_probe(self):
            nonce = self.headers.get("X-HF-Probe", "")
            if (not nonce or not nonce.isascii() or self.worker
                    or self.client_address[0] != self.connection.getsockname()[0]
                    or not hmac.compare_digest(nonce, settings.probe_nonce())):
                return False
            primary = keys.current()[0] if keys else key
            auth = self.headers.get("Authorization", "")
            return bool(primary and auth.isascii() and hmac.compare_digest(auth, "Bearer " + primary))

        def _admit(self, size):
            # Count the request before checking maintenance so drain cannot miss it.
            paused = settings.DRAIN.exists()
            canary = paused and self._maintenance_probe()
            if paused and not canary:
                return self._send_json(503, {"error": "model maintenance"})
            poll = select.poll()
            poll.register(self.connection, getattr(select, "POLLRDHUP", 0) | select.POLLHUP | select.POLLERR)
            try:
                with gate.request(self.worker, size, lambda: bool(poll.poll(0)), self.account) as ticket:
                    ticket.probe = canary
                    body = self.rfile.read(size)
                    if len(body) != size:
                        raise Rejected(400, "incomplete request body")
                    try:
                        payload = json.loads(body)
                    except ValueError as exc:
                        raise Rejected(400, "invalid JSON") from exc
                    if not isinstance(payload, dict) or payload.get("model") != MODEL:
                        raise Rejected(400, f"expected JSON for {MODEL}")
                    if self.meter:
                        self.signature = hash(body)
                    target = probe.detect()
                    if not target["online"]:
                        probe.invalidate()
                        raise Rejected(502, "inference backend unavailable")

                    def choose(eligible):
                        return router.acquire(self.path, payload, healthy_ports=eligible, raw_len=size,
                                              headers=self.headers)

                    lease = gate.acquire(ticket, payload, target["ports"], choose, probe=probe)
                    try:
                        self._forward(lease, self.meter.prepare(body, payload) if self.meter else body)
                    finally:
                        router.release(lease, ok=200 <= self.status_code < 300 and not self.incomplete)
            except Rejected as exc:
                if exc.status == 499:
                    self.status_code = 499
                    self.close_connection = True
                    return
                self.overloaded = exc.status == 429
                self._send_json(exc.status, {"error": str(exc)})
            except RecursionError:
                self._send_json(400, {"error": "JSON nesting too deep"})

        def _forward(self, lease, body):
            # The backend might have started generation even if no headers arrived.
            # Use a fresh loopback socket and never replay the POST on another port.
            conn = http.client.HTTPConnection("127.0.0.1", lease.port, timeout=15)
            try:
                conn.connect()
                conn.sock.settimeout(1800)
                conn.request("POST", self.path, body, {"Content-Type": "application/json", "Connection": "close"})
                with conn.getresponse() as response:
                    self._relay(response, lease)
            except (OSError, http.client.HTTPException):
                probe.invalidate()
                if not self.status_code:
                    self._send_json(502, {"error": "backend unavailable or outcome unknown"})
                else:
                    # Headers are committed. No second status or successful final
                    # chunk after an interrupted stream.
                    self.close_connection = True
                    self.status_code = 502
            finally:
                conn.close()

        def _relay(self, response, lease):
            sse = response.headers.get_content_type() == "text/event-stream" and 200 <= response.status < 300
            self.incomplete = sse
            chunked = self.request_version >= "HTTP/1.1" and response.status != 204
            self.send_response(response.status)
            for name, value in response.getheaders():
                if name.lower() not in dp.HOP_HEADERS:
                    self.send_header(name, value)
            self.send_header("X-HF-Backend-Port", str(lease.port))
            self.send_header("X-HF-Route", lease.reason)
            if chunked:
                self.send_header("Transfer-Encoding", "chunked")
            self._write_connection_headers(chunked and self._client_wants_keep_alive())
            self.end_headers()
            tail = b""
            chunks = self.meter.chunks(response, sse) if self.meter else iter(lambda: response.read1(65536), b"")
            for data in chunks:
                if sse:
                    tail = (tail + data)[-128:]
                if chunked:
                    self.wfile.write(f"{len(data):x}\r\n".encode() + data + b"\r\n")
                else:
                    self.wfile.write(data)
            if response.length or (sse and not re.search(rb"(?:^|\n)data: *\[DONE\]\r?\n\r?\n\s*\Z", tail)):
                raise http.client.IncompleteRead(b"")
            if chunked:
                self.wfile.write(b"0\r\n\r\n")
            self.incomplete = False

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
    with server(PORTS[mode], key, listen=port, host=host, binding=binding, office=company.installed(), worker_key=workers,
                proxy_token=proxy_key(), **gate_options(mode, cfg)) as api:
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
