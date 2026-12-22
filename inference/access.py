"""Local OpenAI gateway bindings, credential rotation and private one-shot handoff."""
import hashlib
import ipaddress
import json
import os
import re
import secrets
import socket
import struct
import subprocess
import tempfile
import threading
import time

import settings as s

FILE = s.CONFIG / "access.json"
KEY = s.ROOT / "secrets/api.key"
DEFAULT = {"base": "http://127.0.0.1:8000/v1", "client": ""}
PRIVATE = tuple(map(ipaddress.ip_network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")))
BRIDGE = ipaddress.ip_network("172.30.121.0/24")
RECEIVER_UID = 0


def private(host):
    ip = ipaddress.IPv4Address(host)
    return any(ip in net for net in PRIVATE) and ip not in BRIDGE


def endpoint(base):
    match = re.fullmatch(r"http://([0-9.]{7,15}):([1-9][0-9]{3,4})/v1", base)
    if not match:
        raise ValueError("监听地址格式应为 http://本机IPv4:端口/v1")
    host, port = match[1], int(match[2])
    if host != "127.0.0.1" and not private(host):
        raise ValueError("仅允许本机回环地址或内网 IPv4，不能使用员工网桥")
    if not 1024 <= port <= 65535 or port in (8787, 18000, 30000, 30001, 30002):
        raise ValueError("端口超出范围或已保留")
    return host, port


def check_local(base, *, free=False):
    """Never send a probe to an arbitrary remote server or to the advertised TLS URL."""
    host, port = endpoint(base)
    if host != "127.0.0.1":
        # A successful bind alone is insufficient on hosts with ip_nonlocal_bind enabled.
        interfaces = json.loads(subprocess.check_output(["ip", "-j", "-4", "address", "show", "up"], timeout=5))
        if not any(host == addr.get("local") for nic in interfaces for addr in nic.get("addr_info", [])):
            raise ValueError("此内网 IPv4 地址不属于当前主机的活动网卡")
    with socket.socket() as sock:
        try:
            sock.bind((host, port if free else 0))
        except OSError as exc:
            raise ValueError("主机未配置此 IP 或端口已占用") from exc
    return host, port


def validate(cfg):
    if not isinstance(cfg, dict) or cfg.keys() != DEFAULT.keys() or not all(type(x) is str for x in cfg.values()):
        raise ValueError("接入配置无效")
    endpoint(cfg["base"])
    client = cfg["client"]
    if client:
        label = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
        match = re.fullmatch(rf"https://{label}(?:\.{label})*(?::([1-9][0-9]{{0,4}}))?/v1", client)
        if len(client) > 275 or not match or int(match[1] or 443) > 65535:
            raise ValueError("客户端别名仅支持 https://域名[:端口]/v1")
    return cfg


def load():
    return validate(json.loads(FILE.read_text())) if FILE.exists() else DEFAULT.copy()


def validate_key(key):
    if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9_-]{32,128}", key, re.ASCII):
        raise ValueError("主 API Key 需为 32–128 位字母、数字、下划线或连字符")
    return key


def identity(cfg, key):
    return dict(base=cfg["base"], keyId=hashlib.sha256(key.encode("ascii")).hexdigest()[:12])


def replace_key(value):
    validate_key(value)
    owner = KEY.stat()
    with tempfile.NamedTemporaryFile(dir=KEY.parent, delete=False) as tmp:
        try:
            tmp.write((value + "\n").encode("ascii"))
            tmp.flush()
            os.fchown(tmp.fileno(), owner.st_uid, owner.st_gid)
            os.fchmod(tmp.fileno(), 0o640)
            os.fsync(tmp.fileno())
            os.replace(tmp.name, KEY)
        except BaseException:
            os.unlink(tmp.name)
            raise


def handoff(value):
    """Only the root controller can consume this volatile, single-use Linux socket."""
    validate_key(value)
    nonce = secrets.token_hex(20)
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind("\0hf-api-" + nonce)
    server.listen(1)

    def deliver():
        deadline = time.monotonic() + 60
        with server:
            try:
                while time.monotonic() < deadline:
                    server.settimeout(max(0.01, deadline - time.monotonic()))
                    conn, _ = server.accept()
                    with conn:
                        creds = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("iII"))
                        if struct.unpack("iII", creds)[1] == RECEIVER_UID:
                            conn.sendall(value.encode("ascii"))
                            return
            except OSError:
                return

    threading.Thread(target=deliver, daemon=True).start()
    return nonce


def receive(nonce):
    if not re.fullmatch("[0-9a-f]{40}", nonce):
        raise ValueError("无效的密钥交接请求")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
        conn.settimeout(3)
        conn.connect("\0hf-api-" + nonce)
        with conn.makefile("rb") as stream:
            return validate_key(stream.read(129).decode("ascii"))


def snapshot(live):
    """Separate the gateway's actual listen address from a client-only proxy alias."""
    current = live.get("access")
    if not current:
        return None
    cfg = load()
    if current.get("base") != cfg["base"]:
        return None
    return dict(cfg, keyId=current["keyId"])
