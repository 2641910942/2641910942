"""Live API credentials. Only the primary key needs to be recoverable for host probes."""
import hashlib
import hmac
import json
import re
import secrets
import stat
import threading
import time

from admin import access
from admin import settings

MAX_CLIENTS = 128
VALID_DAYS = (0, 1, 7, 30, 90, 365)
ISSUE = ("create", "rotate")


def path():
    return access.KEY.with_name("clients.json")


def digest(value):
    return hashlib.sha256(value.encode("ascii")).hexdigest()


def identity(binding, primary, rows):
    version = json.dumps(rows, sort_keys=True, separators=(",", ":"))
    return dict(base=binding["base"], keyId=digest(primary)[:12], revision=digest(version)[:24])


def label(name):
    if not isinstance(name, str) or not re.fullmatch(r"[\w .-]{1,24}", name) or not name.strip():
        raise ValueError("名称限 1–24 个文字、数字、空格、点、下划线或连字符")
    return name.strip()


def account(row):
    return row.get("account") or "key-" + row["digest"][:12]


def validate(rows):
    if not isinstance(rows, list) or len(rows) > MAX_CLIENTS:
        raise ValueError("最多保留 128 个客户端 Key")
    names, ids, accounts = set(), set(), set()
    for item in rows:
        if (not isinstance(item, dict) or item.keys() - {"account"} != {"name", "digest", "enabled", "expires"}
                or ("account" in item and (not isinstance(item["account"], str)
                    or not re.fullmatch("key-[0-9a-f]{12}", item["account"])))
                or type(item["enabled"]) is not bool or type(item["expires"]) is not int
                or not 0 <= item["expires"] < 253402300800
                or not isinstance(item["digest"], str) or not re.fullmatch("[0-9a-f]{64}", item["digest"])):
            raise ValueError("客户端 Key 格式错误")
        name, uid = label(item["name"]).casefold(), item["digest"][:12]
        if name in names or uid in ids or account(item) in accounts:
            raise ValueError("名称或密钥重复")
        accounts.add(account(item))
        names.add(name)
        ids.add(uid)
    return rows


def load():
    file = path()
    try:
        info = file.lstat()
    except FileNotFoundError:
        return []
    if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o027 or info.st_size > 65536:
        raise ValueError("客户端 Key 文件权限或大小错误")
    doc = json.loads(file.read_text())
    if not isinstance(doc, dict) or doc.get("version") != 1:
        raise ValueError("未知客户端 Key 格式")
    return validate(doc.get("keys"))


def save(rows):
    doc = dict(version=1, keys=validate(rows))
    settings.write_atomic(path(), json.dumps(doc, ensure_ascii=False), 0o640, owner=access.KEY.stat())


def operation(req):
    """Allowlist non-secret job fields. Revalidate in the privileged controller."""
    op = req["op"]
    if op not in (*ISSUE, "enable", "disable", "revoke"):
        raise ValueError("未知密钥操作")
    edit = dict(op=op)
    if op == "create":
        edit["name"] = label(req["name"])
    else:
        if not re.fullmatch("[a-f0-9]{12}", req["id"]):
            raise ValueError("无效密钥指纹")
        edit["id"] = req["id"]
    if op in ISSUE:
        days = req["days"]
        if type(days) is not int or days not in VALID_DAYS:
            raise ValueError("无效有效期")
        edit["days"] = days
    return edit


def change(rows, req, secret):
    edit = operation(req)
    op = edit["op"]
    updated = rows.copy()
    if op == "create":
        updated.append(dict(name=edit["name"], enabled=True, account="key-" + secrets.token_hex(6)))
        idx = len(rows)
    else:
        idx = next((i for i, row in enumerate(rows) if row["digest"][:12] == edit["id"]), None)
        if idx is None:
            raise ValueError("客户端 Key 已变化")
    if op in ISSUE:
        days = edit["days"]
        updated[idx] = dict(updated[idx], account=account(updated[idx]), digest=digest(access.validate_key(secret)),
                            expires=int(time.time()) + days * 86400 if days else 0)
    elif op == "revoke":
        updated.pop(idx)
    else:
        item = rows[idx]
        if op == "enable" and item["expires"] and item["expires"] <= time.time():
            raise ValueError("已过期，请轮换")
        updated[idx] = dict(item, enabled=op == "enable")
    if updated == rows:
        raise ValueError("密钥状态没有变化")
    return validate(updated)


class HotKeys:
    """One coherent key set for both request authentication and the dashboard receipt."""

    def __init__(self, binding, worker):
        self.binding = binding
        self.worker = worker
        self.lock = threading.Lock()
        self.signature = None

    @staticmethod
    def stamp(file):
        try:
            info = file.lstat()
        except FileNotFoundError:
            return None
        return info.st_ino, info.st_ctime_ns, info.st_mtime_ns, info.st_size

    def current(self):
        with self.lock:
            try:
                signature = self.stamp(access.KEY), self.stamp(path())
                if signature == self.signature:
                    return self.cached
                info = access.KEY.lstat()
                if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o027:
                    raise ValueError("主 Key 文件权限错误")
                primary = access.validate_key(access.KEY.read_text(encoding="ascii").strip())
                if primary == self.worker:
                    raise ValueError("密钥用途冲突")
            except (OSError, ValueError):
                self.signature = None
                return None, [], None

            try:
                rows = load()
                reserved = {digest(value) for value in (primary, self.worker) if value}
                if any(r["digest"] in reserved for r in rows):
                    raise ValueError("密钥用途冲突")
                receipt = identity(self.binding, primary, rows)
            except (OSError, ValueError, RecursionError):
                # A bad sidecar must never leave a revoked key live. Keep primary access.
                self.signature = None
                return primary, [], dict(base=self.binding["base"], keyId=digest(primary)[:12], revision=None)
            self.cached = primary, rows, receipt
            self.signature = signature
            return self.cached

    def identify(self, supplied):
        primary, rows, _ = self.current()
        if not primary or not 32 <= len(supplied) <= 128 or not supplied.isascii():
            return None
        if hmac.compare_digest(primary, supplied):
            return "primary"
        value = digest(supplied)
        return next((account(row) for row in rows if hmac.compare_digest(row["digest"], value) and row["enabled"]
                     and (not row["expires"] or time.time() < row["expires"])), None)

    def verify(self, supplied):
        return self.identify(supplied) is not None

    def snapshot(self):
        _, rows, receipt = self.current()
        return receipt, [dict(id=r["digest"][:12], account=account(r), name=r["name"], enabled=r["enabled"], expires=r["expires"])
                         for r in rows]
