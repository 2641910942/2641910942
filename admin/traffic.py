"""Connection accounting at the HTTP gateway. No request or response bodies."""
import collections
import threading
import time

from admin import settings


class Traffic:
    def __init__(self, gate=None, keys=None):
        self.gate = gate
        self.lock = threading.Lock()
        self.rows = collections.OrderedDict()
        self.started = time.time()
        self.keys = keys
        self.jobs = None
        self.monitor = None

    def change(self, peer, event, worker=None, code=0, duration=0, *, incomplete=False, client=None):
        now = time.time()
        key = (peer, client)
        with self.lock:
            if key not in self.rows:
                if len(self.rows) >= 512:
                    old = next((p for p, r in self.rows.items() if not r["tcp"] and not r["active"]), None)
                    if old is not None:
                        self.rows.pop(old)
                self.rows[key] = dict(ip=peer, client=client, tcp=0, active=0, requests=0, errors=0, incomplete=0,
                                       workers=0, last=now, kind="连接", latency=None)
            self.rows.move_to_end(key)
            row = self.rows[key]
            row["last"] = now
            if event in ("open", "close"):
                row["tcp"] += 1 if event == "open" else -1
            elif event == "start":
                row["requests"] += 1
                row["active"] += 1
                row["workers"] += int(worker)
                row["kind"] = "数字员工" if worker else "API"
            elif event == "end":
                row["active"] -= 1
                row["workers"] -= int(worker)
                row["errors"] += int(incomplete or not 200 <= code < 400)
                row["incomplete"] += int(incomplete)
                row["latency"] = round(duration, 3)

    def snapshot(self, mode):
        with self.lock:
            peers = [dict(row) for row in self.rows.values()]
        access, clients = self.keys.snapshot() if self.keys else (None, [])
        return dict(mode=mode, time=time.time(), since=self.started, peers=peers,
                    company=self.monitor.snapshot() if self.monitor else {},
                    access=access, clients=clients, jobs=self.jobs, admission=self.gate.snapshot() if self.gate else None,
                    **{k: sum(p[k] for p in peers) for k in ("tcp", "active", "workers")})

    def record(self, mode):
        while True:
            try:
                settings.write_json(settings.LIVE, self.snapshot(mode), durable=False)
            except OSError as exc:
                print("telemetry:", exc, flush=True)
            time.sleep(1)
