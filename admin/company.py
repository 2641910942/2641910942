"""Company scheduling and accounts. Each directory has a single writer and read-only peers."""
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
import hashlib
import json
import re
import secrets
import sqlite3
import threading
import time

from admin import client_keys
from admin import settings

TZ = timezone(timedelta(hours=8))
PREFIX = "sk-dd-"
STALE = 86400
DEFAULT = dict(base=4, burst=16, borrow=True, priority=1, queue=16, fair=True,
               shortK=64, age=15, rate=60, failures=5)
PERSONAL = {"base", "burst", "borrow", "priority", "queue"}
LIMITS = {"base": (1, 64), "burst": (1, 64), "priority": (1, 5), "queue": (0, 128),
          "shortK": (1, 1024), "age": (1, 120), "rate": (1, 10000), "failures": (1, 1000)}


def validate(rule, personal=False):
    if not isinstance(rule, dict) or rule.keys() != (PERSONAL if personal else DEFAULT.keys()):
        raise ValueError("调度字段不完整")
    for key, value in rule.items():
        if key in LIMITS:
            lo, hi = LIMITS[key]
            if type(value) is not int or not lo <= value <= hi:
                raise ValueError(f"{key} 范围为 {lo}–{hi}")
        elif type(value) is not bool:
            raise ValueError("开关值无效")
    if rule["burst"] < rule["base"]:
        raise ValueError("借用上限不能低于基础并发")
    return rule


def initial():
    return dict(revision="initial", defaults=DEFAULT.copy(), people={})


def effective(policy, account):
    person = policy["people"].get(account, {})
    rule = policy["defaults"] | person.get("rule", {})
    rule["borrow"] = rule["borrow"] and policy["defaults"]["borrow"]
    rule["enabled"] = person.get("enabled", True)
    return rule


def period_start(period, today):
    if period == "day":
        return today
    if period == "week":
        return today - timedelta(days=today.weekday())
    if period == "month":
        return today.replace(day=1)
    raise ValueError("统计周期无效")


@contextmanager
def database(path, *, write=False):
    uri = path.as_uri() + ("?mode=rwc" if write else "?mode=ro")
    with closing(sqlite3.connect(uri, uri=True, timeout=5)) as cx, cx:
        cx.row_factory = sqlite3.Row
        yield cx


class Company:
    def __init__(self, root):
        self.path = root / "control/policy.json"
        self.guard = root / "guard/policy.sha256"
        self.staff = root / "identity/staff.sqlite"
        self.usage = root / "usage/daily.sqlite"
        self.lock = threading.Lock()
        self.cached = None
        self.stamp = None

    def initialize(self, *, reviewed=False):
        """Installer only. Never infer a fresh deployment from a missing policy."""
        if self.guard.exists():
            self.policy()
            return
        if not reviewed and any(p.exists() for p in (self.staff, self.usage, self.path)):
            raise ValueError("已有企业数据，须先核验授权备份并迁移策略")
        doc = json.loads(self.path.read_text()) if self.path.exists() else initial()
        if (not isinstance(doc, dict) or "installation" in doc
                or (self.staff.exists() and not self.path.exists())):
            raise ValueError("授权文件不完整，请恢复匹配的备份")
        doc.update(installation=secrets.token_hex(16), revision=secrets.token_hex(12))
        self._publish(doc)
        self.policy()

    @staticmethod
    def _validate_policy(doc):
        if (not isinstance(doc, dict) or set(doc) != {"defaults", "people", "revision", "installation"}
                or not re.fullmatch("[a-f0-9]{32}", doc["installation"])
                or not isinstance(doc["people"], dict)):
            raise ValueError("调度配置无效")
        validate(doc["defaults"])
        for who, item in doc["people"].items():
            if (not re.fullmatch(r"(?:dd-[a-f0-9]{32}|key-[a-f0-9]{12})", who)
                    or not isinstance(item, dict) or item.keys() - {"rule", "enabled", "revoked"}
                    or type(item.get("revoked", 0)) is not int or item.get("revoked", 0) < 0):
                raise ValueError("调度账户无效")
            if "rule" in item:
                validate(item["rule"], True)
            if type(item.get("enabled", True)) is not bool:
                raise ValueError("账户状态错误")
        if not re.fullmatch("[a-f0-9]{24}", doc["revision"]):
            raise ValueError("版本无效")

    def _publish(self, doc):
        self._validate_policy(doc)
        # An interrupted two-file update must stop managed access, even after reboot.
        body = json.dumps(doc, ensure_ascii=False, allow_nan=False)
        settings.write_atomic(self.path, body, 0o640)
        settings.write_atomic(self.guard, hashlib.sha256(body.encode()).hexdigest(), 0o640)

    def policy(self):
        with self.lock:
            try:
                stamp = tuple((st.st_ino, st.st_ctime_ns, st.st_size)
                              for st in (self.path.stat(), self.guard.stat()))
            except FileNotFoundError:
                raise ValueError("调度配置或版本凭据丢失") from None
            if stamp != self.stamp:
                body = self.path.read_bytes()
                if hashlib.sha256(body).hexdigest() != self.guard.read_text():
                    raise ValueError("调度配置与版本凭据不匹配")
                doc = json.loads(body)
                self._validate_policy(doc)
                self.cached, self.stamp = doc, stamp
            return self.cached

    def edit(self, req, live):
        # Serialized by the administration server. Never accept a browser-supplied identity mapping.
        doc = self.policy()
        if req["revision"] != doc["revision"]:
            raise ValueError("调度配置已变化，请刷新")
        who, op = req["account"], req["op"]
        updated = dict(doc, revision=secrets.token_hex(12), people=doc["people"].copy())
        if who == "" and op == "save":
            updated["defaults"] = validate(req["rule"])
        else:
            if not isinstance(who, str) or who not in self.directory(live):
                raise ValueError("账户不存在或当前不在线")
            item = dict(doc["people"].get(who, {}))
            if op == "save":
                item["rule"] = validate(req["rule"], True)
            elif op == "reset":
                item.pop("rule", None)
            elif op in ("disable", "enable") and who.startswith("dd-"):
                item["enabled"] = op == "enable"
                if op == "disable":
                    item["revoked"] = time.time_ns() // 1_000_000
            else:
                raise ValueError("未知调度操作")
            updated["people"][who] = item
        self._publish(updated)
        return updated["revision"]

    def init_staff(self, *, reviewed=False):
        installation = self.policy()["installation"]
        existing = self.staff.exists()
        with database(self.staff, write=True) as cx:
            cx.execute("BEGIN IMMEDIATE")
            cx.execute("CREATE TABLE IF NOT EXISTS binding(installation TEXT PRIMARY KEY)")
            if not cx.execute("SELECT 1 FROM binding").fetchone():
                if existing and not reviewed:
                    raise ValueError("旧员工库需先核验并迁移")
                cx.execute("INSERT INTO binding VALUES(?)", (installation,))
            self._check_binding(cx)
            cx.execute("""CREATE TABLE IF NOT EXISTS accounts(
                account TEXT PRIMARY KEY, name TEXT NOT NULL, userid TEXT NOT NULL, digest TEXT UNIQUE,
                issued INTEGER NOT NULL DEFAULT 0, checked INTEGER NOT NULL, active INTEGER NOT NULL)""")
            columns = {r["name"] for r in cx.execute("PRAGMA table_info(accounts)")}
            for name in ("version", "generation"):
                if name not in columns:
                    cx.execute(f"ALTER TABLE accounts ADD COLUMN {name} INTEGER NOT NULL DEFAULT 0")
        self.staff.chmod(0o640)

    def _check_binding(self, cx):
        doc = self.policy()
        if not cx.execute("SELECT 1 FROM binding WHERE installation=?", (doc["installation"],)).fetchone():
            raise ValueError("员工库与策略属于不同安装")
        return doc

    @staticmethod
    def identity(corp, union):
        return "dd-" + hashlib.sha256(f"{corp}\0{union}".encode()).hexdigest()[:32]

    def login(self, corp, union, userid, name, *, session=False):
        # Stable across key changes and display name changes. Do not store DingTalk tokens.
        who = self.identity(corp, union)
        with database(self.staff, write=True) as cx:
            self._check_binding(cx)
            row = cx.execute("""INSERT INTO accounts(account,name,userid,checked,active,version) VALUES(?,?,?,?,1,?)
                ON CONFLICT(account) DO UPDATE SET name=excluded.name, userid=excluded.userid,
                checked=excluded.checked, active=1,version=excluded.version RETURNING generation""",
                             (who, name, userid, int(time.time()), time.time_ns())).fetchone()
        return (who, row["generation"]) if session else who

    def due(self):
        with database(self.staff) as cx:
            return cx.execute("SELECT account,userid,checked,version FROM accounts WHERE active AND checked<=?",
                              (int(time.time()) - 3600,)).fetchall()

    def recheck(self, row, name):
        # Do not overwrite a more recent interactive login.
        with database(self.staff, write=True) as cx:
            match = row["account"], row["userid"], row["version"]
            if name:
                cx.execute("UPDATE accounts SET name=?,checked=?,version=? WHERE account=? AND userid=? AND version=?",
                           (name, int(time.time()), time.time_ns(), *match))
            else:
                self._deactivate(cx, *match)

    @staticmethod
    def _deactivate(cx, who, userid, through):
        cx.execute("""UPDATE accounts SET active=0,digest=NULL,issued=0,generation=generation+1,version=?
                      WHERE account=? AND (? IS NULL OR userid=?) AND version<=? AND active""",
                   (time.time_ns(), who, userid, userid, through))

    def deactivate(self, corp, union, userid, through):
        with database(self.staff, write=True) as cx:
            self._check_binding(cx)
            self._deactivate(cx, self.identity(corp, union), userid, through)

    def authenticate(self, supplied):
        if not self.staff.exists():
            return None
        with database(self.staff) as cx:
            doc = self._check_binding(cx)
            row = cx.execute("SELECT account, issued, checked, active FROM accounts WHERE digest=?",
                             (client_keys.digest(supplied),)).fetchone()
        if not row or not row["active"] or time.time() - row["checked"] >= STALE:
            return None
        item = doc["people"].get(row["account"], {})
        if item.get("enabled", True) and row["issued"] > item.get("revoked", 0):
            return row["account"]
        return None

    def claim(self, who, previous, generation=None):
        # Compare the expected fingerprint in the same transaction. Two tabs cannot overwrite a new key.
        token = PREFIX + secrets.token_urlsafe(32)
        with database(self.staff, write=True) as cx:
            cx.execute("BEGIN IMMEDIATE")
            row = cx.execute("SELECT * FROM accounts WHERE account=?", (who,)).fetchone()
            now = time.time_ns() // 1_000_000
            item = self._check_binding(cx)["people"].get(who, {})
            if (not row or not row["active"] or time.time() - row["checked"] >= STALE
                    or (generation is not None and generation != row["generation"])
                    or not item.get("enabled", True)):
                raise ValueError("当前账户不能领取 Key")
            if previous != (row["digest"] or "")[:12]:
                raise ValueError("密钥已变化，请刷新")
            if now <= item.get("revoked", 0):
                raise ValueError("请稍后重新领取")
            cx.execute("UPDATE accounts SET digest=?,issued=? WHERE account=?",
                       (client_keys.digest(token), now, who))
        return token

    def directory(self, live, only=None):
        people = {}
        if only is None:
            for r in live.get("clients", []):
                who = r.get("account", "key-" + r["id"])
                people[who] = dict(name=r["name"], kind="手动", id=r["id"],
                                   active=r["enabled"] and (not r["expires"] or time.time() < r["expires"]))
        if self.staff.exists():
            query = "SELECT account,name,substr(digest,1,12) AS id,issued,checked,active,generation FROM accounts"
            with database(self.staff) as cx:
                self._check_binding(cx)
                for row in cx.execute(query + (" WHERE account=?" if only else ""), (only,) if only else ()):
                    people[row["account"]] = dict(name=row["name"], kind="钉钉", id=row["id"] or "",
                                                  issued=row["issued"], generation=row["generation"], active=bool(row["active"]) and
                                                  time.time() - row["checked"] < STALE)
        return people

    def init_usage(self):
        with database(self.usage, write=True) as cx:
            cx.execute("""CREATE TABLE IF NOT EXISTS daily(
               day TEXT, account TEXT, requests INTEGER, input INTEGER, output INTEGER, cached INTEGER,
               errors INTEGER, rejected INTEGER, incomplete INTEGER, missing INTEGER, PRIMARY KEY(day,account))""")
            cx.execute("CREATE INDEX IF NOT EXISTS by_person ON daily(account,day)")
        self.usage.chmod(0o640)

    def record(self, who, code, incomplete, usage, now=None):
        day = datetime.fromtimestamp(now if now is not None else time.time(), TZ).date()
        error = not 200 <= code < 300 or incomplete
        missing = usage is None and (not error or incomplete)
        with database(self.usage, write=True) as cx:
            cx.execute("""INSERT INTO daily VALUES (?,?,1,?,?,?,?,?,?,?)
                ON CONFLICT(day,account) DO UPDATE SET requests=requests+1, input=input+excluded.input,
                output=output+excluded.output,cached=cached+excluded.cached,errors=errors+excluded.errors,
                rejected=rejected+excluded.rejected,incomplete=incomplete+excluded.incomplete,
                missing=missing+excluded.missing""",
                       (day.isoformat(), who, *(usage or (0, 0, 0)), error, code == 429, incomplete, missing))

    def report(self, live, period, only=None):
        today = datetime.now(TZ).date()
        start = period_start(period, today).isoformat()
        doc = self.policy()
        current = live.get("company", {})
        people = self.directory(live, only)
        daily = {}
        if self.usage.exists():
            with database(self.usage) as cx:
                for row in cx.execute("SELECT * FROM daily WHERE day BETWEEN ? AND ?" +
                                      (" AND account=?" if only else "") + " ORDER BY day",
                                      (start, today.isoformat(), only) if only else (start, today.isoformat())):
                    daily.setdefault(row["account"], []).append(dict(row))
        rows = []
        for who in people.keys() | daily.keys():
            person = people.get(who, dict(name="历史 Key", id="", kind="历史", active=False))
            item = doc["people"].get(who, {})
            rule = effective(doc, who)
            if person["kind"] == "钉钉":
                person["active"] &= person["issued"] > item.get("revoked", 0)
            history = daily.get(who, [])
            totals = {k: sum(d[k] for d in history) for k in (
                "requests", "input", "output", "cached", "errors", "rejected", "incomplete", "missing")}
            stats = current.get("accounts", {}).get(who, {})
            rows.append(dict(person, account=who, rule=rule, custom=item.get("rule"), usage=totals, live=stats,
                             active=person["active"] and rule["enabled"], history=history if only else []))
        rows.sort(key=lambda r: (-(r["usage"]["input"] + r["usage"]["output"]), r["account"]))
        result = dict(period=period, start=start, end=today.isoformat(), online=bool(current),
                      synced=current.get("revision") == doc["revision"], rows=rows)
        if not only:
            result.update(revision=doc["revision"], defaults=doc["defaults"], dropped=current.get("dropped", 0))
        return result


def installed():
    root = settings.ROOT / "company"
    return Company(root) if root.is_dir() else None
