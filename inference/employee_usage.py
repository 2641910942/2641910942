"""Durable employee usage from actual backend usage fields, never from prompt estimates."""
from datetime import datetime, timedelta, timezone
import io
import json
import re
from pathlib import Path
import sqlite3
import time

from employee_keys import connect

DB = Path("/srv/hf/telemetry/employee-usage.db")
CHINA = timezone(timedelta(hours=8))
MAX_JSON = 16 * 1024 * 1024
MAX_LINE = 1024 * 1024
USAGE_FRAME=re.compile(rb'"choices"\s*:\s*\[\s*\]')


def day(now):
    return datetime.fromtimestamp(now, CHINA).date().isoformat()


class Ledger:
    def __init__(self, path):
        self.path = Path(path)
        with connect(self.path) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS usage_day(
                userid TEXT NOT NULL, day TEXT NOT NULL, requests INTEGER NOT NULL DEFAULT 0,
                completed INTEGER NOT NULL DEFAULT 0, failed INTEGER NOT NULL DEFAULT 0,
                metered INTEGER NOT NULL DEFAULT 0, input INTEGER NOT NULL DEFAULT 0,
                output INTEGER NOT NULL DEFAULT 0, cached INTEGER NOT NULL DEFAULT 0,
                last REAL NOT NULL DEFAULT 0, PRIMARY KEY(userid,day))""")
        self.path.chmod(0o640)

    def start(self, userid, now=None):
        now = time.time() if now is None else now
        stamp = day(now)
        with connect(self.path) as db:
            db.execute("""INSERT INTO usage_day(userid,day,requests,last) VALUES(?,?,1,?)
                ON CONFLICT(userid,day) DO UPDATE SET requests=requests+1,last=max(last,excluded.last)""",
                       (userid,stamp,now))
        return stamp

    def finish(self, userid, stamp, ok, usage, now=None):
        now = time.time() if now is None else now
        with connect(self.path) as db:
            updated = db.execute("""UPDATE usage_day SET completed=completed+?,failed=failed+?,
                metered=metered+?,input=input+?,output=output+?,cached=cached+?,last=max(last,?)
                WHERE userid=? AND day=?""",
                (int(ok),int(not ok),int(usage is not None),*(usage or (0,0,0)),now,userid,stamp))
            if updated.rowcount != 1:
                raise RuntimeError("Missing employee usage request")


def totals(path=DB, now=None):
    """Read only from the panel; missing ledger is not the same as known zero."""
    now = time.time() if now is None else now
    with connect(path, True) as db:
        cols = ("requests","completed","failed","metered","input","output","cached")
        all_rows = db.execute("SELECT userid,"+",".join("sum("+c+") AS "+c for c in cols)+
                              ",max(last) AS last FROM usage_day GROUP BY userid").fetchall()
        today = {r["userid"]:dict(r) for r in db.execute("SELECT * FROM usage_day WHERE day=?", (day(now),))}
        return {r["userid"]:{"total":dict(r), "today":today.get(r["userid"])} for r in all_rows}


def exact_usage(value):
    if not isinstance(value,dict):
        return None
    p,c=value.get("prompt_tokens"),value.get("completion_tokens")
    details=value.get("prompt_tokens_details")
    cache=details.get("cached_tokens",0) if isinstance(details,dict) else 0
    if type(p) is not int or type(c) is not int or not 0<=p<=10**9 or not 0<=c<=10**9:
        return None
    # Prompt/output counts remain valid if the optional cached-token field is absent.
    return p,c,cache if type(cache) is int and 0<=cache<=p else 0


class Meter:
    """Observe only response bytes in memory. Streaming values are cumulative; only final usage counts."""
    def __init__(self, sse=False, chunked=False, supported=True, expected=None):
        self.sse,self.chunked,self.supported=sse,chunked,supported
        self.expected,self.received=expected,0
        self.buffer=bytearray()
        self.skipping=False
        self.usage=None
        self.complete=False
        self.overflow=False

    def feed(self, raw):
        if not self.supported:
            return
        if self.chunked:
            prefix,sep,tail=raw.partition(b"\r\n")
            if not sep:
                self.supported=False; return
            try:
                n=int(prefix,16)
            except ValueError:
                self.supported=False; return
            if n==0:
                return
            if len(tail)!=n+2 or not tail.endswith(b"\r\n"):
                self.supported=False; return
            raw=tail[:-2]
        self.received+=len(raw)
        if not self.sse:
            if len(self.buffer)+len(raw)>MAX_JSON:
                self.buffer.clear();self.overflow=True
            if not self.overflow:
                self.buffer.extend(raw)
            return
        parts=raw.split(b"\n")
        for i,part in enumerate(parts):
            ending=i<len(parts)-1
            if not self.skipping:
                if len(self.buffer)+len(part)>MAX_LINE:
                    self.buffer.clear();self.skipping=True
                else:
                    self.buffer.extend(part)
            if ending:
                if not self.skipping:
                    self.line(bytes(self.buffer).rstrip(b"\r"))
                self.buffer.clear();self.skipping=False

    def line(self,line):
        if not line.startswith(b"data:"):
            return
        data=line[5:].strip()
        if data==b"[DONE]":
            self.complete=True; return
        if b'"usage"' not in data or not USAGE_FRAME.search(data):
            return
        try:
            value=json.loads(data)
        except (ValueError,UnicodeError,RecursionError):
            return
        # Helios sends a terminal usage-only chunk with choices=[] even for n>1.
        if isinstance(value,dict) and value.get("choices")==[]:
            valid=exact_usage(value.get("usage"))
            if valid is not None:
                self.usage=valid

    def finish(self):
        if not self.supported or (self.expected is not None and self.expected!=self.received):
            return False,None
        if not self.sse and not self.overflow:
            try:
                body=json.loads(self.buffer)
                if isinstance(body,dict) and isinstance(body.get("choices"),list) and not body.get("error"):
                    self.complete=True
                    self.usage=exact_usage(body.get("usage"))
            except (ValueError,UnicodeError,RecursionError):
                pass
        return self.complete,self.usage


class Writer:
    """Wrap the pinned router's body writer; one write per complete HTTP chunk."""
    def __init__(self, original, meter):
        self.original,self.meter=original,meter

    def write(self,data):
        # Never delay or alter actual forwarding; a disconnected client yields unknown usage.
        result=self.original.write(data)
        try:
            self.meter.feed(data)
        except Exception:
            self.meter.supported=False
        return result

    def __getattr__(self,name):
        return getattr(self.original,name)


def request_usage(handler,size):
    """Employee-only: request the standard final usage chunk. Do not change prompts or tool fields."""
    raw=handler.rfile.read(size)
    if len(raw)!=size:
        return None
    try:
        body=json.loads(raw)
        if isinstance(body,dict) and body.get("stream") is True:
            options=body.get("stream_options")
            if options is None or isinstance(options,dict):
                options=options or {}
                existing=options.get("include_usage")
                if existing is None or existing is False:
                    body["stream_options"]={**options,"include_usage":True}
                    rewritten=json.dumps(body,ensure_ascii=False,separators=(",",":"),allow_nan=False).encode()
                    if len(rewritten)<=MAX_JSON:
                        raw=rewritten
    except (ValueError,UnicodeError,RecursionError):
        pass  # Invalid JSON is still handled by the original gateway.
    original=handler.rfile
    oldlen=handler.headers["Content-Length"]
    handler.rfile=io.BytesIO(raw)
    handler.headers.replace_header("Content-Length",str(len(raw)))
    return original,oldlen
