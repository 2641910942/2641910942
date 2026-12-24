"""DingTalk authorization + tenant membership verification (server-side only)."""
import json
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, build_opener, HTTPRedirectHandler
from pathlib import Path
import re

CONFIG = Path("/srv/hf/employee-sso/config.json")
API = "https://api.dingtalk.com"
OAPI = "https://oapi.dingtalk.com"
LOGIN = "https://login.dingtalk.com/oauth2/auth"


class LoginDenied(Exception):
    pass


class DirectoryUnavailable(Exception):
    pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def https_url(value, path):
    if not isinstance(value, str) or any(ord(c)<33 or ord(c)>126 for c in value):
        raise ValueError("HTTPS URL required")
    u = urlsplit(value)
    if (u.scheme != "https" or not u.hostname or u.username or u.password or u.query
            or u.fragment or u.path != path or not re.fullmatch(r"[A-Za-z0-9.-]+", u.hostname)
            or (u.port is not None and not 1 <= u.port <= 65535)):
        raise ValueError(f"Expected HTTPS URL ending in {path}")
    return value


def load_config(path=CONFIG):
    path = Path(path)
    if path.stat().st_mode & 0o007:
        raise ValueError("SSO config must not be world-readable")
    cfg = json.loads(path.read_text())
    fields = {"corp_id", "client_id", "client_secret", "portal_url", "api_base_url", "allowed_department_ids"}
    if not isinstance(cfg, dict) or set(cfg) != fields:
        raise ValueError("Incomplete employee SSO configuration")
    for k in ("corp_id", "client_id", "client_secret"):
        if (not isinstance(cfg[k], str) or not cfg[k].strip() or len(cfg[k]) > 512
                or cfg[k].startswith("REPLACE_") or not cfg[k].isascii()):
            raise ValueError(f"Missing or invalid {k}")
    if not cfg["corp_id"].startswith("ding"):
        raise ValueError("Use the company DingTalk CorpId")
    https_url(cfg["portal_url"], "/employee/")
    https_url(cfg["api_base_url"], "/v1")
    ids = cfg["allowed_department_ids"]
    if not isinstance(ids, list) or any(type(x) is not int or x <= 0 for x in ids):
        raise ValueError("allowed_department_ids must contain positive IDs")
    return cfg


def http_json(url, body=None, headers=None):
    # Fixed provider URLs only. No redirects that could forward credentials elsewhere.
    try:
        req = Request(url, data=None if body is None else json.dumps(body).encode(),
                      headers={"Accept": "application/json", "Content-Type": "application/json", **(headers or {})})
        with build_opener(NoRedirect()).open(req, timeout=8) as resp:
            data = resp.read(512*1024+1)
        if len(data) > 512*1024:
            raise DirectoryUnavailable("Oversized DingTalk response")
        value = json.loads(data)
        if not isinstance(value, dict):
            raise DirectoryUnavailable("Unexpected DingTalk response")
        return value
    except (HTTPError, URLError, TimeoutError, ValueError, OSError):
        # Never expose URL, credentials, response body or personal profile fields in error logs.
        raise DirectoryUnavailable("DingTalk request failed") from None


class DingTalk:
    def __init__(self, cfg, request=http_json):
        self.cfg, self.request = cfg, request
        self._token, self._until = "", 0
        self._lock = threading.Lock()
        self._rate_lock=threading.Lock()
        self._next_call=0.0

    def login_url(self, state):
        return LOGIN + "?" + urlencode({"redirect_uri": self.cfg["portal_url"] + "callback",
            "response_type": "code", "client_id": self.cfg["client_id"], "scope": "openid",
            "state": state, "prompt": "consent", "corpId": self.cfg["corp_id"]})

    def app_token(self):
        with self._lock:
            if self._until > time.monotonic():
                return self._token
            # These directory endpoints use the legacy OAPI scheme; obtain its token
            # from the matching official endpoint, not a user OAuth credential.
            result = self.request(OAPI + "/gettoken?" + urlencode(
                {"appkey": self.cfg["client_id"], "appsecret": self.cfg["client_secret"]}))
            token = result.get("access_token")
            if result.get("errcode") != 0 or not isinstance(token, str) or not token:
                raise DirectoryUnavailable("DingTalk application unavailable")
            try:
                lifetime = min(int(result.get("expires_in", 7200)), 7200)
            except (TypeError, ValueError):
                lifetime = 300
            self._token, self._until = token, time.monotonic() + max(0, lifetime - 120)
            return token

    def org(self, path, body):
        for attempt in range(2):
            token=self.app_token()
            # Directory pagination and periodic checks share a conservative pacing limit.
            with self._rate_lock:
                wait=self._next_call-time.monotonic()
                if wait>0:
                    time.sleep(wait)
                self._next_call=time.monotonic()+0.05
            result=self.request(OAPI+path+"?"+urlencode({"access_token":token}),body)
            if result.get("errcode") in (40014,42001) and attempt==0:
                with self._lock:
                    if self._token==token:
                        self._until=0
                continue
            break
        if result.get("errcode") != 0:
            # Missing or disabled member: deny; permission/rate/outage: fail closed by TTL.
            if result.get("errcode") in (60121, 60111):
                raise LoginDenied("Not in the authorized organization")
            raise DirectoryUnavailable("DingTalk directory verification failed")
        if not isinstance(result.get("result"), (dict,list)):
            raise DirectoryUnavailable("Directory response missing result")
        return result["result"]

    def member(self, userid, unionid=None):
        if not isinstance(userid, str) or not userid or len(userid) > 256:
            raise LoginDenied("Missing employee identity")
        result = self.org("/topapi/v2/user/get", {"userid": userid})
        if not isinstance(result,dict):
            raise DirectoryUnavailable("Unexpected employee response")
        depts = result.get("dept_id_list")
        allowed = set(self.cfg["allowed_department_ids"])
        if (result.get("userid") != userid or result.get("active") is not True
                or not isinstance(depts, list) or not depts
                or not all(type(x) is int for x in depts)
                or (allowed and not allowed.intersection(depts))):
            raise LoginDenied("Not an active authorized employee")
        found = result.get("unionid")
        if not isinstance(found, str) or not found or (unionid is not None and found != unionid):
            raise LoginDenied("Employee identity mismatch")
        name = result.get("name")
        return {"userid": userid, "unionid": found, "name": str(name or userid)[:120],"dept_ids":depts}

    def oauth(self, code):
        result = self.request(API + "/v1.0/oauth2/userAccessToken",
            {"clientId": self.cfg["client_id"], "clientSecret": self.cfg["client_secret"],
             "code": code, "grantType": "authorization_code"})
        token = result.get("accessToken")
        corp = result.get("corpId")
        if corp and corp != self.cfg["corp_id"]:
            raise LoginDenied("Wrong DingTalk organization")
        if not isinstance(token, str) or not token:
            raise LoginDenied("Invalid DingTalk authorization")
        profile = self.request(API + "/v1.0/contact/users/me", headers={"x-acs-dingtalk-access-token": token})
        unionid = profile.get("unionId")
        if not isinstance(unionid, str) or not unionid or len(unionid)>256:
            raise LoginDenied("Missing employee identity")
        user = self.org("/topapi/user/getbyunionid", {"unionid": unionid})
        if not isinstance(user,dict):
            raise DirectoryUnavailable("Unexpected union mapping")
        return self.member(user.get("userid"), unionid)

    def workbench(self, code):
        # Internal micro-app auth code is bound to this enterprise application.
        result = self.org("/topapi/v2/user/getuserinfo", {"code": code})
        if not isinstance(result,dict):
            raise DirectoryUnavailable("Unexpected workbench identity")
        return self.member(result.get("userid"), result.get("unionid") or None)

    def directory(self):
        # Enumerate the app-visible organization recursively, with complete pagination.
        departments={1:{"id":1,"parent":None,"name":"全公司"}}
        members={}
        pending=[1]
        while pending:
            dept=pending.pop(0)
            children=self.org("/topapi/v2/department/listsub",{"dept_id":dept})
            if not isinstance(children,list):
                raise DirectoryUnavailable("Unexpected department list")
            for row in children:
                if not isinstance(row,dict):
                    raise DirectoryUnavailable("Invalid department")
                did=row.get("dept_id")
                if type(did) is not int or did<=0 or did in departments or len(departments)>=10000:
                    raise DirectoryUnavailable("Invalid or excessive department tree")
                departments[did]={"id":did,"parent":dept,"name":str(row.get("name") or did)[:120]}
                pending.append(did)
            cursor=0
            seen=set()
            while True:
                if cursor in seen or len(seen)>=2000:
                    raise DirectoryUnavailable("Invalid directory pagination")
                seen.add(cursor)
                resp=self.org("/topapi/v2/user/list",{"dept_id":dept,"cursor":cursor,"size":100})
                if not isinstance(resp,dict) or not isinstance(resp.get("list"),list) or type(resp.get("has_more")) is not bool:
                    raise DirectoryUnavailable("Invalid employee page")
                for row in resp["list"]:
                    if not isinstance(row,dict):
                        raise DirectoryUnavailable("Invalid employee row")
                    uid,union=row.get("userid"),row.get("unionid")
                    if not isinstance(uid,str) or not uid or len(uid)>256 or not isinstance(union,str) or not union or len(union)>256:
                        raise DirectoryUnavailable("Missing employee identifiers")
                    if uid not in members and len(members)>=100000:
                        raise DirectoryUnavailable("Excessive organization size")
                    m=members.setdefault(uid,{"userid":uid,"unionid":union,
                        "name":str(row.get("name") or uid)[:120],"active":row.get("active") if type(row.get("active")) is bool else None,
                        "dept_ids":[]})
                    if m["unionid"]!=union:
                        raise DirectoryUnavailable("Inconsistent employee identity")
                    if dept not in m["dept_ids"]:
                        m["dept_ids"].append(dept)
                if not resp["has_more"]:
                    break
                cursor=resp.get("next_cursor")
                if type(cursor) is not int or cursor<0:
                    raise DirectoryUnavailable("Invalid directory cursor")
        return list(departments.values()),list(members.values())
