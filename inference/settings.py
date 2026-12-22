"""Settings shared by the API, runtime and the isolated administration service."""
import json
import os
from pathlib import Path
import tempfile

ROOT = Path("/srv/hf")
CONFIG = ROOT / "config"
ACTIVE = CONFIG / "settings.json"
LIVE = ROOT / "telemetry/live.json"
QUEUE = ROOT / "panel"
JOB = QUEUE / "request.json"
RESULT = CONFIG / "result.json"
DRAIN = CONFIG / "drain"
DEFAULT = {
    "tp8": {"cache": 1024, "reserve": 4.5, "policy": "balanced"},
    "tp4": {"cache": 384, "reserve": 2, "policy": "balanced"},
    "ram": 32, "cpu": 16, "jobs": 8,
}


def write_json(path, obj, perm=0o640):
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", delete=False) as f:
        json.dump(obj, f, ensure_ascii=False, allow_nan=False)
        f.flush()
        os.fsync(f.fileno())
        os.fchmod(f.fileno(), perm)
    os.replace(f.name, path)


def validate(cfg):
    if not isinstance(cfg, dict) or cfg.keys() != DEFAULT.keys():
        raise ValueError("配置字段不完整")
    for field, low, high in (("ram", 8, 128), ("cpu", 1, 32), ("jobs", 1, 24)):
        if type(cfg[field]) is not int or not low <= cfg[field] <= high:
            raise ValueError(f"{field} 超出范围")
    for mode, cap in (("tp8", 1024), ("tp4", 384)):
        item = cfg[mode]
        if not isinstance(item, dict) or item.keys() != DEFAULT[mode].keys():
            raise ValueError("实例配置无效")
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
    return validate(json.loads(ACTIVE.read_text())) if ACTIVE.exists() else json.loads(json.dumps(DEFAULT))
