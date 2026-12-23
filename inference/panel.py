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
from urllib.parse import parse_qs, urlsplit

import access
import panel_models
from engine_metrics import metrics
import settings as s
from settings import GIB, PORTS, host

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

    hits, queries = total("cache_hits_total"), total("cache_lookups_total")
    mem = total("host_cache_memory_bytes")
    return dict(time=now, ports=state, tokens=lifetime,
                prefill=round(rates["prefill"], 1) if continuous else None,
                decode=round(rates["generated"], 1) if continuous else None,
                hit=round(100 * hits / queries, 2) if queries and hits is not None else None,
                ramUsed=round(mem / GIB, 2) if mem is not None else None,
                kv=total("total_kv_tokens"), kvFree=total("free_kv_tokens"),
                reused=total("cache_reused_tokens_total"), active=total("active_requests"),
                queued=total("pending_requests"), complete=total("requests_completed_total"),
                failed=total("requests_failed_total"), cancelled=total("requests_cancelled_total"))


class Collector:
    def __init__(self, db):
        self.db = db
        self.latest = {}
        if db is None:
            return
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
        self.save(row)
        self.latest = dict(row, gpus=gpus(), host=host(), peers=live.get("peers", []))

    def save(self, row):
        now = row["time"]
        with closing(sqlite3.connect(self.db)) as cx, cx:
            cx.execute("INSERT OR REPLACE INTO history VALUES (?,?)", (now, json.dumps(row)))
            cx.execute("DELETE FROM history WHERE ts < ?", (now - 86400,))
        self.previous = row

    def run(self):
        while True:
            start = time.monotonic()
            try:
                self.sample()
            except Exception as exc:
                print("Sample error", type(exc).__name__, flush=True)
            time.sleep(max(1, 5 - (time.monotonic() - start)))

    def history(self, span, now):
        if self.db is None:
            return []
        with closing(sqlite3.connect(self.db)) as cx, cx:
            return cx.execute("""SELECT max(ts), avg(json_extract(data,'$.prefill')),
                avg(json_extract(data,'$.decode')), avg(json_extract(data,'$.tcp')),
                avg(json_extract(data,'$.hit')), max(json_extract(data,'$.tokens'))
                FROM history WHERE ts>=? GROUP BY ts/? ORDER BY 1""",
                                (now - span, max(5, span // 120))).fetchall()

    def view(self, span):
        now = int(time.time())
        points = self.history(span, now)
        current = access.snapshot(s.live_gateway())
        try:
            age = max(0, now - s.JOB.stat().st_mtime)
        except FileNotFoundError:
            age = None
        return dict(self.latest, access=current, history=points, config=s.load(), job=s.read_json(s.RESULT),
                    maintenance=s.DRAIN.exists(),
                    pending=age is not None, pendingAge=age, stale=now - self.latest.get("time", 0) > 15)


class Observer(Collector):
    """One private database per deployment. Share only the physical machine sample."""

    def __init__(self, directory, target, headers, machine=None):
        super().__init__(None if target.metrics == "none" else directory / target.history)
        self.target = target
        self.headers = headers
        self.machine = machine

    def sample(self):
        if self.headers is None:
            online, note, counters = False, "请检查该模型的独立凭据", {}
        else:
            online, note, counters = panel_models.probe(self.target, self.headers)
        now = int(time.time())
        row = dict(time=now, online=online, note=note)
        if self.db is not None:
            row.update(aggregate({self.target.port: counters}, self.previous, now))
            self.save(row)
        if self.machine is None:
            row = dict(row, gpus=gpus(), host=host())
        self.latest = row

    def view(self, span):
        now = int(time.time())
        latest = self.latest
        machine = self.machine.latest if self.machine else latest
        fresh = now - machine.get("time", 0) <= 15
        return dict(latest, history=self.history(span, now), access=self.target.address,
                    host=machine.get("host"), gpus=machine.get("gpus", []) if fresh else [],
                    stale=not fresh or now - latest.get("time", 0) > 15)


def server(collector, key, port=8787, *, extra=()):
    if not re.fullmatch("[0-9a-f]{64}", key):
        raise ValueError("A separate management key is required")
    submitting = threading.Lock()
    sources = {}
    catalog = []
    if collector is not None:
        from runtime import MODEL
        sources["native"] = collector
        catalog.append(dict(key="native", model=MODEL, managed=True))
    for observer in extra:
        target = observer.target
        sources[target.key] = observer
        catalog.append(dict(key=target.key, model=target.model, managed=False, metrics=target.metrics))
    default = next(iter(sources), None)

    def access_job(req, latest):
        live = s.live_gateway()
        before = access.snapshot(live)
        if not before or req["before"] != before or live["mode"] != latest["mode"]:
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
        access.check_binding(before, cfg, req.get("allowLan"))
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
            params = parse_qs(url.query, keep_blank_values=True)
            keys = params.get("target", [default])
            if len(keys) != 1 or keys[0] not in sources:
                return self.reply({"error": "模型未注册，请刷新页面核对清单"}, 404)
            span = {"3600": 3600, "86400": 86400}.get(params.get("span", [""])[0], 300)
            data = sources[keys[0]].view(span)
            self.reply(dict(data, target=keys[0], catalog=catalog))

        def do_POST(self):
            if not self.authorized():
                return self.reply({}, 401)
            if self.path not in ("/api/apply", "/api/access") or self.headers.get("Content-Type") != "application/json":
                return self.reply({}, 400)
            try:
                lengths = self.headers.get_all("Content-Length", [])
                if "Transfer-Encoding" in self.headers or len(lengths) != 1:
                    raise ValueError("请求长度无效")
                length = int(lengths[0])
                if not 1 <= length <= 4096:
                    raise ValueError("无效请求")
                req = json.loads(self.rfile.read(length), object_pairs_hook=panel_models.unique)
                if not isinstance(req, dict):
                    raise ValueError("无效的请求参数")
                # Legacy clients omit target only on a single, native installation.
                if collector is None or req.get("target", None if extra else "native") != "native":
                    return self.reply({"error": "仅允许修改明确选中的原生服务"}, 403)
                with submitting:
                    latest = collector.latest
                    if not latest.get("online") or time.time() - latest["time"] > 15:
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
                        s.check_budget(mode, cfg, latest["host"]["total"])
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
            except (OSError, subprocess.SubprocessError):
                self.reply({"error": "主机无法核对网卡或提交变更，请检查面板服务"}, 503)

    return ThreadingHTTPServer(("127.0.0.1", port), Handler)


def collectors(directory, admin):
    try:
        native, models = panel_models.load(panel_models.FILE)
    except FileNotFoundError:
        if panel_models.FILE.is_symlink():
            raise
        native, models = True, []
    collector = Collector(s.QUEUE / "history.sqlite") if native else None
    extra = []
    machine = collector
    for model in models:
        try:
            headers = model.headers(directory, admin)
        except (OSError, ValueError):
            # Never retry an authenticated service anonymously, or block other models.
            headers = None
        observer = Observer(s.QUEUE, model, headers, machine)
        extra.append(observer)
        if machine is None:
            machine = observer
    return collector, extra


if __name__ == "__main__":
    directory = Path(os.environ["CREDENTIALS_DIRECTORY"])
    admin = (directory / "panel.key").read_text().strip()
    collector, extra = collectors(directory, admin)
    with server(collector, admin, extra=extra) as httpd:
        for source in [collector, *extra]:
            if source is not None:
                threading.Thread(target=source.run, daemon=True).start()
        httpd.serve_forever()
