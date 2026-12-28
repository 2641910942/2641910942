"""Settings shared by the API, runtime and the isolated administration service."""
from copy import deepcopy
import json
import os
from pathlib import Path
import re
import tempfile
import time

from llm import deepseek1214 as model

ROOT = Path("/src/admin/data")
CONFIG = ROOT / "config"
ACTIVE = model.ROOT / "config/settings.json"
LIVE = ROOT / "telemetry/live.json"
QUEUE = ROOT / "panel"
JOB = QUEUE / "request.json"
RESULT = CONFIG / "result.json"
DRAIN = CONFIG / "drain"
CGROUP = Path("/sys/fs/cgroup/hfworkers.slice")
GIB = 1 << 30
PORTS, HEADROOM = model.PORTS, model.HEADROOM
TP4, TP8 = model.TP4, model.TP8
QUEUE_DEFAULTS = {"limit": 64, "queueLimit": 128, "apiWait": 120, "workerWait": 600}
DEFAULT = {
    **QUEUE_DEFAULTS,
    **model.DEFAULT,
    "ram": 32, "cpu": 16, "jobs": 8,
}


def profile(mode, cfg):
    return TP8[cfg["tp8"]["capacity"]] if mode == "tp8" else TP4


def gateway_limit(mode, cfg):
    return min(cfg["limit"], len(PORTS[mode]) * profile(mode, cfg).concurrency)


def node_memory(node):
    info = {k: int(v) / 2**20 for k, v in re.findall(r"(\w+):\s+(\d+) kB", (node / "meminfo").read_text())}
    return info["MemTotal"], info["MemFree"] + max(0, info["FilePages"] - info["Shmem"])


def worker_resident():
    # File pages already count as reclaimable in node_memory.
    try:
        stat = dict(line.split() for line in (CGROUP / "memory.stat").read_text().splitlines())
        return (int(stat["anon"]) + int(stat["shmem"])) / GIB
    except (OSError, KeyError, ValueError):
        return 0


def restart_memory(mode, sysfs=Path("/sys/devices/system/node"), cgroups=Path("/sys/fs/cgroup/system.slice")):
    """Credit only resident anonymous/shared pages of the engine being replaced."""
    try:
        nodes = sorted(sysfs.glob("node[0-9]*"))
        if [p.name for p in nodes] != ["node0", "node1"]:
            return []
        memory = [node_memory(p) for p in nodes]
        credit = [0, 0]
        if mode in PORTS:
            unit = f"hf-engine@{mode}.service/memory.numa_stat"
            for path in [cgroups / unit, *cgroups.glob("*/" + unit)]:
                if path.is_file():
                    for line in path.read_text().splitlines():
                        if line.split()[0] in ("anon", "shmem"):
                            for i, v in re.findall(r"N([01])=(\d+)", line):
                                credit[int(i)] += int(v) / GIB
                    break
        return [(total, min(total, free + credit[i])) for i, (total, free) in enumerate(memory)]
    except (OSError, KeyError, ValueError, IndexError):
        return []


def host():
    mem = {k: round(int(v) / 2**20, 1) for k, v in re.findall(
        r"^(MemTotal|MemAvailable):\s+(\d+)", Path("/proc/meminfo").read_text(), re.M)}
    worker = CGROUP / "memory.current"
    try:
        used = round(int(worker.read_text()) / GIB, 2)
    except (OSError, ValueError):
        used = None
    return dict(total=mem["MemTotal"], free=mem["MemAvailable"], workers=used,
                nodes=restart_memory(live_gateway().get("mode")), resident=worker_resident())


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
            if durable:
                directory = os.open(path.parent, os.O_DIRECTORY | os.O_RDONLY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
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
    model.validate(cfg)
    return cfg


def budget(mode, cfg, total=1536):
    validate(cfg)
    if mode not in ("tp4", "tp8"):
        raise ValueError("模式无效")
    used = model.memory_gib(mode, cfg)
    return round(total - used - cfg["ram"], 1)


def load():
    if not ACTIVE.exists():
        return deepcopy(DEFAULT)
    cfg = json.loads(ACTIVE.read_text())
    if isinstance(cfg, dict) and isinstance(cfg.get("tp4"), dict):
        cfg["tp4"].setdefault("dcp", False)
    # Existing installations used an unversioned 32-slot TP8 artifact.
    if isinstance(cfg, dict) and isinstance(cfg.get("tp8"), dict) and "capacity" not in cfg["tp8"]:
        cfg["tp8"]["capacity"] = 32
    if isinstance(cfg, dict) and cfg.keys() == DEFAULT.keys() - QUEUE_DEFAULTS.keys():
        cfg.update(QUEUE_DEFAULTS)
    return validate(cfg)


def for_capacity(mode, capacity, *, dcp=None):
    cfg = load()
    if dcp is not None:
        if mode != "tp4" or type(dcp) is not bool:
            raise ValueError("DCP 仅适用于双 TP4")
        cfg[mode]["dcp"] = dcp
    if capacity is not None:
        if mode != "tp8" or type(capacity) is not int or capacity not in TP8:
            raise ValueError("Only TP8 supports 32, 48 or 64 slots")
        cfg[mode]["capacity"] = capacity
    return cfg


def check_budget(mode, cfg, total, *, nodes=None, worker_used=0):
    if budget(mode, cfg, total) < HEADROOM[mode]:
        raise ValueError(f"主机内存不足，需预留 {HEADROOM[mode]} GiB")

    # A worker group without NUMA binding may grow entirely on one socket.
    needed = (model.memory_gib(mode, cfg) + HEADROOM[mode]) / 2
    divisor = 1 if mode == "tp4" else 2
    cold = needed + cfg["ram"] / divisor
    available = needed + max(0, cfg["ram"] - max(0, worker_used)) / divisor
    if nodes is None:
        nodes = [(total / 2, total / 2)] * 2
    if len(nodes) != 2:
        raise ValueError("无法核对两个 NUMA 节点的内存")
    for i, (capacity, free) in enumerate(nodes):
        if capacity < cold or free < available:
            raise ValueError(f"NUMA {i} 内存不足，冷启动需 {cold:.1f} GiB，当前需 {available:.1f} GiB")


def check_host(mode, cfg, mem):
    check_budget(mode, cfg, mem["total"], nodes=mem.get("nodes"), worker_used=mem.get("resident", 0))


def check_change(source, target, old, new):
    if source == target and old == new:
        raise ValueError("配置没有变化")
    if any(old[m] != new[m] for m in PORTS if m != target):
        raise ValueError("只允许编辑目标模式")
