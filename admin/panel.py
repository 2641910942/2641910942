"""Local administration UI and telemetry. No root privileges or shell commands from HTTP."""
from contextlib import closing
import csv
import hmac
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

from admin import access
from admin import client_keys
from admin import company
from llm.deepseek1214.engine_metrics import metrics
from admin import settings as s
from admin.settings import GIB, PORTS, host

HTML = Path(__file__).parent / "dashboard/index.html"


def gpus():
    fields = "index,name,utilization.gpu,temperature.gpu,memory.used,memory.total,power.draw"
    try:
        out = subprocess.check_output(["nvidia-smi", "--query-gpu=" + fields, "--format=csv,noheader,nounits"],
                                      text=True, timeout=3, stderr=subprocess.DEVNULL)
        rows = []
        for row in csv.reader(out.splitlines(), skipinitialspace=True):
            vals = [float(x) if re.fullmatch(r"\d+(?:\.\d+)?", x) else None for x in row[2:]]
            rows.append(dict(index=int(row[0]), name=row[1], **dict(zip(("util", "temp", "used", "total", "power"), vals, strict=True))))
        return rows
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        return []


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

    def tier(name):
        # Page sizes may differ across replicas. Never multiply cluster sums.
        capacity = occupied = 0
        for m in samples.values():
            pages, free = m.get(name), m.get("free_" + name)
            size = m.get("kv_page_tokens")
            if pages is None or free is None or free > pages or not size:
                return None, None
            capacity += pages * size
            occupied += (pages - free) * size
        return (capacity, occupied) if samples else (None, None)

    device, device_used = tier("device_kv_pages")
    extended, extended_used = tier("host_kv_pages")
    hits, queries = total("cache_hits_total"), total("cache_lookups_total")
    mem = total("host_cache_memory_bytes")
    return dict(time=now, ports=state, tokens=lifetime,
                prefill=round(rates["prefill"], 1) if continuous else None,
                decode=round(rates["generated"], 1) if continuous else None,
                hit=round(100 * hits / queries, 2) if queries and hits is not None else None,
                ramUsed=round(mem / GIB, 2) if mem is not None else None,
                deviceKv=device, deviceUsed=device_used, extendedKv=extended, extendedUsed=extended_used,
                cachedKv=total("cached_kv_tokens"),
                kv=total("total_kv_tokens"), kvFree=total("free_kv_tokens"),
                reused=total("cache_reused_tokens_total"), active=total("active_requests"),
                queued=total("pending_requests"), complete=total("requests_completed_total"),
                failed=total("requests_failed_total"), cancelled=total("requests_cancelled_total"))


class Collector:
    def __init__(self, db):
        self.db = db
        self.latest = {}
        with closing(sqlite3.connect(db)) as cx, cx:
            cx.execute("CREATE TABLE IF NOT EXISTS history (ts INTEGER PRIMARY KEY, data TEXT NOT NULL)")
            last = cx.execute("SELECT data FROM history ORDER BY ts DESC LIMIT 1").fetchone()
            self.previous = json.loads(last[0]) if last else {}

    def sample(self):
        now = int(time.time())
        live = s.live_gateway()
        mode = live.get("mode")
        data = {p: metrics(p) for p in PORTS.get(mode, ())}
        row = aggregate(data, self.previous, now)
        row.update(mode=mode, admission=live.get("admission"), tcp=live.get("tcp"), workers=live.get("workers"), inflight=live.get("active"),
                   engines=[dict(port=p, ok="generated_tokens_total" in m, metrics=m) for p, m in data.items()])
        row["online"] = bool(data) and all(e["ok"] for e in row["engines"])
        with closing(sqlite3.connect(self.db)) as cx, cx:
            cx.execute("INSERT OR REPLACE INTO history VALUES (?,?)", (now, json.dumps(row)))
            cx.execute("DELETE FROM history WHERE ts < ?", (now - 86400,))
        self.previous = row
        self.latest = dict(row, gpus=gpus(), host=host(), peers=live.get("peers", []))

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
        with closing(sqlite3.connect(self.db)) as cx, cx:
            points = cx.execute("""SELECT max(ts), avg(json_extract(data,'$.prefill')),
                avg(json_extract(data,'$.decode')), avg(json_extract(data,'$.tcp')),
                avg(json_extract(data,'$.hit')), max(json_extract(data,'$.tokens'))
                FROM history WHERE ts>=? GROUP BY ts/? ORDER BY 1""",
                                (now - span, max(5, span // 120))).fetchall()
        live = s.live_gateway()
        current = access.snapshot(live)
        try:
            age = max(0, now - s.JOB.stat().st_mtime)
        except FileNotFoundError:
            age = None
        return dict(self.latest, access=current, accessMode=live.get("mode"), clients=live.get("clients", []), history=points,
                    config=s.load(), job=s.read_json(s.RESULT),
                    maintenance=s.DRAIN.exists(),
                    pending=age is not None, pendingAge=age, stale=now - self.latest.get("time", 0) > 15)


def server(collector, key, port=8787, *, office=None):
    if not re.fullmatch("[0-9a-f]{64}", key):
        raise ValueError("A separate management key is required")
    submitting = threading.Lock()

    def access_job(req, latest):
        live = s.live_gateway()
        before = access.snapshot(live)
        if not before or req["before"] != before or live["mode"] != latest["mode"]:
            raise ValueError("网关配置已变化或未就绪，请刷新")
        if req["action"] == "test":
            return dict(action="test", before=before)
        if not before.get("revision"):
            raise ValueError("网关未加载密钥清单，请检查服务版本与文件权限")
        if req["action"] == "keys":
            fields = client_keys.operation(req)
            if bool(req.get("newKey")) != (fields["op"] in client_keys.ISSUE):
                raise ValueError("请核对密钥操作")
        elif req["action"] == "access":
            cfg = access.validate(req["access"])
            access.check_binding(before, cfg, req.get("allowLan"))
            fields = dict(access=cfg, allowLan=req.get("allowLan") is True)
        else:
            raise ValueError("未知操作")
        secret = req.get("newKey", "")
        if type(secret) is not str:
            raise ValueError("密钥格式无效")
        if secret:
            access.validate_key(secret)
            if hmac.compare_digest(secret, key):
                raise ValueError("不能使用管理密钥")
        return dict(action=req["action"], before=before, **fields, channel=access.handoff(secret) if secret else "")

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
            if url.path == "/api/company":
                if not office:
                    return self.reply({"error": "请先安装企业管理服务"}, 503)
                try:
                    return self.reply(office.report(s.live_gateway(), url.query.removeprefix("period=")))
                except (OSError, sqlite3.Error, KeyError, ValueError, TypeError):
                    return self.reply({"error": "无法读取员工用量或调度策略"}, 503)
            if url.path != "/api/state":
                return self.reply({}, 404)
            self.reply(collector.view({"span=3600": 3600, "span=86400": 86400}.get(url.query, 300)))

        def do_POST(self):
            if not self.authorized():
                return self.reply({}, 401)
            if self.path not in ("/api/apply", "/api/access", "/api/company") or self.headers.get("Content-Type") != "application/json":
                return self.reply({}, 400)
            try:
                lengths = self.headers.get_all("Content-Length", [])
                if "Transfer-Encoding" in self.headers or len(lengths) != 1:
                    raise ValueError("请求长度无效")
                length = int(lengths[0])
                if not 1 <= length <= 4096:
                    raise ValueError("无效请求")
                req = json.loads(self.rfile.read(length))
                with submitting:
                    if self.path == "/api/company":
                        if not office:
                            return self.reply({"error": "请先安装企业管理服务"}, 503)
                        return self.reply({"revision": office.edit(req, s.live_gateway())})
                    # Credential edits only depend on the live gateway. access_job
                    # also checks its fresh receipt, mode and configuration revision.
                    hot = self.path == "/api/access" and (
                        req["action"] == "keys" or
                        (req["action"] == "access" and req["access"]["base"] == req["before"]["base"]))
                    latest = s.live_gateway() if hot else collector.latest
                    if not latest or (not hot and (not latest.get("online") or time.time() - latest["time"] > 15)):
                        raise ValueError("服务未就绪或数据过期")
                    if s.DRAIN.exists():
                        return self.reply({"error": "主机处于维护状态，请先确认维护进度"}, 409)
                    if s.JOB.exists() or s.read_json(s.RESULT).get("status") == "running":
                        return self.reply({"error": "已有操作进行中"}, 409)
                    if req["from"] != latest["mode"]:
                        return self.reply({"error": "模式已变化，请刷新"}, 409)
                    if self.path == "/api/access":
                        job = access_job(req, latest)
                    else:
                        mode, cfg = req["mode"], req["config"]
                        s.check_host(mode, cfg, latest["host"])
                        old = s.load()
                        if req["before"] != old:
                            return self.reply({"error": "配置已变化，请刷新"}, 409)
                        s.check_change(latest["mode"], mode, old, cfg)
                        job = dict(mode=mode, config=cfg, before=old)
                    s.write_json(s.JOB, dict(job, source=latest["mode"], at=time.time()), 0o600)
                self.reply({"ok": True}, 202)
            except (KeyError, TypeError, UnicodeError, json.JSONDecodeError, RecursionError):
                self.reply({"error": "无效的请求参数"}, 400)
            except ValueError as exc:
                self.reply({"error": str(exc)}, 400)
            except (OSError, sqlite3.Error, subprocess.SubprocessError):
                self.reply({"error": "主机无法核对网卡或提交变更，请检查面板服务"}, 503)

    return ThreadingHTTPServer(("127.0.0.1", port), Handler)


if __name__ == "__main__":
    admin = (Path(os.environ["CREDENTIALS_DIRECTORY"]) / "panel.key").read_text().strip()
    collector = Collector(s.QUEUE / "history.sqlite")
    with server(collector, admin, office=company.installed()) as httpd:
        threading.Thread(target=collector.run, daemon=True).start()
        httpd.serve_forever()
