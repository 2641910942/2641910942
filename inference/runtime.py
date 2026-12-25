"""Offline plan, hardware preflight and runtime supervisor. All sizes in GiB."""
import argparse
import csv
import fcntl
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import subprocess as sp
import sys
import time
from contextlib import contextmanager

import settings
from settings import GIB, PORTS
from sources import UP, ENGINE, RECIPES, FLASH, PIN

sys.path.insert(0, str(UP))
from hyperflare_86kd.ram_offload import build_tf500_pair, build_tp8_instance

ROOT = Path("/srv/hf/data")
FLARE = ROOT / "src/engine/flare-cli/target/release/flare"
MODEL = "DeepSeek-V4.1-Flash-1214"
REVISION = "8108c1f477ea07125394e8be834696f6f9b13cfe"


def require(test, message):
    if not test:
        raise ValueError(message)


def core(mode, capacity=None):
    if mode == "tp8":
        capacity = settings.DEFAULT["tp8"]["capacity"] if capacity is None else capacity
        require(capacity in settings.TP8, "Unknown TP8 profile")
    suffix = f"-c{capacity}" if mode == "tp8" and capacity != 32 else ""
    return ROOT / "cores" / f"{MODEL}-{mode}{suffix}.safetensors"


def export_args(mode, gpus, cfg=None):
    spec = settings.profile(mode, settings.DEFAULT if cfg is None else cfg)
    eight = mode == "tp8"
    return ["export", MODEL.lower(), "--gpus", gpus, "--max-concurrency", str(spec.concurrency),
            "--image-concurrency", "8" if eight else "4", "--prefill-chunk-size", "16384" if eight else "4096",
            "--mtp-draft-tokens", "7", "--speculative-token-capacity", str(spec.speculative_tokens),
            "--speculative-graph-budget", str(spec.graph_budget), "--mla-compute-mode", "bf16",
            "--expert-scale-compression", "native" if eight else "csf", "--draft-head-quantization", "nvfp4",
            "--markov-head-quantization", "fp8", "--vocabulary-parallel-sampling", "--autotune-effort", "default",
            "--row-shard-prefill", "--packed-prefill"] + (["--row-shard-attention"] if eight else [])


def parse_cards(output, node_for, *, idle=True):
    groups = {0: [], 1: []}
    identities = set()
    for row in csv.reader(output.splitlines(), skipinitialspace=True):
        index, model, bus, total, used, cap = (s.strip() for s in row)
        require("RTX PRO 6000" in model.upper() and cap == "12.0" and int(total) >= 80000,
                f"Unexpected GPU {index}: {model}, SM {cap}, {total} MiB")
        if idle:
            require(0 <= int(used) <= 2048, f"GPU {index} busy ({used} MiB)")
        require(re.fullmatch(r"(?:0000)?0000:[0-9a-fA-F]{2}:[0-9a-fA-F]{2}\.[0-7]", bus),
                f"Unexpected PCI domain: {bus}")
        bdf = bus[-12:].lower()
        node = node_for(bdf)
        require(node in groups and bdf not in identities, f"Verify NUMA or PCI mapping: {bdf} node {node}")
        identities.add(bdf)
        groups[node].append((bdf, int(index)))
    require(sorted(i for group in groups.values() for _, i in group) == list(range(8)),
            "Need exactly 8 distinct physical GPUs, no MIG or remapping")
    return [",".join(str(i) for _, i in sorted(g)) for g in groups.values()]


def placement(*, idle):
    query = "index,name,pci.bus_id,memory.total,memory.used,compute_cap"
    output = sp.check_output(["nvidia-smi", "--query-gpu=" + query, "--format=csv,noheader,nounits"],
                             text=True, timeout=30)
    return parse_cards(output, lambda bus: int((Path("/sys/bus/pci/devices") / bus / "numa_node").read_text()),
                       idle=idle)


def inventory():
    require("CUDA_VISIBLE_DEVICES" not in os.environ, "Unset CUDA_VISIBLE_DEVICES; use physical indices")
    release = Path("/etc/os-release").read_text()
    require(re.search(r'^ID="?ubuntu"?$', release, re.M) and 'VERSION_ID="24.04"' in release,
            "Target OS is Ubuntu 24.04 LTS")
    require(sys.version_info[:2] == (3, 12), "Python 3.12 required")
    nodes = sorted(Path("/sys/devices/system/node").glob("node[0-9]*"))
    require([p.name for p in nodes] == ["node0", "node1"], "Verify NPS1, nodes 0 and 1")
    memory = []
    sockets = set()
    for node in nodes:
        socket_ids = {p.read_text().strip() for p in node.glob("cpu[0-9]*/topology/physical_package_id")}
        require(len(socket_ids) == 1, f"Unexpected CPU mapping: {node}")
        sockets.update(socket_ids)
        info = {k: int(v) / 2**20 for k, v in re.findall(r"(\w+):\s+(\d+) kB", (node / "meminfo").read_text())}
        memory.append((info["MemTotal"], info["MemFree"] + max(0, info["FilePages"] - info["Shmem"])))
    require(len(sockets) == 2, "Expected dual socket")
    require(shutil.which("numactl"), "Install numactl")
    groups = placement(idle=True)
    active = sp.check_output(["nvidia-smi", "--query-compute-apps=pid", "--format=csv,noheader"],
                             text=True, timeout=30).strip()
    require(not active, "Compute processes present, drain host first")
    print("PCI→NUMA groups", groups, "node total / free+file estimate GiB", memory, flush=True)
    return groups, memory


def gpu_visibility():
    """Make CUDA ordinals match the NVML indices used by placement, even on mixed PCI trees."""
    pairs = sp.check_output(["nvidia-smi", "--query-gpu=index,uuid", "--format=csv,noheader"],
                            text=True, timeout=30)
    rows = list(csv.reader(pairs.splitlines(), skipinitialspace=True))
    uuids = {int(i): value.strip() for i, value in rows}
    require(len(rows) == 8 and set(uuids) == set(range(8)) and len(set(uuids.values())) == 8
            and all(re.fullmatch(r"GPU-[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", value)
                    for value in uuids.values()), "Missing or ambiguous GPU UUID mapping")
    return ",".join(uuids[i] for i in range(8))


def live_plan(mode, cfg):
    groups, memory = inventory()
    # File cache is already counted as reclaimable in inventory. Only credit
    # memory that was actually subtracted from the free+file estimate.
    try:
        stat = dict(line.split() for line in (settings.CGROUP / "memory.stat").read_text().splitlines())
        used = (int(stat["anon"]) + int(stat["shmem"])) / GIB
    except (OSError, KeyError, ValueError):
        used = 0
    return plan(mode, groups, memory, cfg, worker_used=used)


def plan(mode, groups, memory, config=None, *, worker_used=0):
    cfg = settings.DEFAULT if config is None else config
    nominal = 2 * min(m[0] for m in memory)
    settings.check_budget(mode, cfg, nominal)
    margin = settings.HEADROOM[mode]
    growth = max(0, cfg["ram"] - max(0, worker_used))
    tune = cfg[mode]
    spec = settings.profile(mode, cfg)
    options = dict(prefix_cache_memory_gib=tune["cache"], gpu_memory_reserve_gib=tune["reserve"],
                   scheduler_policy=tune["policy"])
    # Limit both nominal allocation and a conservative estimate at launch.
    ram = min(min(m) for m in memory)
    if mode == "tp4":
        require(all(len(g.split(",")) == 4 for g in groups), "TP4 requires four local cards per node")
        # The worker slice has no NUMA binding. Either socket can absorb all growth.
        return build_tf500_pair(gpus_a=groups[0], gpus_b=groups[1], socket_ram_gib=ram,
                                min_socket_headroom_gib=margin // 2 + growth, per_instance_concurrency=spec.concurrency,
                                mtp_token_budget=spec.mtp_budget, **options)
    return (build_tp8_instance(gpus=",".join(filter(None, groups)), host_ram_gib=2 * ram,
                               min_host_headroom_gib=margin + growth, max_concurrency=spec.concurrency,
                               mtp_token_budget=spec.mtp_budget, **options),)


def commands(mode, instances):
    return [i.numactl_prefix() + [str(FLARE)] + i.flare_args(
        str(core(mode, i.max_concurrency)), host="127.0.0.1", served_model_name=MODEL, bypass_performance_check=False
    ) for i in instances]


@contextmanager
def lock():
    with (ROOT / "gpu.lock").open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def supervise(argv):
    children = []
    stopping = False

    def stop(*_):
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        for cmd in argv:
            if not stopping:
                children.append(sp.Popen(cmd))
        while not stopping:
            for p in children:
                if p.poll() is not None:
                    raise RuntimeError(f"backend {p.pid} exited unexpectedly: {p.returncode}")
            time.sleep(0.5)
    finally:
        for p in children:
            if p.poll() is None:
                p.terminate()
        deadline = time.monotonic() + 60
        for p in children:
            try:
                p.wait(timeout=max(0, deadline - time.monotonic()))
            except sp.TimeoutExpired:
                p.kill()
                p.wait()


def artifact(mode, cfg=None, gpus=None):
    cfg = settings.load() if cfg is None else cfg
    path = core(mode, settings.profile(mode, cfg).concurrency)
    record = json.loads(path.with_suffix(".json").read_text())
    require(record["mode"] == mode and record["revision"] == REVISION and record["model"] == MODEL and
            (record["engine"], record["recipes"], record["flash"], record["upstream"]) ==
            (ENGINE, RECIPES, FLASH, PIN) and
            record["bytes"] == path.stat().st_size and record["bytes"] > 400 * GIB and
            record["mtime_ns"] == path.stat().st_mtime_ns, "Core missing, incomplete or changed")
    if gpus is None:
        # A different mode can still be serving. Check placement without requiring idle GPUs.
        groups = placement(idle=False)
        if mode == "tp4":
            require(all(len(g.split(",")) == 4 for g in groups), "TP4 requires four local cards per node")
        gpus = groups[0] if mode == "tp4" else ",".join(filter(None, groups))
    require(record.get("args") == export_args(mode, gpus, cfg),
            "Export options or GPU placement changed. Check topology and re-export.")
    require(os.access(FLARE, os.X_OK), f"Missing executable {FLARE}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("action", choices=["plan", "check", "serve", "artifact", "peers"])
    ap.add_argument("mode", choices=PORTS)
    ap.add_argument("--capacity", type=int, choices=settings.TP8)
    args = ap.parse_args()
    mode = args.mode
    if args.action == "serve" and args.capacity is not None:
        ap.error("serve must use the shared settings file")
    cfg = settings.for_capacity(mode, args.capacity)
    if args.action == "artifact":
        return artifact(mode, cfg)
    if args.action == "plan":
        print("SIMULATION ONLY: example GPU numbers, 768 GiB/node")
        instances = plan(mode, ["0,1,2,3", "4,5,6,7"], [(768, 768)] * 2, cfg)
        print("After worker budget, estimated free GiB:", settings.budget(mode, cfg))
    else:
        instances = live_plan(mode, cfg)
    cmds = commands(mode, instances)
    for i, cmd in zip(instances, cmds, strict=True):
        print(f"planned {i.planned_ram_gib} GiB, remaining {i.projected_free_ram_gib} GiB")
        print(shlex.join(cmd), flush=True)
    if args.action == "peers":
        os.environ["CUDA_VISIBLE_DEVICES"] = gpu_visibility()
        import torch
        for i in instances:
            gpus = [int(x) for x in i.gpus.split(",")]
            missing = [(a, b) for a in gpus for b in gpus if a != b and not torch.cuda.can_device_access_peer(a, b)]
            require(not missing, f"CUDA peer access unavailable: {missing}")
            print("CUDA P2P capability OK", i.gpus)
    if args.action == "serve":
        artifact(mode, cfg, instances[0].gpus)
        sp.run([FLARE, "doctor"], check=True)
        os.environ["CUDA_VISIBLE_DEVICES"] = gpu_visibility()
        supervise(cmds)


if __name__ == "__main__":
    from contextlib import nullcontext
    try:
        with lock() if sys.argv[1:2] == ["serve"] else nullcontext():
            main()
    except (OSError, ValueError, sp.SubprocessError, RuntimeError, KeyError) as exc:
        sys.exit(f"STOP: {exc}")
