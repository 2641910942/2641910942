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
from sources import UP, ENGINE, RECIPES, FLASH, PIN

sys.path.insert(0, str(UP))
from hyperflare_86kd.ram_offload import build_tf500_pair, build_tp8_instance

ROOT = Path("/srv/hf/data")
FLARE = ROOT / "src/engine/flare-cli/target/release/flare"
MODEL = "DeepSeek-V4.1-Flash-1214"
REVISION = "8108c1f477ea07125394e8be834696f6f9b13cfe"
PORTS = {"tp4": (30001, 30002), "tp8": (30000,)}
GIB = 1 << 30


def require(test, message):
    if not test:
        raise ValueError(message)


def core(mode):
    return ROOT / "cores" / f"{MODEL}-{mode}.safetensors"


def parse_cards(output, node_for):
    groups = {0: [], 1: []}
    identities = set()
    for row in csv.reader(output.splitlines(), skipinitialspace=True):
        index, model, bus, total, used, cap = (s.strip() for s in row)
        require("RTX PRO 6000" in model.upper() and cap == "12.0" and int(total) >= 80000,
                f"Unexpected GPU {index}: {model}, SM {cap}, {total} MiB")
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
    query = "index,name,pci.bus_id,memory.total,memory.used,compute_cap"
    output = sp.check_output(["nvidia-smi", "--query-gpu=" + query, "--format=csv,noheader,nounits"],
                             text=True, timeout=30)
    groups = parse_cards(output, lambda bus: int((Path("/sys/bus/pci/devices") / bus / "numa_node").read_text()))
    active = sp.check_output(["nvidia-smi", "--query-compute-apps=pid", "--format=csv,noheader"],
                             text=True, timeout=30).strip()
    require(not active, "Compute processes present, drain host first")
    print("PCI→NUMA groups", groups, "node total / free+file estimate GiB", memory, flush=True)
    return groups, memory


def plan(mode, groups, memory, config=None):
    cfg = settings.DEFAULT if config is None else config
    nominal = 2 * min(m[0] for m in memory)
    margin = 192 if mode == "tp8" else 256
    require(settings.budget(mode, cfg, nominal) >= margin,
            f"Insufficient nominal RAM after Docker allowance (minimum {margin} GiB)")
    tune = cfg[mode]
    options = dict(prefix_cache_memory_gib=tune["cache"], gpu_memory_reserve_gib=tune["reserve"],
                   scheduler_policy=tune["policy"])
    # Limit both nominal allocation and a conservative estimate at launch.
    ram = min(min(m) for m in memory)
    if mode == "tp4":
        require(all(len(g.split(",")) == 4 for g in groups), "TP4 requires four local cards per node")
        return build_tf500_pair(gpus_a=groups[0], gpus_b=groups[1], socket_ram_gib=ram,
                                min_socket_headroom_gib=128, **options)
    require(mode == "tp8", "unknown mode")
    return (build_tp8_instance(gpus=",".join(filter(None, groups)), host_ram_gib=2 * ram,
                               min_host_headroom_gib=192, max_concurrency=32, mtp_token_budget=160, **options),)


def commands(mode, instances):
    return [i.numactl_prefix() + [str(FLARE)] + i.flare_args(
        str(core(mode)), host="127.0.0.1", served_model_name=MODEL, bypass_performance_check=False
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


def artifact(mode):
    path = core(mode)
    record = json.loads(path.with_suffix(".json").read_text())
    require(record["mode"] == mode and record["revision"] == REVISION and record["model"] == MODEL and
            (record["engine"], record["recipes"], record["flash"], record["upstream"]) ==
            (ENGINE, RECIPES, FLASH, PIN) and
            record["bytes"] == path.stat().st_size and record["bytes"] > 400 * GIB and
            record["mtime_ns"] == path.stat().st_mtime_ns, "Core missing, incomplete or changed")
    require(os.access(FLARE, os.X_OK), f"Missing executable {FLARE}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("action", choices=["plan", "check", "serve", "artifact", "peers"])
    ap.add_argument("mode", choices=PORTS)
    args = ap.parse_args()
    mode = args.mode
    if args.action == "artifact":
        return artifact(mode)
    cfg = settings.load()
    if args.action == "plan":
        print("SIMULATION ONLY: example GPU numbers, 768 GiB/node")
        instances = plan(mode, ["0,1,2,3", "4,5,6,7"], [(768, 768)] * 2, cfg)
        print("After worker budget, estimated free GiB:", settings.budget(mode, cfg))
    else:
        instances = plan(mode, *inventory(), cfg)
    cmds = commands(mode, instances)
    for i, cmd in zip(instances, cmds):
        print(f"planned {i.planned_ram_gib} GiB, remaining {i.projected_free_ram_gib} GiB")
        print(shlex.join(cmd), flush=True)
    if args.action == "peers":
        # Explicit NVML UUID ordering avoids confusing CUDA ordinal order with nvidia-smi.
        pairs = sp.check_output(["nvidia-smi", "--query-gpu=index,uuid", "--format=csv,noheader"], text=True)
        uuids = dict(csv.reader(pairs.splitlines(), skipinitialspace=True))
        os.environ["CUDA_VISIBLE_DEVICES"] = ",".join(uuids[str(i)] for i in range(8))
        import torch
        for i in instances:
            gpus = [int(x) for x in i.gpus.split(",")]
            missing = [(a, b) for a in gpus for b in gpus if a != b and not torch.cuda.can_device_access_peer(a, b)]
            require(not missing, f"CUDA peer access unavailable: {missing}")
            print("CUDA P2P capability OK", i.gpus)
    if args.action == "serve":
        artifact(mode)
        receipt = json.loads(core(mode).with_suffix(".json").read_text())
        from prepare import export_args
        require(receipt["args"] == export_args(mode, instances[0].gpus),
                "Export options or GPU placement changed. Check topology and re-export.")
        sp.run([FLARE, "doctor"], check=True)
        supervise(cmds)


if __name__ == "__main__":
    from contextlib import nullcontext
    try:
        with lock() if sys.argv[1:2] == ["serve"] else nullcontext():
            main()
    except (OSError, ValueError, sp.SubprocessError, RuntimeError, KeyError) as exc:
        sys.exit(f"STOP: {exc}")
