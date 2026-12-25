"""Read selected gauges and counters from a loopback inference backend."""
import http.client
import re

FIELDS = ("prefill_tokens_total", "generated_tokens_total", "total_kv_tokens", "free_kv_tokens", "cached_kv_tokens",
          "device_kv_pages", "free_device_kv_pages", "host_kv_pages", "free_host_kv_pages", "kv_page_tokens",
          "host_cache_memory_bytes", "cache_hits_total", "cache_lookups_total",
          "requests_completed_total", "requests_failed_total", "requests_cancelled_total",
          "active_requests", "free_request_slots", "pending_requests", "cache_reused_tokens_total")


def metrics(port):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=1.5)
    try:
        conn.request("GET", "/metrics")
        res = conn.getresponse()
        return parse(res.read().decode()) if res.status == 200 else {}
    except (OSError, http.client.HTTPException, UnicodeError):
        return {}
    finally:
        conn.close()


def parse(text):
    return {k: int(v) for k, v in re.findall(r"^flare_(\w+)\s+(\d+)$", text, re.M) if k in FIELDS}
