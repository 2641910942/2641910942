"""1214 deployment contract. Do not import the inference engine for dashboard or identity operations."""
from pathlib import Path
from typing import NamedTuple

ROOT = Path("/src/llm/deepseek1214")
DATA = ROOT / "data"
MODEL = "DeepSeek-V4.1-Flash-1214"
REVISION = "8108c1f477ea07125394e8be834696f6f9b13cfe"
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
DEFAULT = {
    "tp8": {"capacity": 64, "cache": 1024, "reserve": 4.5, "policy": "balanced"},
    "tp4": {"dcp": False, "cache": 384, "reserve": 2, "policy": "balanced"},
}


def validate(cfg):
    for mode, cap in (("tp8", 1024), ("tp4", 384)):
        item = cfg[mode]
        if not isinstance(item, dict) or item.keys() != DEFAULT[mode].keys():
            raise ValueError("实例配置无效")
        if mode == "tp4" and type(item["dcp"]) is not bool:
            raise ValueError("TP4 DCP 需使用布尔值")
        if mode == "tp8" and (type(item["capacity"]) is not int or item["capacity"] not in TP8):
            raise ValueError("TP8 核心并发规格应为 32、48 或 64")
        cache, reserve = item["cache"], item["reserve"]
        if type(cache) is not int or not 64 <= cache <= cap or cache % 32:
            raise ValueError("缓存量需按 32 GiB 步进，且不能超过当前模式上限")
        if type(reserve) not in (int, float) or not 1 <= reserve <= 8 or reserve % 0.5:
            raise ValueError("显存预留需在 1 至 8 GiB 之间，步进 0.5 GiB")
        if item["policy"] not in ("balanced", "throughput"):
            raise ValueError("未知调度策略")


def core_name(mode, capacity=None, *, dcp=False):
    if mode not in PORTS or (dcp and mode != "tp4"):
        raise ValueError("DCP 仅适用于双 TP4")
    suffix = "-dcp4" if dcp else ""
    if mode == "tp8":
        capacity = DEFAULT["tp8"]["capacity"] if capacity is None else capacity
        if capacity not in TP8:
            raise ValueError("Unknown TP8 profile")
        suffix = f"-c{capacity}" if capacity != 32 else ""
    return f"{MODEL}-{mode}{suffix}.safetensors"


def selected_core(mode, cfg):
    return core_name(mode, cfg[mode].get("capacity"), dcp=cfg[mode].get("dcp", False))


def memory_gib(mode, cfg):
    return (236.8 + cfg[mode]["cache"]) if mode == "tp8" else 2 * (216.8 + cfg[mode]["cache"])
