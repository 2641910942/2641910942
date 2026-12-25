"""Bounded admission for the 1214 gateway. No request bodies or credentials in telemetry."""
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
import threading
import time

import engine_metrics
import settings

CONTEXT = 1 << 20
MAX_BUFFERED = 384 << 20
FRESH_SECONDS = 6
PRIORITY_SECONDS = 15


class Rejected(Exception):
    def __init__(self, status, reason):
        super().__init__(reason)
        self.status = status


def estimate(payload, size):
    """Charge the whole wire payload, chat framing and output allowance. Never edit the request."""
    replies = [payload.get(k) for k in ("max_tokens", "max_completion_tokens")]
    # The pinned 1214 recipes do not set max_new_tokens. Helios defaults to the
    # remaining context, so a short prompt alone is not a bounded-output request.
    output = max((n for n in replies if type(n) is int and n > 0), default=CONTEXT)
    messages = payload.get("messages")
    framing = 512 + (16 * len(messages) if isinstance(messages, list) else 0)
    return min(CONTEXT, size + framing + output)


@dataclass(eq=False)
class Ticket:
    worker: bool
    size: int
    disconnected: Callable[[], bool]
    tokens: int = 0
    ports: tuple = ()
    entered: float = 0
    started: float = 0
    probe: bool = False


class Admission:
    def __init__(self, ports, limit, workers, queue_limit, api_wait, worker_wait):
        self.ports = tuple(ports)
        ceiling = 2 * settings.TP4.concurrency if len(ports) == 2 else max(settings.TP8)
        self.limit = min(limit, ceiling)
        self.per_port = (self.limit + len(ports) - 1) // len(ports)
        self.workers = workers
        self.queue_limit = queue_limit
        self.wait = (api_wait, worker_wait)
        self.condition = threading.Condition()
        self.samples = {}
        self.running = {}  # ticket -> engine port
        self.waiting = []
        self.buffered = self.readers = 0
        self.rejected = self.expired = self.cancelled = 0

    @contextmanager
    def request(self, worker, size, disconnected):
        # Include uploads in these limits, before decoding or holding a large JSON document.
        with self.condition:
            if self.buffered + size > MAX_BUFFERED or self.readers >= self.limit + self.queue_limit:
                self.rejected += 1
                raise Rejected(429, "gateway capacity reached")
            self.buffered += size
            self.readers += 1
        ticket = Ticket(worker, size, disconnected)
        try:
            yield ticket
        finally:
            with self.condition:
                self.buffered -= size
                self.readers -= 1
                self.running.pop(ticket, None)
                self.condition.notify_all()

    def update(self, port, row, sampled):
        total, free, cached = (row.get(k, 0) for k in ("total_kv_tokens", "free_kv_tokens", "cached_kv_tokens"))
        if total <= 0 or "free_kv_tokens" not in row or not 0 <= free <= total or not 0 <= cached <= total:
            return
        # A retiring slot cannot be reused yet. Running requests already count
        # against this limit, so a gauge of just the free slots would double-charge.
        with self.condition:
            if "active_requests" in row and "free_request_slots" in row:
                slots = min(self.per_port, row["active_requests"] + row["free_request_slots"])
            else:
                previous = self.samples.get(port)
                slots = min(32, previous[3] if previous else self.per_port)
            self.samples[port] = (sampled, total, min(total, free + cached), slots)
            self.condition.notify_all()

    def monitor(self, stop):
        while not stop.is_set():
            for port in self.ports:
                sampled = time.monotonic()
                self.update(port, engine_metrics.metrics(port), sampled)
            stop.wait(1)

    def _pools(self, now):
        pools = {}
        for port in self.ports:
            active = [t for t, p in self.running.items() if p == port]
            reserved = sum(t.tokens for t in active)
            sampled, total, usable, slots = self.samples.get(port, (0, 0, 0, 0))
            fresh = total > 0 and now - sampled <= FRESH_SECONDS
            # TP4 has two independent pools. Never lend unused capacity across them.
            ceiling = (24 if len(self.ports) == 1 else 8) * CONTEXT
            budget = min(ceiling, total * 8 // 10) if total else ceiling
            if not fresh:
                slots = min(slots if total else self.per_port, 32)
                budget = min(budget, (16 if len(self.ports) == 1 else 4) * CONTEXT)
            available = budget - reserved
            if total:
                # Expiration may tighten a limit but cannot turn a full pool into
                # an empty one. Keep the last pressure reading until a new sample.
                # Checkpoint pages may be evicted. Debit admissions newer than the scrape
                # separately, without subtracting every running context from free twice.
                recent = sum(t.tokens for t in active if t.started >= sampled)
                available = min(available, usable - total // 10 - recent)
            pools[port] = dict(active=len(active), slots=slots, budget=budget, reserved=reserved,
                               available=max(0, available), fresh=fresh)
        return pools

    def _eligible(self, candidate, now):
        if len(self.running) >= self.limit:
            return ()
        pools = self._pools(now)
        workers_full = sum(t.worker for t in self.running) >= self.workers
        # Interactive requests take precedence for 15 s. Within a class the oldest
        # request that fits wins. An employee at its quota cannot block the main API.
        for t in sorted(self.waiting, key=lambda x: x.worker and now - x.entered < PRIORITY_SECONDS):
            if workers_full and t.worker:
                continue
            ports = tuple(p for p in t.ports if pools[p]["active"] < pools[p]["slots"]
                          and pools[p]["available"] >= t.tokens)
            if ports:
                return ports if t is candidate else ()
        return ()

    def acquire(self, ticket, payload, ports, choose):
        with self.condition:
            ticket.ports = tuple(p for p in ports if p in self.ports)
            if not ticket.ports:
                raise Rejected(503, "no healthy backend")
            ticket.tokens = estimate(payload, ticket.size)
            ticket.entered = ticket.entered or time.monotonic()
            deadline = ticket.entered + self.wait[ticket.worker]
            self.waiting.append(ticket)
            try:
                while True:
                    now = time.monotonic()
                    if not ticket.probe and settings.DRAIN.exists():
                        raise Rejected(503, "model maintenance")
                    if ticket.disconnected():
                        self.cancelled += 1
                        raise Rejected(499, "client disconnected")
                    if now >= deadline:
                        self.expired += 1
                        raise Rejected(429, "gateway queue timeout")
                    eligible = self._eligible(ticket, now)
                    if eligible:
                        lease = choose(eligible)
                        if lease.port not in eligible:
                            raise Rejected(503, "no eligible backend")
                        ticket.started = time.monotonic()
                        self.running[ticket] = lease.port
                        return lease
                    if len(self.waiting) > self.queue_limit:
                        self.rejected += 1
                        raise Rejected(429, "gateway queue full")
                    self.condition.wait(timeout=min(0.25, deadline - now))
            finally:
                self.waiting.remove(ticket)

    def snapshot(self):
        with self.condition:
            now = time.monotonic()
            return dict(running=len(self.running), limit=self.limit, workerRunning=sum(t.worker for t in self.running),
                        waiting=len(self.waiting), queueLimit=self.queue_limit, workerWaiting=sum(t.worker for t in self.waiting),
                        oldest=round(max((now - t.entered for t in self.waiting), default=0), 1),
                        apiWait=self.wait[0], workerWait=self.wait[1], rejected=self.rejected,
                        expired=self.expired, cancelled=self.cancelled, pools=self._pools(now))
