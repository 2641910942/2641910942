"""Collect final OpenAI usage without persisting request or response content."""
from collections import Counter, deque
import json
import sqlite3
import threading
import time

from admin.company import effective

MAX_JSON = 8 << 20


class Meter:
    def __init__(self):
        self.usage = None
        self.hide = False
        self.partial = bytearray()

    def prepare(self, body, payload):
        options = payload.get("stream_options") or {}
        if payload.get("stream") is True and isinstance(options, dict) and not options.get("include_usage"):
            # Helios sends usage as a separate final event only when explicitly requested.
            self.hide = True
            return json.dumps(payload | {"stream_options": options | {"include_usage": True}},
                              ensure_ascii=False, separators=(",", ":")).encode("utf-8", "backslashreplace")
        return body

    def parse(self, data):
        try:
            doc = json.loads(data)
            usage = doc["usage"]
            cached = (usage.get("prompt_tokens_details") or {}).get("cached_tokens", usage.get("cached_tokens", 0))
            values = (usage["prompt_tokens"], usage["completion_tokens"], cached)
            if all(type(v) is int and 0 <= v <= 2**31 for v in values) and cached <= values[0]:
                self.usage = values
            return self.hide and doc.get("choices") == []
        except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
            return False

    def chunks(self, response, sse):
        if not sse:
            while data := response.read1(65536):
                if len(self.partial) <= MAX_JSON:
                    self.partial.extend(data)
                yield data
            if len(self.partial) <= MAX_JSON:
                self.parse(self.partial)
            self.partial.clear()
            return
        # Read one SSE line at a time so split network packets never split usage.
        # Oversized lines stream through without retaining or parsing their content.
        suppress_blank = continued = False
        while line := response.readline(1 << 20):
            whole = not continued and line.endswith(b"\n")
            continued = not line.endswith(b"\n")
            if suppress_blank and line in (b"\n", b"\r\n"):
                suppress_blank = False
                continue
            suppress_blank = False
            if whole and line.startswith(b"data:") and b'"usage"' in line and self.parse(line[5:].strip()):
                suppress_blank = True
                continue
            yield line


class Monitor:
    """Rolling 60-second operational counters. Only daily totals reach disk."""

    def __init__(self, office, gate):
        self.office = office
        self.gate = gate
        self.lock = threading.Lock()
        self.refresh_lock = threading.Lock()
        self.events = {}
        self.dropped = 0
        office.init_usage()
        try:
            self.refresh()
        except (KeyError, TypeError, ValueError, OSError):
            # The primary management probe stays available. Managed requests
            # must successfully refresh the policy on every authentication.
            print("Company policy unavailable, managed access suspended", flush=True)

    def refresh(self):
        # Concurrent authentication and telemetry must not reapply an older revision.
        with self.refresh_lock:
            self.gate.configure(self.office.policy())

    def finish(self, who, status, incomplete, meter, signature):
        now = time.monotonic()
        with self.lock:
            events = self.events.setdefault(who, deque(maxlen=10000))
            events.append((now, status, signature))
        try:
            self.office.record(who, status, incomplete, meter.usage)
        except (sqlite3.Error, OSError):
            with self.lock:
                self.dropped += 1
            print("company usage write failed", flush=True)

    def snapshot(self):
        try:
            self.refresh()
        except (KeyError, TypeError, ValueError, OSError):
            return {"revision": None, "accounts": {}, "dropped": self.dropped}
        doc, active, waiting = self.gate.activity()
        now = time.monotonic()
        accounts = {}
        with self.lock:
            for who in active.keys() | waiting.keys() | self.events.keys():
                events = self.events.get(who)
                while events and events[0][0] <= now - 60:
                    events.popleft()
                if not events:
                    self.events.pop(who, None)
                    events = []
                rule = effective(doc, who)
                errors = sum(not 200 <= status < 300 for _, status, _ in events)
                repeats = max(Counter(sig for _, _, sig in events if sig is not None).values(), default=0)
                flags = []
                if len(events) >= rule["rate"]:
                    flags.append("高频")
                if errors >= rule["failures"]:
                    flags.append("错误集中")
                if repeats >= rule["failures"]:
                    flags.append("疑似重试")
                if waiting[who] and active[who] >= rule["base"]:
                    flags.append("并发拥堵")
                accounts[who] = dict(active=active[who], waiting=waiting[who], rpm=len(events), flags=flags,
                                     borrowed=max(0, active[who] - rule["base"]))
        return dict(revision=doc["revision"], accounts=accounts, dropped=self.dropped)
