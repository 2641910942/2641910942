"""Privileged one-shot. Only allowlisted values and fixed commands may reach systemd."""
import fcntl
import json
import os
from pathlib import Path
import stat
import subprocess as sp
import time

import access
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


def verify_launch(mode, cfg, proc=Path("/proc")):
    """Check the live flare processes managed by runtime.supervise, not just the JSON file."""
    pid = sp.check_output(["systemctl", "show", "-p", "MainPID", "--value", f"hf-engine@{mode}"],
                          text=True, timeout=10).strip()
    if not pid.isdecimal() or pid == "0":
        raise RuntimeError("引擎未运行")
    children = (proc / pid / "task" / pid / "children").read_text().split()
    ports = []
    item = cfg[mode]
    reserve = int(item["reserve"] * 1024)
    flags = {"--prefix-cache-memory": f'{item["cache"]}G', "--scheduler-policy": item["policy"],
             "--memory-limit": f"-{reserve}M" if reserve % 1024 else f"-{reserve // 1024}G"}
    for child in children:
        argv = (proc / child / "cmdline").read_bytes().decode().rstrip("\0").split("\0")
        if len(argv) < 2 or Path(argv[0]).name != "flare" or argv[1] != "run":
            continue
        if any(argv.count(k) != 1 or argv[argv.index(k)+1] != v for k, v in flags.items()):
            raise RuntimeError("引擎参数不匹配")
        ports.append(int(argv[argv.index("--port")+1]))
    if sorted(ports) != list(PORTS[mode]):
        raise RuntimeError("未找到预期的引擎实例")


def start(mode, full=True):
    started = time.time()
    units = ([f"hf-engine@{mode}"] if full else []) + [f"hf-api@{mode}"]
    run("systemctl", "start", *units)
    cfg = s.load()
    identity = access.identity(access.load(), access.KEY.read_text().strip())
    for _ in range(30):
        live = read_json(s.LIVE)
        if (live.get("since", 0) >= started and live.get("mode") == mode
                and live.get("access") == identity and live.get("jobs") == cfg["jobs"]):
            break
        time.sleep(1)
    else:
        raise RuntimeError("网关未报告新的参数或密钥指纹")
    check(mode, wait=True)
    if full:
        verify_launch(mode, cfg)
    s.DRAIN.unlink(missing_ok=True)
    check(mode)


def apply_access(req):
    mode = req["source"]
    live = read_json(s.LIVE)
    old = access.load()
    previous = access.validate_key(access.KEY.read_text().strip())
    if (mode not in PORTS or abs(time.time() - req["at"]) > 60 or live.get("mode") != mode
            or abs(time.time() - live["time"]) > 6 or access.snapshot(live) != req["before"]
            or live.get("access") != access.identity(old, previous)):
        raise ValueError("网关状态已变化或请求过期")
    if req["action"] == "test":
        result("running", "正在检查当前网关的模型、鉴权与流式响应")
        check(mode)
        result("ok", "当前网关已通过 1214 模型、鉴权与 SSE 测试")
        return

    new = access.validate(req["access"])
    secret = access.receive(req["channel"]) if req["channel"] else previous
    rotate = secret != previous
    if rotate:
        for name in ("panel.key", "workers.key"):
            other = access.KEY.with_name(name)
            if other.exists() and other.read_text().strip() == secret:
                raise ValueError("主 API Key 不可复用管理或员工密钥")
    rebind = new["base"] != old["base"]
    if rebind:
        host, _ = access.check_local(new["base"], free=True)
        if host != "127.0.0.1" and req.get("allowLan") is not True:
            raise ValueError("需确认内网访问")
    if not (rotate or rebind):
        s.write_json(access.FILE, new, 0o644)
        result("ok", "已保存客户端地址，未改动监听或反向代理")
        return
    result("running", "检查原网关并等待在途请求结束")
    check(mode)
    drain(mode)
    try:
        stop(mode, False)
        if rotate:
            access.replace_key(secret)
        s.write_json(access.FILE, new, 0o644)
        result("running", "正在核对新监听地址、密钥指纹和流式响应")
        start(mode, full=False)
    except Exception:
        result("running", "正在恢复原网关地址和密钥")
        try:
            stop(mode, False)
        finally:
            if rotate:
                access.replace_key(previous)
            s.write_json(access.FILE, old, 0o644)
        start(mode, full=False)
        result("failed", "网关变更失败，已恢复原地址和密钥并通过检查")
        return
    result("ok", "主机已生效 · 网关地址、密钥指纹、鉴权与 SSE 均已验证")


def apply(req):
    if req.get("action") in ("test", "access"):
        return apply_access(req)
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
            start(target, full)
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
                start(source, full)
        result("failed", "应用失败，已恢复原配置并通过检查")
        return
    result("ok", "主机已生效 · " + ("引擎启动参数、网关与 SSE 已验证" if full else
            "网关并发和 SSE 已验证" if restart else "已核对员工资源组实际配额"))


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
    except (ValueError, KeyError, TypeError):
        result("failed", "参数检查未通过，请检查当前配置、密钥是否重复及资源余量")
    except Exception as exc:
        result("failed", f"操作未完成，请检查服务、配置和日志 ({type(exc).__name__})")
        raise
    finally:
        s.JOB.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
