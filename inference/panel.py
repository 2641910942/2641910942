"""Local administration UI and telemetry. No root privileges or shell commands from HTTP."""
import csv
import hmac
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import threading
import time
from urllib.parse import urlsplit

import access
import settings as s
from runtime import PORTS, GIB

HTML = Path(__file__).parent / "dashboard/index.html"
FIELDS = ("prefill_tokens_total", "generated_tokens_total", "total_kv_tokens", "free_kv_tokens",
          "cached_kv_tokens", "host_cache_memory_bytes", "cache_hits_total", "cache_lookups_total",
          "requests_completed_total", "requests_failed_total", "requests_cancelled_total",
          "active_requests", "pending_requests", "cache_reused_tokens_total")


def read_json(path):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {}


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


def gpus():
    fields = "index,name,utilization.gpu,temperature.gpu,memory.used,memory.total,power.draw"
    try:
        out = subprocess.check_output(["nvidia-smi", "--query-gpu=" + fields, "--format=csv,noheader,nounits"],
                                      text=True, timeout=3, stderr=subprocess.DEVNULL)
        rows = []
        for row in csv.reader(out.splitlines(), skipinitialspace=True):
            vals = [float(x) if re.fullmatch(r"\d+(?:\.\d+)?", x) else None for x in row[2:]]
            rows.append(dict(index=int(row[0]), name=row[1], **dict(zip(("util", "temp", "used", "total", "power"), vals))))
        return rows
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        return []


def host():
    mem = {k: round(int(v) / 2**20, 1) for k, v in re.findall(
        r"^(MemTotal|MemAvailable|SwapTotal|SwapFree):\s+(\d+)", Path("/proc/meminfo").read_text(), re.M)}
    worker = Path("/sys/fs/cgroup/hfworkers.slice/memory.current")
    try:
        used = round(int(worker.read_text()) / GIB, 2)
    except (OSError, ValueError):
        used = None
    return dict(total=mem["MemTotal"], free=mem["MemAvailable"], swap=round(mem["SwapTotal"]-mem["SwapFree"], 1),
                workers=used)


def aggregate(samples, previous, now):
    """Count only once per engine, including the initial counters. A reset starts a new interval."""
    state = dict(previous.get("ports", {}))
    lifetime = previous.get("tokens")
    rates = {"prefill": 0, "generated": 0}
    continuous = bool(samples)
    for port, cur in samples.items():
        if "generated_tokens_total" not in cur or "prefill_tokens_total" not in cur:
            continuous = False
            continue
        old = state.get(str(port), {})
        elapsed = now - old.get("time", now)
        reset = any(cur[key + "_tokens_total"] < old.get(key, 0) for key in rates)
        if reset or not 0 < elapsed < 20:
            continuous = False
        current = {"time": now}
        for key in rates:
            current[key] = cur[key + "_tokens_total"]
            delta = current[key] - (0 if reset else old.get(key, 0))
            if key == "generated":
                lifetime = (lifetime or 0) + delta
            if elapsed > 0:
                rates[key] += delta / elapsed
        state[str(port)] = current

    def total(name):
        if samples and all(name in m for m in samples.values()):
            return sum(m[name] for m in samples.values())
        return None

    hits, queries = total("cache_hits_total"), total("cache_lookups_total")
    mem = total("host_cache_memory_bytes")
    return dict(time=now, ports=state, tokens=lifetime,
                prefill=round(rates["prefill"], 1) if continuous else None,
                decode=round(rates["generated"], 1) if continuous else None,
                hit=round(100 * hits / queries, 2) if queries and hits is not None else None,
                ramUsed=round(mem / GIB, 2) if mem is not None else None,
                kv=total("total_kv_tokens"), kvFree=total("free_kv_tokens"), retained=total("cached_kv_tokens"),
                reused=total("cache_reused_tokens_total"), active=total("active_requests"),
                queued=total("pending_requests"), complete=total("requests_completed_total"),
                failed=total("requests_failed_total"), cancelled=total("requests_cancelled_total"))


class Collector:
    def __init__(self, db):
        self.db = db
        self.latest = {}
        with sqlite3.connect(db) as cx:
            cx.execute("CREATE TABLE IF NOT EXISTS history (ts INTEGER PRIMARY KEY, data TEXT NOT NULL)")
            last = cx.execute("SELECT data FROM history ORDER BY ts DESC LIMIT 1").fetchone()
            self.previous = json.loads(last[0]) if last else {}

    def sample(self):
        now = int(time.time())
        live = read_json(s.LIVE)
        if now - live.get("time", 0) > 6:
            live = {}
        mode = live.get("mode")
        data = {p: metrics(p) for p in PORTS.get(mode, ())}
        row = aggregate(data, self.previous, now)
        row.update(mode=mode, tcp=live.get("tcp"), workers=live.get("workers"), inflight=live.get("active"),
                   engines=[dict(port=p, ok="generated_tokens_total" in m, metrics=m) for p, m in data.items()])
        row["online"] = bool(data) and all(e["ok"] for e in row["engines"])
        with sqlite3.connect(self.db) as cx:
            cx.execute("INSERT OR REPLACE INTO history VALUES (?,?)", (now, json.dumps(row)))
            cx.execute("DELETE FROM history WHERE ts < ?", (now - 86400,))
        self.previous = row
        self.latest = dict(row, gpus=gpus(), host=host(), peers=live.get("peers", []),
                           since=live.get("since"))

    def run(self):
        while True:
            start = time.monotonic()
            try:
                self.sample()
            except Exception as exc:
                print("Sample error", type(exc).__name__, flush=True)
            time.sleep(max(1, 5 - (time.monotonic() - start)))

    def view(self, span):
        now = int(time.time())
        with sqlite3.connect(self.db) as cx:
            points = cx.execute("""SELECT max(ts), avg(json_extract(data,'$.prefill')),
                avg(json_extract(data,'$.decode')), avg(json_extract(data,'$.tcp')),
                avg(json_extract(data,'$.hit')) FROM history WHERE ts>=? GROUP BY ts/? ORDER BY 1""",
                                (now - span, max(5, span // 120))).fetchall()
        live = read_json(s.LIVE)
        current = access.snapshot(live) if now - live.get("time", 0) <= 6 else None
        pending = read_json(s.JOB)
        age = now - pending.get("at", now) if isinstance(pending, dict) else 0
        return dict(self.latest, access=current, history=points, config=s.load(), job=read_json(s.RESULT),
                    pending=s.JOB.exists(), pendingAge=age, stale=now - self.latest.get("time", 0) > 15)


def server(collector, key, port=8787):
    if not re.fullmatch("[0-9a-f]{64}", key):
        raise ValueError("A separate management key is required")
    submitting = threading.Lock()

    def access_job(req, latest):
        live = read_json(s.LIVE)
        before = access.snapshot(live)
        if (not before or req["before"] != before or live["mode"] != latest["mode"]
                or time.time() - live["time"] > 6):
            raise ValueError("网关配置已变化或未就绪，请刷新")
        if req["action"] == "test":
            return dict(action="test", before=before)
        if req["action"] != "access":
            raise ValueError("未知操作")
        cfg = access.validate(req["access"])
        secret = req["newKey"]
        if type(secret) is not str:
            raise ValueError("密钥格式无效")
        if secret:
            access.validate_key(secret)
            if hmac.compare_digest(secret, key):
                raise ValueError("不能使用管理密钥")
        if cfg["base"] != before["base"]:
            host, _ = access.check_local(cfg["base"], free=True)
            if host != "127.0.0.1" and req.get("allowLan") is not True:
                raise ValueError("请确认仅在受信任的内网中开放服务")
        return dict(action="access", before=before, access=cfg,
                    allowLan=req.get("allowLan") is True, channel=access.handoff(secret) if secret else "")

    class Handler(BaseHTTPRequestHandler):
        timeout = 15

        def log_message(self, *_args):
            pass

        def reply(self, value, code=200, html=False):
            body = value if html else json.dumps(value, allow_nan=False).encode()
            self.send_response(code)
            self.send_header("Content-Type", ("text/html" if html else "application/json") + "; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Content-Security-Policy", "default-src 'self'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'")
            self.end_headers()
            self.wfile.write(body)

        def authorized(self):
            header = self.headers.get("Authorization", "")
            return header.isascii() and hmac.compare_digest(header, "Bearer " + key)

        def do_GET(self):
            url = urlsplit(self.path)
            if url.path in ("/", "/demo"):
                page = HTML.read_bytes()
                if url.path == "/":
                    page = page.replace(b'data-mode="demo"', b'data-mode="login"', 1)
                return self.reply(page, html=True)
            if not self.authorized():
                return self.reply({"error": "需要独立管理密钥"}, 401)
            if url.path != "/api/state":
                return self.reply({}, 404)
            self.reply(collector.view({"span=3600": 3600, "span=86400": 86400}.get(url.query, 300)))

        def do_POST(self):
            if not self.authorized():
                return self.reply({}, 401)
            if self.path not in ("/api/apply", "/api/access") or self.headers.get("Content-Type") != "application/json":
                return self.reply({}, 400)
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 1 <= length <= 4096:
                    raise ValueError("无效请求")
                req = json.loads(self.rfile.read(length))
                with submitting:
                    latest = collector.latest
                    if not latest.get("online") or time.time() - latest["time"] > 15:
                        raise ValueError("服务未就绪或数据过期")
                    if s.JOB.exists() or read_json(s.RESULT).get("status") == "running":
                        return self.reply({"error": "已有操作进行中"}, 409)
                    if req["from"] != latest["mode"]:
                        return self.reply({"error": "模式已变化，请刷新"}, 409)
                    if self.path == "/api/access":
                        job = access_job(req, latest)
                    else:
                        mode, cfg = req["mode"], s.validate(req["config"])
                        if s.budget(mode, cfg, latest["host"]["total"]) < (192 if mode == "tp8" else 256):
                            raise ValueError("主机内存余量不足")
                        old = s.load()
                        if req["before"] != old:
                            return self.reply({"error": "配置已变化，请刷新"}, 409)
                        job = dict(mode=mode, config=cfg, before=old)
                    s.write_json(s.JOB, dict(job, source=latest["mode"], at=time.time()), 0o600)
                self.reply({"ok": True}, 202)
            except (KeyError, TypeError, UnicodeError, json.JSONDecodeError, RecursionError):
                self.reply({"error": "无效的请求参数"}, 400)
            except ValueError as exc:
                self.reply({"error": str(exc)}, 400)
            except (OSError, subprocess.SubprocessError):
                self.reply({"error": "主机无法核对网卡或提交变更，请检查面板服务"}, 503)

    return ThreadingHTTPServer(("127.0.0.1", port), Handler)


if __name__ == "__main__":
    admin = (Path(os.environ["CREDENTIALS_DIRECTORY"]) / "panel.key").read_text().strip()
    collector = Collector(s.QUEUE / "history.sqlite")
    with server(collector, admin) as httpd:
        threading.Thread(target=collector.run, daemon=True).start()
        httpd.serve_forever()
