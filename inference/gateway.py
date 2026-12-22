"""Private, single-model Chat Completions API. Put TLS ingress in front."""
import io
import json
from pathlib import Path
import re
import sys
import threading

from runtime import MODEL, PORTS
from sources import UP

sys.path.insert(0, str(UP / "deploy"))
import standalone_4x2_router as upstream
import tf500_dual_proxy as dp

KEY = Path("/srv/hf/secrets/api.key")
MAX_BYTES = 16 * 1024 * 1024


def read_key(path=KEY):
    value = path.read_text(encoding="ascii").strip()
    if path.stat().st_mode & 0o007 or not re.fullmatch(r"[a-f0-9]{64}", value):
        raise ValueError("Generate a private 256-bit hex API key; check permissions")
    return value


class ModelProbe(dp.BackendModeProbe):
    def _probe_models(self, port, auth_key=None):
        ok, name = super()._probe_models(port, auth_key)
        return ok and name == MODEL, name


def server(ports, key, listen=8000, limit=32):
    if not key:
        raise ValueError("Missing API key")
    probe = ModelProbe(host="127.0.0.1", tp8_port=0, hf_ports=ports, cache_ttl_s=2)
    router = dp.HyperFlareDualRouter(ports=ports, max_inflight=limit // len(ports))
    probe.on_backend_switch(router.reset)
    tokens = threading.BoundedSemaphore(limit)
    base = upstream.make_streaming_router_handler(probe, router, api_key=key)

    class Handler(base):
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
            if not tokens.acquire(blocking=False):
                return self._send_json(429, {"error": "at capacity"})
            try:
                data = self.rfile.read(size)
                try:
                    obj = json.loads(data)
                except (ValueError, RecursionError):
                    obj = None
                if len(data) != size or not isinstance(obj, dict) or obj.get("model") != MODEL:
                    return self._send_json(400, {"error": f"expected JSON for {MODEL}"})
                # The upstream handler parses the original body to derive prefix affinity.
                original, self.rfile = self.rfile, io.BytesIO(data)
                try:
                    return super()._handle()
                finally:
                    self.rfile = original
            finally:
                tokens.release()

    return upstream.StreamingRouterHTTPServer(("127.0.0.1", listen), Handler)


if __name__ == "__main__":
    with server(PORTS[sys.argv[1]], read_key()) as api:
        api.serve_forever()
