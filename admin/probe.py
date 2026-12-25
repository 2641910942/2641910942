"""Readiness, auth and synchronized end-to-end SSE latency checks. No prompts or keys logged."""
import argparse
from concurrent.futures import ThreadPoolExecutor, wait
import http.client
import json
import math
from pathlib import Path
import statistics
import threading
import time

from admin import access
from llm.deepseek1214 import engine_metrics
from admin import settings
from admin.gateway import read_key
from llm.deepseek1214.runtime import MODEL, PORTS, require


def get(port, path, key=None, host="127.0.0.1"):
    conn = http.client.HTTPConnection(host, port, timeout=5)
    try:
        conn.request("GET", path, headers={"Authorization": "Bearer " + key} if key else {})
        r = conn.getresponse()
        return r.status, r.read()
    finally:
        conn.close()


def ready(ports, key, api=8000, host="127.0.0.1"):
    for port in ports:
        require(get(port, "/health")[0] == 200, f"unhealthy backend {port}")
        status, body = get(port, "/v1/models")
        require(status == 200 and json.loads(body)["data"][0]["id"] == MODEL, f"wrong model on {port}")
    require(get(api, "/v1/models", host=host)[0] == 401, "API permits unauthenticated requests")
    require(get(api, "/v1/models", "invalid", host)[0] == 401, "API accepts wrong key")
    status, body = get(api, "/v1/models", key, host)
    require(status == 200 and [x["id"] for x in json.loads(body)["data"]] == [MODEL], "wrong API model")


class ProbeFailure(ValueError):
    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


def chat(prompt, key, n=128, port=8000, barrier=None, host="127.0.0.1", *, maintenance=False):
    conn = http.client.HTTPConnection(host, port, timeout=1800)
    body = json.dumps(dict(model=MODEL, stream=True, max_tokens=n, stream_options={"include_usage": True},
                           messages=[dict(role="user", content=prompt)]), ensure_ascii=False).encode()
    headers = {"Content-Type": "application/json"}
    if key:
        headers["Authorization"] = "Bearer " + key
    if maintenance:
        headers["X-HF-Probe"] = settings.probe_nonce()
        require(headers["X-HF-Probe"], "missing controller maintenance marker")
    if barrier:
        barrier.wait(timeout=30)
    start = time.monotonic()
    first = None
    usage = {}
    count = 0
    done = False
    try:
        conn.request("POST", "/v1/chat/completions", body, headers)
        res = conn.getresponse()
        if res.status != 200:
            raise ProbeFailure(f"http_{res.status}")
        if "text/event-stream" not in res.getheader("Content-Type", ""):
            raise ProbeFailure("non_sse")
        for line in res:
            if not line.startswith(b"data:"):
                continue
            data = line[5:].strip()
            if data == b"[DONE]":
                done = True
                break
            item = json.loads(data)
            require("error" not in item and item.get("model", MODEL) == MODEL, "stream error or wrong model")
            usage = item.get("usage") or usage
            for choice in item.get("choices") or []:
                delta = choice.get("delta") or {}
                piece = delta.get("content") or delta.get("reasoning_content") or delta.get("reasoning")
                if piece:
                    first = first or time.monotonic()
                    count += len(piece)
        if not first or not count or not done:
            raise ProbeFailure("incomplete")
        end = time.monotonic()
        details = usage.get("prompt_tokens_details") or {}
        return {"prompt_tokens": usage.get("prompt_tokens"), "generated": usage.get("completion_tokens"),
                "cached": details.get("cached_tokens", usage.get("cached_tokens")), "ttft_s": first - start, "elapsed_s": end - start, "characters": count,
                "backend": res.getheader("X-HF-Backend-Port"), "start": start, "end": end}
    finally:
        conn.close()


def smoke(mode, key, wait, backends_only=False, *, maintenance=False):
    host, port_api = access.check_local(access.load()["base"])
    deadline = time.monotonic() + wait
    while True:
        try:
            ready(PORTS[mode], key, port_api, host)
            break
        except (OSError, http.client.HTTPException, ValueError, IndexError, KeyError):
            if time.monotonic() >= deadline:
                raise
            time.sleep(5)
    prompt = "Reply with the word READY only."
    for port in PORTS[mode]:
        chat(prompt, None, port=port)
    if not backends_only:
        print("Authenticated SSE OK", mode, chat(prompt, key, port=port_api, host=host, maintenance=maintenance))


def sample_load(mode, jobs, started):
    """Observed peaks across the host during the batch. Missing samples stay unknown."""
    active = []
    running = []
    waiting = []
    while wait(jobs, timeout=0.25).not_done:
        live = settings.live_gateway()
        gate = live.get("admission")
        if gate and live.get("mode") == mode and live["time"] >= started:
            running.append(gate["running"])
            waiting.append(gate["waiting"])
        counts = [engine_metrics.metrics(port).get("active_requests") for port in PORTS[mode]]
        if None not in counts:
            active.append(sum(counts))
    return dict(engine_peak=max(active, default=None), gateway_peak=max(running, default=None),
                queue_peak=max(waiting, default=None))


def batch(mode, key, concurrency, corpus, run_id, phase):
    host, port_api = access.check_local(access.load()["base"])
    barrier = threading.Barrier(concurrency)
    started = time.time()
    clock = time.monotonic()
    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        jobs = [pool.submit(chat, f"Work item {run_id}-{i}.\n{corpus}\nSummarize in 80 words.",
                            key, 256, port_api, barrier, host) for i in range(concurrency)]
        peaks = sample_load(mode, jobs, started)
        wall = time.monotonic() - clock
        rows, failures = [], {}
        for job in jobs:
            try:
                row = job.result()
                if not all(type(row[k]) is int and row[k] > 0 for k in ("generated", "prompt_tokens")):
                    raise ProbeFailure("missing_usage")
                rows.append(row)
                continue
            except ProbeFailure as exc:
                reason = exc.reason
            except (TimeoutError, threading.BrokenBarrierError):
                reason = "timeout"
            except (http.client.IncompleteRead, ConnectionResetError):
                reason = "incomplete"
            except (OSError, http.client.HTTPException):
                reason = "transport"
            except (ValueError, TypeError, KeyError, AttributeError):
                reason = "invalid_response"
            failures[reason] = failures.get(reason, 0) + 1
    t = sorted(r["ttft_s"] for r in rows)
    valid = len(rows)
    print(json.dumps(dict(mode=mode, phase=phase, run=run_id, concurrency=concurrency, **peaks,
                          attempted=concurrency, successful=valid, failed=concurrency-valid, failures=failures,
                          p50_ttft_s=statistics.median(t) if t else None,
                          p95_ttft_s=t[math.ceil(.95 * valid) - 1] if t else None,
                          wall_s=wall, e2e_output_tps=sum(r["generated"] for r in rows) / wall,
                          requests_s=valid / wall, rows=rows)), flush=True)
    if failures:
        raise SystemExit("Batch failed, results written. Stop before raising concurrency.")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("mode", choices=PORTS)
    ap.add_argument("--backends-only", action="store_true")
    ap.add_argument("--maintenance-probe", action="store_true")
    ap.add_argument("--wait", type=int, default=0)
    ap.add_argument("--corpus", type=Path)
    ap.add_argument("--concurrency", type=int, choices=[1, 4, 8, 16, 24, 32, 40, 48, 56, 64], default=1)
    ap.add_argument("--run-id", default="01")
    args = ap.parse_args()
    key = read_key()
    if args.corpus:
        host, port_api = access.check_local(access.load()["base"])
        ready(PORTS[args.mode], key, port_api, host)
        corpus = args.corpus.read_text()
        for phase in ("first", "repeat"):
            batch(args.mode, key, args.concurrency, corpus, args.run_id, phase)
    else:
        smoke(args.mode, key, args.wait, args.backends_only, maintenance=args.maintenance_probe)
