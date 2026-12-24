"""Employee inference credentials; portal writes, gateway reads only."""
import hashlib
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


def accepts(token, path=DB, *, now=None):
    if not isinstance(token, str) or not TOKEN_RE.fullmatch(token):
        return False
    now = time.time() if now is None else now
    try:
        with connect(path, True) as db:
            row = db.execute(
                "SELECT 1 FROM employees WHERE key_hash=? AND blocked=0 "
                "AND membership_until>? AND key_expires>?",
                (digest(token), now, now)).fetchone()
            return row is not None
    except (OSError, sqlite3.Error):
        # Optional feature: missing, busy, or damaged directory denies employee keys.
        return False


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
            existing = db.execute("SELECT corp FROM metadata").fetchall()
            if not existing:
                db.execute("INSERT INTO metadata VALUES(?)", (corp,))
            elif len(existing) != 1 or existing[0]["corp"] != corp:
                raise ValueError("Credential database belongs to another DingTalk organization")
        self.path.chmod(0o640)

    def verify_member(self, member, *, now=None, enroll=False):
        now = time.time() if now is None else now
        with connect(self.path) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT unionid,blocked FROM employees WHERE userid=?",
                             (member["userid"],)).fetchone()
            if row is None:
                if not enroll:
                    return False
                db.execute("INSERT INTO employees(userid,unionid,name,membership_until) VALUES(?,?,?,?)",
                           (member["userid"], member["unionid"], member["name"], now + MEMBERSHIP_TTL))
                return True
            if row["unionid"] != member["unionid"] or row["blocked"]:
                return False
            db.execute("UPDATE employees SET name=?,membership_until=? WHERE userid=?",
                       (member["name"], now+MEMBERSHIP_TTL, member["userid"]))
            return True

    def get(self, userid):
        with connect(self.path, True) as db:
            row = db.execute("SELECT userid,name,blocked,membership_until,key_suffix,key_created,key_expires "
                             "FROM employees WHERE userid=?", (userid,)).fetchone()
            return dict(row) if row else None

    def members(self):
        with connect(self.path, True) as db:
            return [dict(r) for r in db.execute("SELECT userid,unionid FROM employees WHERE blocked=0")]

    def list(self):
        with connect(self.path, True) as db:
            return [dict(r) for r in db.execute(
                "SELECT userid,name,blocked,membership_until,key_suffix,key_created,key_expires FROM employees ORDER BY userid")]

    def issue(self, userid, *, now=None):
        now = time.time() if now is None else now
        token = PREFIX + secrets.token_urlsafe(32)
        with connect(self.path) as db:
            updated = db.execute("UPDATE employees SET key_hash=?,key_suffix=?,key_created=?,key_expires=? "
                                 "WHERE userid=? AND blocked=0 AND membership_until>?",
                                 (digest(token), token[-6:], now, now+KEY_TTL, userid, now))
            if updated.rowcount != 1:
                raise PermissionError("Employee authorization unavailable")
        return token

    def revoke(self, userid, *, block=False):
        with connect(self.path) as db:
            updated = db.execute("UPDATE employees SET key_hash=NULL,key_suffix=NULL,key_created=NULL,key_expires=NULL,"
                                 "blocked=CASE WHEN ? THEN 1 ELSE blocked END,"
                                 "membership_until=CASE WHEN ? THEN 0 ELSE membership_until END WHERE userid=?",
                                 (block, block, userid))
            return updated.rowcount == 1

    def enable(self, userid):
        with connect(self.path) as db:
            return db.execute("UPDATE employees SET blocked=0,membership_until=0 WHERE userid=?",
                              (userid,)).rowcount == 1

    def invalidate_membership(self, userid):
        # A confirmed departure removes the API key but does not silently enrol later.
        with connect(self.path) as db:
            db.execute("UPDATE employees SET key_hash=NULL,key_suffix=NULL,key_created=NULL,key_expires=NULL,"
                       "membership_until=0 WHERE userid=?", (userid,))
