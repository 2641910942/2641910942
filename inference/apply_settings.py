"""Privileged one-shot. Only allowlisted values and fixed commands may reach systemd."""
import fcntl
import json
import os
from pathlib import Path
import stat
import subprocess as sp
import time

import settings as s
from panel import host, read_json
from runtime import GIB, PORTS

CGROUP = Path("/sys/fs/cgroup/hfworkers.slice")


def run(*args):
    sp.run(args, check=True, timeout=1400)


def result(status, message):
    print(status, message, flush=True)
    s.write_json(s.RESULT, dict(status=status, message=message, time=int(time.time())), 0o644)


def artifact(mode):
    run("runuser", "-u", "hf", "--", "/usr/bin/python3", "-B", "runtime.py", "artifact", mode)


def check(mode, wait=False):
    run("runuser", "-u", "hf-api", "--", "/usr/bin/python3", "-B", "probe.py", mode,
        *(["--backends-only", "--wait", "1200"] if wait else []))


def workers(cfg):
    # Persist the drop-in under /srv/hf. Do not edit the vendor unit or Docker daemon.
    body = ("[Slice]\nCPUQuota=%d%%\nMemoryHigh=%dM\nMemoryMax=%dG\nMemorySwapMax=0\n"
            % (cfg["cpu"] * 100, cfg["ram"] * 768, cfg["ram"]))
    file = s.CONFIG / "workers.conf"
    temp = file.with_suffix(".tmp")
    temp.write_text(body)
    temp.replace(file)
    run("systemctl", "daemon-reload")
    run("systemctl", "start", "hfworkers.slice")
    quota, period = (CGROUP / "cpu.max").read_text().split()
    if (quota == "max" or int(quota) != int(period) * cfg["cpu"]
            or int((CGROUP / "memory.max").read_text()) != cfg["ram"] * GIB
            or int((CGROUP / "memory.high").read_text()) != cfg["ram"] * 768 * 2**20
            or (CGROUP / "memory.swap.max").read_text().strip() != "0"):
        raise RuntimeError("资源组实际配额与申请值不同")


def drain(mode):
    s.DRAIN.touch()
    started = time.time()
    for _ in range(90):
        time.sleep(1)
        live = read_json(s.LIVE)
        if (live.get("mode") == mode and live.get("time", 0) >= started + 1
                and time.time() - live["time"] < 4 and live.get("active") == 0):
            return
    raise RuntimeError("等待在途请求结束超时")


def stop(mode, full):
    units = [f"hf-api@{mode}"]
    if full:
        units.append(f"hf-engine@{mode}")
    run("systemctl", "stop", *units)


def start(mode):
    run("systemctl", "start", f"hf-engine@{mode}", f"hf-api@{mode}")
    check(mode, wait=True)
    s.DRAIN.unlink(missing_ok=True)
    check(mode)


def apply(req):
    old, cfg = s.load(), s.validate(req["config"])
    source, target = req["source"], req["mode"]
    if source not in PORTS or target not in PORTS or old != req["before"] or abs(time.time() - req["at"]) > 60:
        raise ValueError("请求无效或已过期")
    live = read_json(s.LIVE)
    if live.get("mode") != source or time.time() - live["time"] > 6:
        raise ValueError("当前实例状态已变化")
    other = "tp4" if target == "tp8" else "tp8"
    if old[other] != cfg[other]:
        raise ValueError("只允许编辑目标模式")
    mem = host()
    if s.budget(target, cfg, mem["total"]) < (192 if target == "tp8" else 256):
        raise ValueError("内存不足")
    if cfg["ram"] < old["ram"] and (mem["workers"] is None or mem["workers"] + 2 > cfg["ram"]):
        raise ValueError("请先确认容器实际用量，降额后需留出 2 GiB")
    full = source != target or cfg[target] != old[target]
    restart = full or cfg["jobs"] != old["jobs"]
    limits = cfg["ram"] != old["ram"] or cfg["cpu"] != old["cpu"]
    if limits and not Path("/etc/systemd/system/hfworkers.slice").is_file():
        raise ValueError("请先安装数字员工资源组")
    result("running", "正在检查核心与推理服务")
    if restart:
        artifact(target)
        check(source)
        result("running", "暂停接入，等待请求结束")
        drain(source)
    try:
        if restart:
            stop(source, full)
        s.write_json(s.ACTIVE, cfg, 0o644)
        if limits:
            workers(cfg)
        if restart:
            result("running", "正在启动服务与验证推理")
            start(target)
    except Exception:
        result("running", "应用失败，正在恢复原配置")
        try:
            if restart:
                stop(target, full)
        finally:
            s.write_json(s.ACTIVE, old, 0o644)
        try:
            if limits:
                workers(old)
        finally:
            if restart:
                start(source)
        result("failed", "应用失败，已恢复原配置并通过检查")
        return
    result("ok", "配置已应用")


def main():
    try:
        with (s.ROOT / "control.lock").open("a") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                fd = os.open(s.JOB, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                with os.fdopen(fd, "rb") as job:
                    if not stat.S_ISREG(os.fstat(fd).st_mode):
                        raise ValueError("无效文件")
                    apply(json.loads(job.read(4097)))
            finally:
                s.DRAIN.unlink(missing_ok=True)
    except (ValueError, KeyError, TypeError) as exc:
        result("failed", f"参数检查未通过：{str(exc)[:120]}")
    except Exception as exc:
        result("failed", f"操作未完成，请检查服务、配置和日志 ({type(exc).__name__})")
        raise
    finally:
        s.JOB.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
