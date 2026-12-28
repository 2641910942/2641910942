"""Read selected gauges and counters from a loopback inference backend."""
from decimal import Decimal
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
    # These are global counters and gauges. A labelled series is not a total.
    values = {}
    for key, raw in re.findall(r"^flare_(\w+)[ \t]+([0-9]{1,20}(?:\.[0-9]{1,20})?(?:[eE][+-]?[0-9]{1,3})?)[ \t]*\r?$",
                               text, re.M):
        if key in FIELDS:
            value = Decimal(raw)
            if value <= 2**64 - 1 and value == value.to_integral_value():
                values[key] = int(value)
    return values
