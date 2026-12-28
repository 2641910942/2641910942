"""Privileged one-shot. Only allowlisted values and fixed commands may reach systemd."""
from contextlib import contextmanager, nullcontext, suppress
import fcntl
import json
import os
from pathlib import Path
import secrets
import stat
import subprocess as sp
import time

from admin import access
from admin import client_keys
from admin import settings as s
from admin.settings import CGROUP, GIB, PORTS, host


def run(*args):
    sp.run(args, check=True, timeout=1400)


def result(status, message):
    print(status, message, flush=True)
    s.write_json(s.RESULT, dict(status=status, message=message, time=int(time.time())), 0o644)


def artifact(mode, cfg):
    override = ["--capacity", str(cfg["tp8"]["capacity"])] if mode == "tp8" else [
        "--dcp" if cfg["tp4"]["dcp"] else "--no-dcp"]
    run("runuser", "-u", "hf", "--", "/usr/bin/python3", "-B", "-m", "llm.deepseek1214.runtime", "artifact", mode, *override)


def check(mode, wait=False, *, maintenance=False):
    run("runuser", "-u", "hf-api", "--", "/usr/bin/python3", "-B", "-m", "admin.probe", mode,
        *(["--backends-only", "--wait", "1200"] if wait else []),
        *(["--maintenance-probe"] if maintenance else []))


def workers(cfg):
    # Persist the drop-in under /src/admin/data. Do not edit the vendor unit or Docker daemon.
    quota_pct, ram = cfg["cpu"] * 100, cfg["ram"]
    high_mib = ram * 768  # throttle at 75% of MemoryMax
    body = (f"[Slice]\nCPUQuota={quota_pct}%\nMemoryHigh={high_mib}M\n"
            f"MemoryMax={ram}G\nMemorySwapMax=0\n")
    s.write_atomic(s.CONFIG / "workers.conf", body, 0o600)
    run("systemctl", "daemon-reload")
    run("systemctl", "start", "hfworkers.slice")
    quota, period = (CGROUP / "cpu.max").read_text().split()
    if (quota == "max" or int(quota) != int(period) * cfg["cpu"]
            or int((CGROUP / "memory.max").read_text()) != ram * GIB
            or int((CGROUP / "memory.high").read_text()) != high_mib * 2**20
            or (CGROUP / "memory.swap.max").read_text().strip() != "0"):
        raise RuntimeError("资源组实际配额与申请值不同")


class RecoveryError(RuntimeError):
    """The prior configuration could not be verified. Keep the maintenance barrier."""


@contextmanager
def paused():
    # Never replace another maintenance marker, including one installed during recovery.
    with s.DRAIN.open("x") as marker:
        release = True
        try:
            os.fchown(marker.fileno(), -1, access.KEY.stat().st_gid)
            os.fchmod(marker.fileno(), 0o640)
            marker.write(secrets.token_hex(32))
            marker.flush()
            os.fsync(marker.fileno())
            yield
        except RecoveryError:
            release = False
            # Revoke the local probe permission but leave admission closed.
            marker.truncate(0)
            raise
        finally:
            if release and s.DRAIN.exists() and os.path.samestat(s.DRAIN.stat(), os.fstat(marker.fileno())):
                s.DRAIN.unlink()


def drain(mode):
    started = time.time()
    for _ in range(90):
        time.sleep(1)
        live = s.live_gateway()
        if live.get("mode") == mode and live["time"] >= started + 1 and live.get("active") == 0:
            return
    raise RuntimeError("等待在途请求结束超时")


def units(mode, full):
    return ([f"hf-engine@{mode}"] if full else []) + [f"hf-api@{mode}"]


def stop(mode, full):
    run("systemctl", "stop", *units(mode, full))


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
    spec = s.profile(mode, cfg)
    flags = {"--max-concurrency": str(spec.concurrency), "--mtp-max-verification-token-budget": str(spec.mtp_budget),
             "--prefix-cache-memory": f'{item["cache"]}G', "--scheduler-policy": item["policy"],
             "--memory-limit": f"-{reserve}M" if reserve % 1024 else f"-{reserve // 1024}G"}
    for child in children:
        argv = (proc / child / "cmdline").read_bytes().decode().rstrip("\0").split("\0")
        if len(argv) < 2 or Path(argv[0]).name != "flare" or argv[1] != "run":
            continue
        expected_core = s.model.DATA / "cores" / s.model.selected_core(mode, cfg)
        if len(argv) < 3 or argv[2] != str(expected_core):
            raise RuntimeError("正在运行的核心与选择不匹配")
        if any(argv.count(k) != 1 or argv[argv.index(k)+1] != v for k, v in flags.items()):
            raise RuntimeError("引擎参数不匹配")
        ports.append(int(argv[argv.index("--port")+1]))
    if sorted(ports) != list(PORTS[mode]):
        raise RuntimeError("未找到预期的引擎实例")


def start(mode, full=True):
    started = time.time()
    run("systemctl", "start", *units(mode, full))
    cfg = s.load()
    identity = client_keys.identity(access.load(), access.KEY.read_text().strip(), client_keys.load())
    expected = {k: cfg[k] for k in s.QUEUE_DEFAULTS}
    expected["limit"] = s.gateway_limit(mode, cfg)
    for _ in range(30):
        live = s.live_gateway()
        if (live.get("since", 0) >= started and live.get("mode") == mode
                and live.get("access") == identity and live.get("jobs") == cfg["jobs"]
                and all((live.get("admission") or {}).get(k) == v for k, v in expected.items())):
            break
        time.sleep(1)
    else:
        raise RuntimeError("网关未报告新的参数或密钥指纹")
    check(mode, wait=True)
    if full:
        verify_launch(mode, cfg)


def deploy(source, target, save, restore, *, restart, full, success, backup=None):
    """Keep the barrier from the first drain through the final authenticated SSE."""
    if backup is None:
        backup = (s.ACTIVE.with_name("rollback.json"), {"config": s.load()})
    path, previous = backup
    if path.exists():
        raise RecoveryError("请先检查上次变更的恢复文件")
    if restart:
        check(source)
        result("running", "暂停接入，等待在途请求结束")
    guard = paused if restart else nullcontext
    failed = False
    with guard():
        if restart:
            drain(source)
        s.write_json(path, dict(previous, source=source, target=target), 0o600)
        try:
            if restart:
                stop(source, full)
            save()
            if restart:
                result("running", "正在验证进程、网关与流式推理")
                start(target, full)
                check(target, maintenance=True)
        except Exception:
            failed = True
            with suppress(OSError):
                result("running", "应用失败，正在恢复原配置")
            try:
                try:
                    if restart:
                        stop(target, full)
                finally:
                    restore()
                if restart:
                    start(source, full)
                    check(source, maintenance=True)
            except Exception as exc:
                raise RecoveryError("原配置未通过恢复验证，已保留恢复文件，请人工检查") from exc
        path.unlink()
    if failed:
        result("failed", "应用失败，已恢复原配置并通过检查")
    else:
        result("ok", success)


def wait_keys(live, expected):
    # The gateway publishes the exact immutable snapshot it uses for authentication.
    written = time.time()
    for _ in range(40):
        current = s.live_gateway()
        if (current.get("time", 0) >= written and current.get("since") == live["since"]
                and current.get("mode") == live["mode"]
                and current.get("access") == expected):
            return
        time.sleep(0.2)
    raise RuntimeError("网关未确认密钥热更新")


def hot_update(live, expected, save, restore):
    result("running", "正在热更新密钥，现有请求继续执行")
    try:
        save()
        wait_keys(live, expected)
    except Exception:
        if restore is None:
            # Never enable a revoked credential just because telemetry is unavailable.
            result("failed", "停用或撤销未得到确认，未自动恢复旧 Key。请立即检查网关和密钥清单")
            return
        restore()
        wait_keys(live, live["access"])
        result("failed", "密钥更新失败，已恢复旧配置并核对网关指纹")
        return
    result("ok", "主机已生效 · 原网关已确认密钥热更新，未重启服务")


def apply_access(req, live):
    mode = req["source"]
    old = access.load()
    previous = access.validate_key(access.KEY.read_text().strip())
    rows = client_keys.load()
    if access.snapshot(live) != req["before"] or live.get("access") != client_keys.identity(old, previous, rows):
        raise ValueError("网关状态已变化")
    if req["action"] == "test":
        result("running", "正在检查当前网关的模型、鉴权与流式响应")
        check(mode)
        result("ok", "当前网关已通过 1214 模型、鉴权与 SSE 测试")
        return

    secret = access.receive(req["channel"]) if req["channel"] else ""
    if secret:
        fingerprint = client_keys.digest(secret)
        if secret == previous or any(r["digest"] == fingerprint for r in rows):
            raise ValueError("密钥重复")
        for name in ("panel.key", "workers.key"):
            other = access.KEY.with_name(name)
            if other.exists() and other.read_text().strip() == secret:
                raise ValueError("不可复用管理或员工密钥")
    if req["action"] == "keys":
        updated = client_keys.change(rows, req, secret)
        restore = None if req["op"] in ("disable", "revoke") else lambda: client_keys.save(rows)
        return hot_update(live, client_keys.identity(old, previous, updated),
                          lambda: client_keys.save(updated), restore)

    new = access.validate(req["access"])
    rotate = bool(secret)
    access.check_binding(old, new, req.get("allowLan"))
    rebind = new["base"] != old["base"]
    if not (rotate or rebind):
        s.write_json(access.FILE, new, 0o644)
        result("ok", "已保存客户端地址，未改动监听或反向代理")
        return

    def save(binding, key):
        if rotate:
            access.replace_key(key)
        if new != old:
            s.write_json(access.FILE, binding, 0o644)

    if not rebind:
        return hot_update(live, client_keys.identity(new, secret, rows),
                          lambda: save(new, secret), lambda: save(old, previous))
    # A combined rebind + rotation needs the previous primary during disaster
    # recovery. Keep it only in the root-only snapshot inside the secrets directory.
    snapshot = {"access": old}
    if rotate:
        snapshot["primary"] = previous
    deploy(mode, mode, lambda: save(new, secret), lambda: save(old, previous),
           backup=(access.KEY.with_name("rollback.json"), snapshot),
           restart=True, full=False, success="主机已生效 · 网关地址、密钥指纹、鉴权与 SSE 均已验证")


def apply(req):
    source = req["source"]
    live = s.live_gateway()
    if source not in PORTS or live.get("mode") != source or not abs(time.time() - req["at"]) <= 60:
        raise ValueError("请求无效或已过期")
    if s.DRAIN.exists():
        raise ValueError("已有维护任务暂停接入")
    if req.get("action") in ("test", "access", "keys"):
        return apply_access(req, live)
    if "action" in req:
        raise ValueError("未知操作")

    old, cfg, target = s.load(), req["config"], req["mode"]
    if old != req["before"]:
        raise ValueError("原配置已修改")
    mem = host()
    s.check_host(target, cfg, mem)
    s.check_change(source, target, old, cfg)
    if cfg["ram"] < old["ram"] and (mem["workers"] is None or mem["workers"] + 2 > cfg["ram"]):
        raise ValueError("请先确认容器实际用量，降额后需留出 2 GiB")
    full = source != target or cfg[target] != old[target]
    restart = full or any(cfg[k] != old[k] for k in ("jobs", *s.QUEUE_DEFAULTS))
    limits = cfg["ram"] != old["ram"] or cfg["cpu"] != old["cpu"]
    if limits and not Path("/etc/systemd/system/hfworkers.slice").is_file():
        raise ValueError("请先安装数字员工资源组")

    def save(config):
        s.write_json(s.ACTIVE, config, 0o644)
        if limits:
            workers(config)

    checks = []
    if full:
        checks.append("引擎启动参数")
    if restart:
        checks.append("网关并发、排队配置和 SSE")
    if limits:
        checks.append("员工资源组实际配额")
    result("running", "正在检查配置与服务")
    if full:
        # Check both the proposed core and the rollback path before draining.
        artifact(target, cfg)
        if s.model.selected_core(source, old) != s.model.selected_core(target, cfg):
            artifact(source, old)
    deploy(source, target, lambda: save(cfg), lambda: save(old), restart=restart, full=full,
           success="主机已生效 · 已验证" + "、".join(checks))


def main():
    try:
        with (s.ROOT / "control.lock").open("a") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fd = os.open(s.JOB, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, "rb") as job:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or info.st_size > 4096:
                    raise ValueError("无效文件")
                apply(json.loads(job.read(4096)))
    except RecoveryError as exc:
        result("failed", str(exc))
        raise
    except (ValueError, KeyError, TypeError):
        result("failed", "参数检查未通过，请检查当前配置、密钥是否重复及资源余量")
    except Exception as exc:
        result("failed", f"操作未完成，请检查服务、配置和日志 ({type(exc).__name__})")
        raise
    finally:
        s.JOB.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
