"""Settings shared by the API, runtime and the isolated administration service."""
from copy import deepcopy
import json
import os
from pathlib import Path
import re
import tempfile
import time
from typing import NamedTuple

ROOT = Path("/srv/hf")
CONFIG = ROOT / "config"
ACTIVE = CONFIG / "settings.json"
LIVE = ROOT / "telemetry/live.json"
QUEUE = ROOT / "panel"
JOB = QUEUE / "request.json"
RESULT = CONFIG / "result.json"
DRAIN = CONFIG / "drain"
CGROUP = Path("/sys/fs/cgroup/hfworkers.slice")
GIB = 1 << 30
PORTS = {"tp4": (30001, 30002), "tp8": (30000,)}
HEADROOM = {"tp4": 256, "tp8": 192}


class Profile(NamedTuple):
    concurrency: int
    speculative_tokens: int
    graph_budget: int
    mtp_budget: int


TP4 = Profile(16, 128, 64, 80)
TP8 = {p.concurrency: p for p in (
    Profile(32, 256, 96, 160),
    Profile(48, 320, 112, 240),
    Profile(64, 320, 112, 240),
)}
QUEUE_DEFAULTS = {"limit": 64, "queueLimit": 128, "apiWait": 120, "workerWait": 600}
DEFAULT = {
    **QUEUE_DEFAULTS,
    "tp8": {"capacity": 64, "cache": 1024, "reserve": 4.5, "policy": "balanced"},
    "tp4": {"cache": 384, "reserve": 2, "policy": "balanced"},
    "ram": 32, "cpu": 16, "jobs": 8,
}


def profile(mode, cfg):
    return TP8[cfg["tp8"]["capacity"]] if mode == "tp8" else TP4


def gateway_limit(mode, cfg):
    return min(cfg["limit"], len(PORTS[mode]) * profile(mode, cfg).concurrency)


def host():
    mem = {k: round(int(v) / 2**20, 1) for k, v in re.findall(
        r"^(MemTotal|MemAvailable):\s+(\d+)", Path("/proc/meminfo").read_text(), re.M)}
    worker = CGROUP / "memory.current"
    try:
        used = round(int(worker.read_text()) / GIB, 2)
    except (OSError, ValueError):
        used = None
    return dict(total=mem["MemTotal"], free=mem["MemAvailable"], workers=used)


def read_json(path):
    """Missing or incomplete telemetry is unavailable. Configuration errors must propagate."""
    try:
        data = json.loads(path.read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def live_gateway():
    data = read_json(LIVE)
    stamp = data.get("time")
    if type(stamp) not in (float, int) or not abs(time.time() - stamp) <= 6:
        return {}
    mode = data.get("mode")
    return data if isinstance(mode, str) and mode in PORTS else {}


def probe_nonce():
    """Manual maintenance markers never grant permission to run a canary."""
    try:
        nonce = DRAIN.read_text(encoding="ascii").strip()
    except (OSError, UnicodeError):
        return ""
    return nonce if re.fullmatch("[0-9a-f]{64}", nonce) else ""


def write_atomic(path, text, perm, *, owner=None, durable=True):
    """Prepare permissions before publishing a complete file in the same directory."""
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf-8", delete=False) as tmp:
        try:
            tmp.write(text)
            tmp.flush()
            if owner is not None:
                os.fchown(tmp.fileno(), owner.st_uid, owner.st_gid)
            os.fchmod(tmp.fileno(), perm)
            if durable:
                os.fsync(tmp.fileno())
            os.replace(tmp.name, path)
        except BaseException:
            Path(tmp.name).unlink(missing_ok=True)
            raise


def write_json(path, obj, perm=0o640, *, durable=True):
    write_atomic(path, json.dumps(obj, ensure_ascii=False, allow_nan=False), perm, durable=durable)


def validate(cfg):
    if not isinstance(cfg, dict) or cfg.keys() != DEFAULT.keys():
        raise ValueError("配置字段不完整")
    for field, low, high in (("ram", 8, 128), ("cpu", 1, 32), ("jobs", 1, 24),
                             ("limit", 1, 64), ("queueLimit", 0, 128), ("apiWait", 1, 600), ("workerWait", 1, 1800)):
        if type(cfg[field]) is not int or not low <= cfg[field] <= high:
            raise ValueError(f"{field} 超出范围")
    for mode, cap in (("tp8", 1024), ("tp4", 384)):
        item = cfg[mode]
        if not isinstance(item, dict) or item.keys() != DEFAULT[mode].keys():
            raise ValueError("实例配置无效")
        if mode == "tp8" and (type(item["capacity"]) is not int or item["capacity"] not in TP8):
            raise ValueError("TP8 核心并发规格应为 32、48 或 64")
        cache, reserve = item["cache"], item["reserve"]
        if type(cache) is not int or not 64 <= cache <= cap or cache % 32:
            raise ValueError("缓存量需按 32 GiB 步进，且不能超过当前模式上限")
        if type(reserve) not in (int, float) or not 1 <= reserve <= 8 or reserve % 0.5:
            raise ValueError("显存预留需在 1 至 8 GiB 之间，步进 0.5 GiB")
        if item["policy"] not in ("balanced", "throughput"):
            raise ValueError("未知调度策略")
    return cfg


def budget(mode, cfg, total=1536):
    validate(cfg)
    if mode not in ("tp4", "tp8"):
        raise ValueError("模式无效")
    used = (236.8 + cfg[mode]["cache"]) if mode == "tp8" else 2 * (216.8 + cfg[mode]["cache"])
    return round(total - used - cfg["ram"], 1)


def load():
    if not ACTIVE.exists():
        return deepcopy(DEFAULT)
    cfg = json.loads(ACTIVE.read_text())
    # Existing installations used an unversioned 32-slot TP8 artifact.
    if isinstance(cfg, dict) and isinstance(cfg.get("tp8"), dict) and "capacity" not in cfg["tp8"]:
        cfg["tp8"]["capacity"] = 32
    if isinstance(cfg, dict) and cfg.keys() == DEFAULT.keys() - QUEUE_DEFAULTS.keys():
        cfg.update(QUEUE_DEFAULTS)
    return validate(cfg)


def for_capacity(mode, capacity):
    cfg = load()
    if capacity is not None:
        if mode != "tp8" or type(capacity) is not int or capacity not in TP8:
            raise ValueError("Only TP8 supports 32, 48 or 64 slots")
        cfg[mode]["capacity"] = capacity
    return cfg


def check_budget(mode, cfg, total):
    if budget(mode, cfg, total) < HEADROOM[mode]:
        raise ValueError(f"主机内存不足，需预留 {HEADROOM[mode]} GiB")


def check_change(source, target, old, new):
    if source == target and old == new:
        raise ValueError("配置没有变化")
    if any(old[m] != new[m] for m in PORTS if m != target):
        raise ValueError("只允许编辑目标模式")
