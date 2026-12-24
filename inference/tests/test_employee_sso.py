"""Offline tests for the employee portal and the real streaming gateway."""
from contextlib import ExitStack
import http.client
from http.cookies import SimpleCookie
import json
from pathlib import Path
import re
import tempfile
import time
import unittest
from urllib.parse import parse_qs, urlencode, urlsplit

import dingtalk_sso as ding
import employee_keys as keys
import employee_portal as portal
import gateway
import runtime
from test_stack import live, FakeBackend, ThreadingHTTPServer, KEY

CFG = {"corp_id":"ding-test","client_id":"app-test","client_secret":"fake-not-a-real-secret",
       "portal_url":"https://llm.example.com/employee/","api_base_url":"https://llm.example.com/v1",
       "allowed_department_ids":[10]}
ALICE={"userid":"alice","unionid":"u-alice","name":"员工甲"}
BOB={"userid":"bob","unionid":"u-bob","name":"员工乙"}


class FakeDirectory:
    def __init__(self):
        self.active={"alice":ALICE,"bob":BOB}
        self.down=False

    def login_url(self,state):
        return "https://login.dingtalk.com/oauth2/auth?"+urlencode({"state":state})

    def oauth(self,code):
        return self.member(code)

    def workbench(self,code):
        return self.member(code)

    def member(self,userid,unionid=None):
        if self.down:
            raise ding.DirectoryUnavailable()
        if userid not in self.active:
            raise ding.LoginDenied()
        return self.active[userid]


class ProviderContract(unittest.TestCase):
    def test_oauth_and_directory(self):
        history=[]
        def req(url,body=None,headers=None):
            history.append((url,body,headers))
            if "userAccessToken" in url:
                return {"accessToken":"user-token","corpId":"ding-test"}
            if "contact/users/me" in url:
                return {"unionId":"u-alice"}
            if "/gettoken?" in url:
                return {"errcode":0,"access_token":"app-token","expires_in":7200}
            if "getbyunionid" in url:
                return {"errcode":0,"result":{"userid":"alice"}}
            if "topapi/v2/user/getuserinfo" in url:
                return {"errcode":0,"result":{"userid":"alice","unionid":"u-alice"}}
            if "topapi/v2/user/get" in url:
                return {"errcode":0,"result":{"userid":"alice","unionid":"u-alice","name":"员工甲",
                                               "active":True,"dept_id_list":[10]}}
            self.fail(url)
        client=ding.DingTalk(CFG,req)
        q=parse_qs(urlsplit(client.login_url("state-test")).query)
        self.assertEqual(q["redirect_uri"],[CFG["portal_url"]+"callback"])
        self.assertEqual(q["state"],["state-test"])
        self.assertEqual(client.oauth("code-test"),dict(ALICE,dept_ids=[10]))
        self.assertEqual(history[0][1],{"clientId":"app-test","clientSecret":CFG["client_secret"],
                                       "code":"code-test","grantType":"authorization_code"})
        self.assertEqual(history[1][2],{"x-acs-dingtalk-access-token":"user-token"})
        self.assertEqual(parse_qs(urlsplit(history[2][0]).query),
                         {"appkey":["app-test"],"appsecret":[CFG["client_secret"]]})
        self.assertEqual(history[3][1],{"unionid":"u-alice"})
        self.assertEqual(history[4][1],{"userid":"alice"})
        client.member("alice","u-alice")
        self.assertEqual(client.workbench("micro-app-code"),dict(ALICE,dept_ids=[10]))
        self.assertEqual(sum("/gettoken?" in item[0] for item in history),1)
        for result in ({"active":False,"dept_id_list":[10]},
                       {"active":True,"dept_id_list":[20]},
                       {"active":True,"dept_id_list":[]}):
            client.org=lambda *args: {"userid":"alice","unionid":"u-alice",**result}
            with self.assertRaises(ding.LoginDenied):
                client.member("alice","u-alice")
        client.request=lambda *args,**kwargs: {"accessToken":"user-token","corpId":"ding-other"}
        with self.assertRaises(ding.LoginDenied):
            client.oauth("code-test")

    def test_expired_application_token_refreshed_once(self):
        count={"token":0,"org":0}
        def req(url,body=None,headers=None):
            if "/gettoken?" in url:
                count["token"]+=1
                return {"errcode":0,"access_token":"t"+str(count["token"]),"expires_in":7200}
            count["org"]+=1
            if count["org"]==1:
                return {"errcode":40014}
            return {"errcode":0,"result":{"userid":"alice","unionid":"u-alice","name":"员工甲","active":True,"dept_id_list":[10]}}
        self.assertEqual(ding.DingTalk(CFG,req).member("alice"),dict(ALICE,dept_ids=[10]))
        self.assertEqual(count,{"token":2,"org":2})

    def test_config_validation(self):
        with tempfile.TemporaryDirectory() as t:
            p=Path(t)/"config.json"
            p.chmod(0o640) if p.exists() else None
            p.write_text(json.dumps(CFG)); p.chmod(0o640)
            self.assertEqual(ding.load_config(p),CFG)
            for bad in ("http://llm.example.com/v1","https://evil@llm.example.com/v1","https://llm.example.com/v1?key=1"):
                p.write_text(json.dumps(dict(CFG,api_base_url=bad)))
                with self.assertRaises(ValueError): ding.load_config(p)


class Keys(unittest.TestCase):
    def test_hash_rotation_scope_and_expiry(self):
        with tempfile.TemporaryDirectory() as t:
            db=Path(t)/"keys.db"; s=keys.Store(db,CFG["corp_id"])
            self.assertTrue(s.verify_member(ALICE,now=100,enroll=True))
            key=s.issue("alice",now=101)
            self.assertTrue(keys.accepts(key,db,now=102))
            self.assertFalse(keys.accepts(key,db,now=1001))
            self.assertNotIn(key.encode(),db.read_bytes())
            new=s.issue("alice",now=104)
            self.assertFalse(keys.accepts(key,db,now=104))
            self.assertTrue(keys.accepts(new,db,now=104))
            self.assertFalse(s.verify_member(dict(ALICE,unionid="impostor"),enroll=True))
            s.revoke("alice",block=True)
            self.assertFalse(keys.accepts(new,db,now=105))
            self.assertFalse(s.verify_member(ALICE,now=105,enroll=True))
            with self.assertRaises(PermissionError): s.issue("alice",now=105)
            s.enable("alice")
            self.assertTrue(s.verify_member(ALICE,now=106,enroll=True))
            s.issue("alice",now=106)
            with self.assertRaises(ValueError): keys.Store(db,"different-corp")

    def test_refresh_fail_closed(self):
        with tempfile.TemporaryDirectory() as t:
            db=Path(t)/"keys.db"; s=keys.Store(db,CFG["corp_id"]); d=FakeDirectory()
            s.verify_member(ALICE,enroll=True); token=s.issue("alice")
            d.down=True; before=s.get("alice")["membership_until"]
            portal.refresh(s,d)
            self.assertEqual(s.get("alice")["membership_until"],before)
            self.assertFalse(keys.accepts(token,db,now=before+1))
            d.down=False; del d.active["alice"]
            portal.refresh(s,d)
            self.assertFalse(keys.accepts(token,db))
            self.assertIsNone(s.get("alice")["key_suffix"])


class HTTPFlow(unittest.TestCase):
    def test_login_key_isolation_and_gateway(self):
        with ExitStack() as stack:
            tmp=Path(stack.enter_context(tempfile.TemporaryDirectory()))
            db=tmp/"keys.db"; store=keys.Store(db,CFG["corp_id"]); directory=FakeDirectory()
            app=stack.enter_context(live(portal.server(CFG,store,directory,0))).server_port
            backend=stack.enter_context(live(ThreadingHTTPServer(("127.0.0.1",0),FakeBackend)))
            backend.model,backend.events=runtime.MODEL,[]
            api=stack.enter_context(live(gateway.server([backend.server_port],KEY,0,employee_db=db))).server_port
            def req(port,method,path,body=None,jar=None,auth=None):
                headers={}
                if body is not None:
                    headers["Content-Type"]="application/x-www-form-urlencoded"
                if jar:
                    headers["Cookie"]="; ".join(f"{k}={v}" for k,v in jar.items())
                if auth:
                    headers["Authorization"]="Bearer "+auth
                conn=http.client.HTTPConnection("127.0.0.1",port,timeout=4)
                try:
                    conn.request(method,path,body,headers)
                    response=conn.getresponse(); raw=response.read().decode()
                    if jar is not None:
                        for k,v in response.getheaders():
                            if k.lower()=="set-cookie":
                                cookie=SimpleCookie(); cookie.load(v)
                                for n,m in cookie.items(): jar[n]=m.value
                    return response.status,raw,dict(response.getheaders())
                finally: conn.close()
            def login(user):
                jar={}
                status,_,hdr=req(app,"GET","/employee/login",jar=jar)
                self.assertEqual(status,303)
                state=parse_qs(urlsplit(hdr["Location"]).query)["state"][0]
                cb="/employee/callback?"+urlencode({"state":state,"authCode":user})
                self.assertEqual(req(app,"GET",cb,jar={})[0],403)
                self.assertEqual(req(app,"GET",cb,jar=jar)[0],303)
                self.assertEqual(req(app,"GET",cb,jar=jar)[0],403)
                status,html,hdr=req(app,"GET","/employee/",jar=jar)
                self.assertEqual((status,hdr["Cache-Control"]),(200,"no-store"))
                self.assertIn(CFG["api_base_url"],html)
                csrf=re.search('name="csrf" value="([^"]+)"',html)[1]
                return jar,csrf
            wb={}
            status,html,hdr=req(app,"GET","/employee/workbench",jar=wb)
            self.assertEqual(status,200)
            self.assertIn("requestAuthCode",html)
            self.assertIn("script-src",hdr["Content-Security-Policy"])
            ws=re.search('name="state" value="([^"]+)"',html)[1]
            wbbody=urlencode({"state":ws,"code":"alice"})
            self.assertEqual(req(app,"POST","/employee/workbench",wbbody,jar={})[0],403)
            self.assertEqual(req(app,"POST","/employee/workbench",wbbody,jar=wb)[0],303)
            self.assertEqual(req(app,"POST","/employee/workbench",wbbody,jar=wb)[0],403)
            self.assertNotIn("script-src",req(app,"GET","/employee/",jar=wb)[2]["Content-Security-Policy"])
            alice,ac=login("alice"); bob,bc=login("bob")
            self.assertEqual(req(app,"POST","/employee/key",urlencode({"csrf":bc}),alice)[0],403)
            def issue(jar,csrf):
                status,html,_=req(app,"POST","/employee/key",urlencode({"csrf":csrf}),jar)
                self.assertEqual(status,200)
                return re.search(r"hf_emp_[A-Za-z0-9_-]{43}",html)[0]
            ak,bk=issue(alice,ac),issue(bob,bc)
            self.assertNotEqual(ak,bk)
            self.assertNotIn(ak,req(app,"GET","/employee/",jar=alice)[1])
            self.assertNotIn(bk[-6:],req(app,"GET","/employee/",jar=alice)[1])
            self.assertEqual(req(api,"GET","/v1/models",auth=ak)[0],200)
            self.assertEqual(req(api,"GET","/v1/models",auth=bk)[0],200)
            self.assertEqual(req(api,"GET","/v1/models",auth=KEY)[0],200)
            from probe import chat
            self.assertEqual(chat("hello",ak,port=api)["characters"],5)
            self.assertEqual(backend.events[-1],(runtime.MODEL,None))
            self.assertEqual(req(api,"GET","/health",auth=ak)[0],404)
            new=issue(alice,ac)
            self.assertEqual(req(api,"GET","/v1/models",auth=ak)[0],401)
            self.assertEqual(req(api,"GET","/v1/models",auth=new)[0],200)
            self.assertEqual(req(app,"POST","/employee/revoke",urlencode({"csrf":ac}),alice)[0],303)
            self.assertEqual(req(api,"GET","/v1/models",auth=new)[0],401)
            self.assertEqual(req(api,"GET","/v1/models",auth=bk)[0],200)
            store.revoke("bob",block=True)
            self.assertEqual(req(api,"GET","/v1/models",auth=bk)[0],401)
            self.assertEqual(req(app,"POST","/employee/key",urlencode({"csrf":bc}),bob)[0],403)
            # Re-enabling does NOT revive a previously logged-in browser session.
            store.enable("bob"); store.verify_member(BOB,enroll=True)
            self.assertEqual(req(app,"POST","/employee/key",urlencode({"csrf":bc}),bob)[0],403)
            fresh,fc=login("bob"); self.assertTrue(issue(fresh,fc))
            self.assertNotIn(bk.encode(),db.read_bytes())

if __name__=="__main__":
    unittest.main()
