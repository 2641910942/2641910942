"""Organization, true token accounting, panel mutations, and API isolation."""
from contextlib import ExitStack
import http.client
import json
import os
from pathlib import Path
import socket
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import dingtalk_sso as ding
import employee_control as control
import employee_keys as keys
import employee_usage as usage
import gateway
import panel
import runtime
from test_stack import live, ThreadingHTTPServer, FakeBackend, KEY
from test_employee_sso import CFG,ALICE,BOB


class Backend(FakeBackend):
    def do_POST(self):
        body=json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.events.append(body)
        stat={"prompt_tokens":123,"completion_tokens":45,"total_tokens":168,
              "prompt_tokens_details":{"cached_tokens":32}}
        if body.get("stream"):
            data=b'data: {"choices":[{"delta":{"content":"hello"}}],"usage":null}\n\n'
            data+=b'data: '+json.dumps({"choices":[{"delta":{"content":"world"}}],"usage":stat}).encode()+b'\n\n'
            if body.get("stream_options",{}).get("include_usage"):
                data+=b'data: '+json.dumps({"choices":[],"usage":stat}).encode()+b'\n\n'
            data+=b'data: [DONE]\n\n'
            self.reply(data,"text/event-stream")
        else:
            self.reply(json.dumps({"choices":[{"message":{"content":"hello"}}],"usage":stat}).encode(),"application/json")


def request(port,method,path,key=None,body=None):
    conn=http.client.HTTPConnection("127.0.0.1",port,timeout=5)
    headers={}
    if key:
        headers["Authorization"]="Bearer "+key
    if body is not None:
        headers["Content-Type"]="application/json"
        body=json.dumps(body).encode()
    try:
        conn.request(method,path,body,headers)
        r=conn.getresponse()
        return r.status,r.read()
    finally:
        conn.close()


class Directory(unittest.TestCase):
    def test_paginate_and_preserve_controls(self):
        client=ding.DingTalk(CFG)
        def org(path,body):
            dept=body["dept_id"]
            if "listsub" in path:
                return [{"dept_id":10,"name":"研发"},{"dept_id":20,"name":"运营"}] if dept==1 else (
                    [{"dept_id":11,"name":"小组"}] if dept==10 else [])
            cursor=body["cursor"]
            rows={
                (1,0):([],False,0),
                (10,0):([dict(ALICE,active=True)],True,100),
                (10,100):([dict(BOB,active=True)],False,0),
                (20,0):([dict(ALICE,active=True)],False,0),
                (11,0):([{"userid":"carol","unionid":"u-carol","name":"新员工","active":False}],False,0),
            }
            data,more,nxt=rows[dept,cursor]
            return {"list":data,"has_more":more,"next_cursor":nxt}
        client.org=org
        depts,people=client.directory()
        self.assertEqual({p["userid"]:set(p["dept_ids"]) for p in people},{"alice":{10,20},"bob":{10},"carol":{11}})
        self.assertEqual({d["id"]:d["parent"] for d in depts},{1:None,10:1,20:1,11:10})
        with tempfile.TemporaryDirectory() as t:
            db=Path(t)/"keys.db"; store=keys.Store(db,CFG["corp_id"])
            store.verify_member(ALICE,enroll=True); token=store.issue("alice"); store.revoke("alice",block=True)
            store.sync_directory(depts,people)
            self.assertEqual(len(store.list()),3)
            self.assertTrue(store.get("alice")["blocked"])
            self.assertFalse(keys.accepts(token,db))
            self.assertIsNone(store.get("bob")["key_suffix"])
            self.assertEqual(store.get("bob")["membership_until"],0)
            self.assertEqual(store.members(),[])  # pre-enrolled staff are not individually polled
            before=store.directory()
            with self.assertRaises(ValueError):
                store.sync_directory(depts,[dict(people[0],unionid="other")])
            self.assertEqual(store.directory(),before)
            store.sync_error(); self.assertEqual(store.directory()["departments"],before["departments"])
            sync=control.Sync(store,client)
            self.assertTrue(control.dispatch(store,sync,{"action":"sync"})["queued"])
            self.assertTrue(sync.status())
            self.assertTrue(control.dispatch(store,sync,{"action":"disable","userid":"bob"})["ok"])
            self.assertTrue(control.dispatch(store,sync,{"action":"enable","userid":"bob"})["ok"])
            self.assertIsNone(store.get("bob")["key_suffix"])
            with self.assertRaises(ValueError):
                control.dispatch(store,sync,{"action":"delete","userid":"bob"})
            with self.assertRaises(ValueError):
                control.dispatch(store,sync,{"action":"disable","userid":"bob","command":"id"})

    def test_stuck_cursor_is_not_snapshot(self):
        client=ding.DingTalk(CFG)
        client.org=lambda path,body: [] if "listsub" in path else {"list":[],"has_more":True,"next_cursor":0}
        with self.assertRaises(ding.DirectoryUnavailable):
            client.directory()


class Accounting(unittest.TestCase):
    def test_split_sse_meter_and_no_estimates(self):
        meter=usage.Meter(sse=True,chunked=True)
        raw=b'data: {"choices":[{}],"usage":{"prompt_tokens":2,"completion_tokens":3}}\n\ndata: {"choices":[],"usage":{"prompt_tokens":12,"completion_tokens":5}}\n\ndata: [DONE]\n\n'
        for offset in range(0,len(raw),17):
            part=raw[offset:offset+17]
            meter.feed(("%x\r\n"%len(part)).encode()+part+b"\r\n")
        meter.feed(b"0\r\n\r\n")
        self.assertEqual(meter.finish(),(True,(12,5,0)))
        m=usage.Meter(sse=True)
        m.feed(b'data: {"choices":[{}],"usage":{"prompt_tokens":2,"completion_tokens":3}}\n\ndata: [DONE]\n\n')
        self.assertEqual(m.finish(),(True,None))
        self.assertIsNone(usage.exact_usage({"prompt_tokens":True,"completion_tokens":1}))
        self.assertEqual(usage.exact_usage({"prompt_tokens":1,"completion_tokens":2,
                          "prompt_tokens_details":{"cached_tokens":None}}),(1,2,0))
        incomplete=usage.Meter(expected=200)
        incomplete.feed(b'{"choices":[],"usage":{"prompt_tokens":1,"completion_tokens":2}}')
        self.assertEqual(incomplete.finish(),(False,None))

    def test_real_gateway_sse_json_and_panel(self):
        with ExitStack() as stack:
            tmp=Path(stack.enter_context(tempfile.TemporaryDirectory()))
            db,udb=tmp/"keys.db",tmp/"usage.db"
            store=keys.Store(db,CFG["corp_id"])
            for m in (ALICE,BOB):
                store.verify_member(m,enroll=True)
            a,b=store.issue("alice"),store.issue("bob")
            upstream=stack.enter_context(live(ThreadingHTTPServer(("127.0.0.1",0),Backend)))
            upstream.model,upstream.events=runtime.MODEL,[]
            api=stack.enter_context(live(gateway.server([upstream.server_port],KEY,0,employee_db=db,usage_db=udb))).server_port
            body={"model":runtime.MODEL,"messages":[{"role":"user","content":"test"}],"stream":True}
            result=request(api,"POST","/v1/chat/completions",a,body)
            self.assertEqual(result[0],200)
            self.assertIn(b"[DONE]",result[1])
            self.assertTrue(upstream.events[-1]["stream_options"]["include_usage"])
            self.assertEqual(upstream.events[-1]["messages"],body["messages"])
            self.assertEqual(request(api,"POST","/v1/chat/completions",b,dict(body,stream=False))[0],200)
            self.assertEqual(request(api,"POST","/v1/chat/completions",KEY,body)[0],200)
            self.assertNotIn("stream_options",upstream.events[-1])
            self.assertEqual(request(api,"GET","/v1/models",a)[0],200)
            t=usage.totals(udb)
            self.assertEqual(t["alice"]["today"]["input"],123)
            self.assertEqual(t["alice"]["today"]["cached"],32)
            self.assertEqual(t["alice"]["total"]["output"],45)
            self.assertEqual(t["alice"]["today"]["requests"],1)
            self.assertEqual(t["bob"]["total"]["input"],123)
            self.assertNotIn(a.encode(),udb.read_bytes())
            # The panel only sees masked keys and cannot execute arbitrary actions.
            admin="e"*64
            sync=control.Sync(store,None)
            console=stack.enter_context(live(panel.server(panel.Collector(tmp/"panel.db"),admin,0,
                employee_call=lambda req:control.dispatch(store,sync,req),usage_path=udb))).server_port
            self.assertEqual(request(console,"GET","/api/employees",a)[0],401)
            status,raw=request(console,"GET","/api/employees",admin)
            self.assertEqual(status,200); result=json.loads(raw)
            self.assertEqual(result["employees"][0]["usage"]["total"]["input"],123)
            self.assertNotIn(a.encode(),raw)
            self.assertEqual(request(console,"POST","/api/employees",a,{"action":"disable","userid":"alice"})[0],401)
            self.assertEqual(request(console,"POST","/api/employees",admin,{"action":"disable","userid":"alice"})[0],200)
            self.assertEqual(request(api,"GET","/v1/models",a)[0],401)
            self.assertEqual(request(api,"GET","/v1/models",b)[0],200)
            self.assertEqual(request(console,"POST","/api/employees",admin,{"action":"enable","userid":"alice"})[0],200)
            self.assertEqual(request(api,"GET","/v1/models",a)[0],401)
            self.assertEqual(request(console,"POST","/api/employees",admin,{"action":"sync"})[0],202)
            self.assertEqual(request(console,"POST","/api/employees",admin,{"action":"disable","userid":"bob","cmd":"id"})[0],400)

    def test_queued_key_rechecked_and_ledger_failure_isolated(self):
        with ExitStack() as stack:
            tmp=Path(stack.enter_context(tempfile.TemporaryDirectory()))
            db=tmp/"keys.db"; store=keys.Store(db,CFG["corp_id"])
            store.verify_member(ALICE,enroll=True); store.verify_member(BOB,enroll=True)
            a,b=store.issue("alice"),store.issue("bob")
            started,release=threading.Event(),threading.Event()
            class Slow(Backend):
                def do_POST(self):
                    if not started.is_set():
                        started.set(); release.wait(5)
                    super().do_POST()
            node=stack.enter_context(live(ThreadingHTTPServer(("127.0.0.1",0),Slow)))
            node.model,node.events=runtime.MODEL,[]
            server=gateway.server([node.server_port],KEY,0,limit=1,employee_db=db,usage_db=tmp/"usage.db")
            api=stack.enter_context(live(server)).server_port
            body={"model":runtime.MODEL,"messages":[{"role":"user","content":"queue"}],"stream":False}
            response={}
            first=threading.Thread(target=lambda:response.update(first=request(api,"POST","/v1/chat/completions",a,body)))
            second=threading.Thread(target=lambda:response.update(second=request(api,"POST","/v1/chat/completions",b,body)))
            first.start()
            try:
                self.assertTrue(started.wait(3))
                second.start()
                deadline=time.monotonic()+3
                while not server.traffic.gate.snapshot()["waiting"] and time.monotonic()<deadline:
                    time.sleep(.01)
                self.assertEqual(server.traffic.gate.snapshot()["waiting"],1)
                store.revoke("bob",block=True)
            finally:
                release.set();first.join(6)
                if second.ident: second.join(6)
            self.assertEqual(response["first"][0],200)
            self.assertEqual(response["second"][0],401)
            self.assertEqual(len(node.events),1)
            self.assertEqual(server.traffic.gate.snapshot()["running"],0)
            broken=stack.enter_context(live(gateway.server([node.server_port],KEY,0,employee_db=db,
                    usage_db=tmp/"missing"/"usage.db"))).server_port
            self.assertEqual(request(broken,"GET","/v1/models",KEY)[0],200)
            self.assertEqual(request(broken,"POST","/v1/chat/completions",a,body)[0],503)

    def test_local_socket_peer_auth(self):
        with tempfile.TemporaryDirectory() as t:
            root=Path(t); store=keys.Store(root/"keys.db","ding-test")
            store.verify_member(ALICE,enroll=True)
            sync=control.Sync(store,None)
            path=root/"control.sock"
            try:
                srv=control.server(store,sync,path,os.getuid())
            except PermissionError:
                self.skipTest("Local sandbox disallows Unix sockets")
            with live(srv):
                self.assertEqual(control.call({"action":"list"},path)["employees"][0]["userid"],"alice")
            path.unlink()
            with live(control.server(store,sync,path,os.getuid()+1)):
                with self.assertRaises(OSError):
                    control.call({"action":"list"},path)

if __name__=="__main__":
    unittest.main()
