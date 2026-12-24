"""Private panel-to-SSO control socket; no key material and no arbitrary commands."""
import json
import os
from pathlib import Path
import socket
import socketserver
import stat
import struct
import threading
import time

SOCKET=Path("/srv/hf/employee-control/admin.sock")
MAX_REQUEST=4096
MAX_REPLY=32*1024*1024


class Sync:
    def __init__(self,store,client):
        self.store,self.client=store,client
        self.event=threading.Event()
        self.lock=threading.Lock()
        self.running=False

    def trigger(self):
        self.event.set()

    def loop(self,stop):
        while not stop.is_set():
            self.event.clear()
            with self.lock:
                self.running=True
            try:
                depts,users=self.client.directory()
                self.store.sync_directory(depts,users)
            except Exception:
                try: self.store.sync_error()
                except Exception: print("Employee directory sync status unavailable",flush=True)
            finally:
                with self.lock:
                    self.running=False
            self.event.wait(900)

    def status(self):
        with self.lock:
            return self.running or self.event.is_set()


def dispatch(store,sync,req):
    if not isinstance(req,dict):
        raise ValueError("Invalid control command")
    action=req.get("action")
    if action=="list" and set(req)=={"action"}:
        return dict(employees=store.list(), **store.directory(),syncing=sync.status())
    if action=="sync" and set(req)=={"action"}:
        sync.trigger()
        return {"ok":True,"queued":True}
    if set(req)!={"action","userid"} or action not in ("disable","enable","revoke"):
        raise ValueError("Invalid control command")
    uid=req["userid"]
    if not isinstance(uid,str) or not uid or len(uid)>256:
        raise ValueError("Invalid employee")
    if action=="enable":
        found=store.enable(uid)
    else:
        found=store.revoke(uid,block=action=="disable")
    if not found:
        raise ValueError("Employee not found")
    return {"ok":True,"employee":store.get(uid)}


def server(store,sync,path,allowed_uid):
    path=Path(path)
    try:
        info=path.lstat()
    except FileNotFoundError:
        info=None
    if info:
        if not stat.S_ISSOCK(info.st_mode) or info.st_uid!=os.getuid():
            raise RuntimeError("Unsafe employee control socket path")
        with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as check:
            check.settimeout(1)
            try:
                check.connect(str(path))
            except ConnectionRefusedError:
                path.unlink()
            else:
                raise RuntimeError("Employee control socket already running")

    class Handler(socketserver.StreamRequestHandler):
        def handle(self):
            self.connection.settimeout(5)
            try:
                peer=self.connection.getsockopt(socket.SOL_SOCKET,socket.SO_PEERCRED,struct.calcsize("iII"))
                if struct.unpack("iII",peer)[1]!=allowed_uid:
                    return
                raw=self.rfile.readline(MAX_REQUEST+1)
                if len(raw)>MAX_REQUEST or not raw.endswith(b"\n"):
                    raise ValueError("Invalid control message")
                result=dispatch(store,sync,json.loads(raw))
                data=json.dumps(result,ensure_ascii=False,separators=(",",":")).encode()
                if len(data)>MAX_REPLY:
                    raise ValueError("Employee snapshot too large")
            except ValueError:
                data=b'{"error":"Invalid employee control request"}'
            except Exception:
                data=b'{"error":"Employee control unavailable"}'
            try:
                self.wfile.write(data+b"\n")
            except OSError:
                pass

    result=socketserver.ThreadingUnixStreamServer(str(path),Handler)
    result.daemon_threads=True
    path.chmod(0o660)
    return result


def call(req,path=SOCKET):
    raw=json.dumps(req,ensure_ascii=False,separators=(",",":")).encode()+b"\n"
    if len(raw)>MAX_REQUEST:
        raise ValueError("Invalid control message")
    with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as s:
        s.settimeout(5)
        s.connect(str(path))
        s.sendall(raw)
        with s.makefile("rb") as stream:
            data=stream.readline(MAX_REPLY+2)
    if len(data)>MAX_REPLY+1 or not data.endswith(b"\n"):
        raise OSError("Employee control response unavailable")
    value=json.loads(data)
    if not isinstance(value,dict) or value.get("error"):
        raise ValueError("Employee control rejected request")
    return value
