"""Employee inference credentials; portal writes, gateway reads only."""
import hashlib
import json
from pathlib import Path
import re
import secrets
import sqlite3
import time
from contextlib import contextmanager

DB = Path("/srv/hf/employee-keys/keys.db")
PREFIX = "hf_emp_"
TOKEN_RE = re.compile(r"hf_emp_[A-Za-z0-9_-]{43}\Z", re.ASCII)
MEMBERSHIP_TTL = 900
KEY_TTL = 90 * 86400


def digest(token):
    return hashlib.sha256(token.encode("ascii")).hexdigest()


@contextmanager
def connect(path, readonly=False):
    path = Path(path)
    target = path.resolve().as_uri() + "?mode=ro" if readonly else str(path)
    db = sqlite3.connect(target, uri=readonly, timeout=2)
    db.row_factory = sqlite3.Row
    try:
        with db:
            yield db
    finally:
        db.close()


def identify(token, path=DB, *, now=None):
    if not isinstance(token, str) or not TOKEN_RE.fullmatch(token):
        return None
    now = time.time() if now is None else now
    try:
        with connect(path, True) as db:
            row = db.execute(
                "SELECT userid FROM employees WHERE key_hash=? AND blocked=0 "
                "AND membership_until>? AND key_expires>?",
                (digest(token), now, now)).fetchone()
            return row["userid"] if row else None
    except (OSError, sqlite3.Error):
        # Optional feature: missing, busy, or damaged directory denies employee keys.
        return None


def accepts(token, path=DB, *, now=None):
    return identify(token,path,now=now) is not None


class Store:
    def __init__(self, path, corp):
        self.path = Path(path)
        self.corp = corp
        with connect(self.path) as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS metadata(corp TEXT PRIMARY KEY);
                CREATE TABLE IF NOT EXISTS employees(
                    userid TEXT PRIMARY KEY, unionid TEXT NOT NULL UNIQUE,
                    name TEXT NOT NULL, blocked INTEGER NOT NULL DEFAULT 0,
                    membership_until REAL NOT NULL DEFAULT 0,
                    key_hash TEXT UNIQUE, key_suffix TEXT,
                    key_created REAL, key_expires REAL);
            """)
            db.execute("BEGIN IMMEDIATE")
            columns={r["name"] for r in db.execute("PRAGMA table_info(employees)")}
            for name,decl in (("dept_ids","TEXT NOT NULL DEFAULT '[]'"),("directory_active","INTEGER"),
                              ("directory_seen","REAL NOT NULL DEFAULT 0"),("last_login","REAL NOT NULL DEFAULT 0"),
                              ("session_epoch","INTEGER NOT NULL DEFAULT 0")):
                if name not in columns:
                    db.execute(f"ALTER TABLE employees ADD COLUMN {name} {decl}")
            db.execute("CREATE TABLE IF NOT EXISTS departments(id INTEGER PRIMARY KEY, parent INTEGER, name TEXT NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS employee_actions(id INTEGER PRIMARY KEY, ts REAL NOT NULL, userid TEXT NOT NULL, action TEXT NOT NULL, source TEXT NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS directory_sync(id INTEGER PRIMARY KEY CHECK(id=1), last_success REAL NOT NULL DEFAULT 0, last_attempt REAL NOT NULL DEFAULT 0, error TEXT NOT NULL DEFAULT '')")
            db.execute("INSERT OR IGNORE INTO directory_sync(id) VALUES(1)")
            existing = db.execute("SELECT corp FROM metadata").fetchall()
            if not existing:
                db.execute("INSERT INTO metadata VALUES(?)", (corp,))
            elif len(existing) != 1 or existing[0]["corp"] != corp:
                raise ValueError("Credential database belongs to another DingTalk organization")
        self.path.chmod(0o640)

    def verify_member(self, member, *, now=None, enroll=False, session=False, expected_epoch=None):
        now = time.time() if now is None else now
        with connect(self.path) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT unionid,blocked,session_epoch FROM employees WHERE userid=?",
                             (member["userid"],)).fetchone()
            if row is None:
                if not enroll or expected_epoch is not None:
                    return None if session else False
                db.execute("INSERT INTO employees(userid,unionid,name,membership_until,dept_ids,last_login) VALUES(?,?,?,?,?,?)",
                           (member["userid"], member["unionid"], member["name"], now + MEMBERSHIP_TTL,
                            json.dumps(member.get("dept_ids",[])),now))
                return 0 if session else True
            if (row["unionid"] != member["unionid"] or row["blocked"] or
                    (expected_epoch is not None and row["session_epoch"]!=expected_epoch)):
                return None if session else False
            db.execute("UPDATE employees SET name=?,membership_until=?,dept_ids=coalesce(?,dept_ids),"
                       "last_login=CASE WHEN ? THEN ? ELSE last_login END WHERE userid=?",
                       (member["name"], now+MEMBERSHIP_TTL,
                        json.dumps(member["dept_ids"]) if "dept_ids" in member else None,
                        enroll,now,member["userid"]))
            return row["session_epoch"] if session else True

    def get(self, userid):
        with connect(self.path, True) as db:
            row = db.execute("SELECT userid,name,blocked,membership_until,key_suffix,key_created,key_expires,session_epoch "
                             "FROM employees WHERE userid=?", (userid,)).fetchone()
            return dict(row) if row else None

    def members(self):
        with connect(self.path, True) as db:
            return [dict(r) for r in db.execute("SELECT userid,unionid FROM employees WHERE blocked=0 AND "
                        "(key_hash IS NOT NULL OR last_login>?)",(time.time()-8*3600,))]

    def list(self):
        with connect(self.path, True) as db:
            return self._list(db)

    @staticmethod
    def _list(db):
        rows=[dict(r) for r in db.execute(
            "SELECT userid,name,blocked,membership_until,key_suffix,key_created,key_expires,dept_ids,"
            "directory_active,directory_seen,last_login FROM employees ORDER BY userid")]
        for row in rows:
            row["dept_ids"]=json.loads(row["dept_ids"])
        return rows

    def issue(self, userid, *, now=None, expected_epoch=None):
        now = time.time() if now is None else now
        token = PREFIX + secrets.token_urlsafe(32)
        with connect(self.path) as db:
            updated = db.execute("UPDATE employees SET key_hash=?,key_suffix=?,key_created=?,key_expires=? "
                                 "WHERE userid=? AND blocked=0 AND membership_until>? AND (? IS NULL OR session_epoch=?)",
                                 (digest(token), token[-6:], now, now+KEY_TTL, userid, now,expected_epoch,expected_epoch))
            if updated.rowcount != 1:
                raise PermissionError("Employee authorization unavailable")
        return token

    def revoke(self, userid, *, block=False, expected_epoch=None, source="self"):
        with connect(self.path) as db:
            updated = db.execute("UPDATE employees SET key_hash=NULL,key_suffix=NULL,key_created=NULL,key_expires=NULL,"
                                 "blocked=CASE WHEN ? THEN 1 ELSE blocked END,"
                                 "membership_until=CASE WHEN ? THEN 0 ELSE membership_until END,"
                                 "last_login=CASE WHEN ? THEN 0 ELSE last_login END,"
                                 "session_epoch=session_epoch+? WHERE userid=? AND (? IS NULL OR session_epoch=?)",
                                 (block,block,block,int(block),userid,expected_epoch,expected_epoch))
            if updated.rowcount==1:
                db.execute("INSERT INTO employee_actions(ts,userid,action,source) VALUES(?,?,?,?)",
                           (time.time(),userid,"disable" if block else "revoke",source))
                return True
            return False

    def enable(self, userid, *, source="cli"):
        with connect(self.path) as db:
            updated=db.execute("UPDATE employees SET blocked=0,membership_until=0,last_login=0,session_epoch=session_epoch+1 WHERE userid=? AND blocked=1",
                              (userid,))
            if updated.rowcount==1:
                db.execute("INSERT INTO employee_actions(ts,userid,action,source) VALUES(?,?,?,?)",
                           (time.time(),userid,"enable",source))
                return True
            return False

    def invalidate_membership(self, userid, expected_epoch=None):
        # A confirmed departure removes the API key but does not silently enrol later.
        with connect(self.path) as db:
            db.execute("UPDATE employees SET key_hash=NULL,key_suffix=NULL,key_created=NULL,key_expires=NULL,"
                       "membership_until=0,last_login=0,session_epoch=session_epoch+1 WHERE userid=? AND (? IS NULL OR session_epoch=?)",
                       (userid,expected_epoch,expected_epoch))

    def directory(self):
        with connect(self.path,True) as db:
            db.execute("BEGIN")
            return self._directory(db)

    @staticmethod
    def _directory(db):
        return {"departments":[dict(r) for r in db.execute("SELECT * FROM departments ORDER BY id")],
                "sync":dict(db.execute("SELECT last_success,last_attempt,error FROM directory_sync WHERE id=1").fetchone())}

    def snapshot(self):
        # Same read snapshot across employee rows and department hierarchy.
        with connect(self.path,True) as db:
            db.execute("BEGIN")
            events=[dict(r) for r in db.execute("SELECT ts,userid,action,source FROM employee_actions ORDER BY id DESC LIMIT 50")]
            return dict(employees=self._list(db),actions=events,**self._directory(db))

    def sync_error(self):
        with connect(self.path) as db:
            db.execute("UPDATE directory_sync SET last_attempt=?,error=? WHERE id=1",
                       (time.time(),"钉钉组织同步失败，保留上次完整名单"))

    def sync_directory(self, departments, members):
        # Full snapshot only; no deletion or automatic granting of inference credentials.
        now=time.time()
        with connect(self.path) as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("DELETE FROM departments")
            db.executemany("INSERT INTO departments(id,parent,name) VALUES(?,?,?)",
                           [(d["id"],d["parent"],d["name"]) for d in departments])
            for member in members:
                existing=db.execute("SELECT unionid FROM employees WHERE userid=?",(member["userid"],)).fetchone()
                if existing and existing["unionid"]!=member["unionid"]:
                    raise ValueError("Directory identity conflict")
                db.execute("""INSERT INTO employees(userid,unionid,name,dept_ids,directory_active,directory_seen)
                    VALUES(?,?,?,?,?,?) ON CONFLICT(userid) DO UPDATE SET name=excluded.name,
                    dept_ids=excluded.dept_ids,directory_active=excluded.directory_active,directory_seen=excluded.directory_seen""",
                    (member["userid"],member["unionid"],member["name"],json.dumps(member["dept_ids"]),
                     member["active"],now))
                if member["active"] is False:
                    db.execute("UPDATE employees SET key_hash=NULL,key_suffix=NULL,key_created=NULL,key_expires=NULL,"
                               "membership_until=0,last_login=0,session_epoch=session_epoch+1 WHERE userid=?",(member["userid"],))
            db.execute("UPDATE directory_sync SET last_success=?,last_attempt=?,error='' WHERE id=1",(now,now))
