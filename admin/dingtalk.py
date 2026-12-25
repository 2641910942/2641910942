"""DingTalk web sign-in, restricted to the enterprise of one internal app."""
import http.client
import json
import threading
import time
from urllib.parse import urlencode

from admin import access

CALLBACK = "/staff/callback"


class Denied(Exception):
    """The directory explicitly identified a non-member."""

    def __init__(self, verified=None):
        super().__init__()
        self.verified = verified


def request(path, body=None, *, user_token=None, app_token=None):
    # Fixed hosts. Do not follow redirects, use ambient proxies or log URLs/tokens.
    host = "oapi.dingtalk.com" if app_token else "api.dingtalk.com"
    if app_token:
        path += "?" + urlencode({"access_token": app_token})
    headers = {"Content-Type": "application/json"}
    if user_token:
        headers["x-acs-dingtalk-access-token"] = user_token
    conn = http.client.HTTPSConnection(host, timeout=8)
    try:
        conn.request("POST" if body else "GET", path, json.dumps(body) if body else None, headers)
        res = conn.getresponse()
        if res.status != 200:
            raise ValueError("DingTalk API error")
        result = json.loads(res.read(65536))
        if not isinstance(result, dict):
            raise ValueError("Invalid DingTalk response")
        if app_token:
            if result.get("errcode") in (60111, 60121):  # userid not found
                raise Denied
            if result.get("errcode") != 0 or not isinstance(result.get("result"), dict):
                raise ValueError("DingTalk directory error")
            return result["result"]
        return result
    finally:
        conn.close()


def field(data, key):
    val = data.get(key)
    if not isinstance(val, str) or not val.strip() or len(val) > 4096:
        raise ValueError("Missing DingTalk field")
    return val


class DingTalk:
    def __init__(self, cfg):
        self.origin = field(cfg, "origin")
        access.validate(access.DEFAULT | {"client": self.origin + "/v1"})
        self.client = field(cfg, "clientId")
        self.secret = field(cfg, "clientSecret")
        self.corp = field(cfg, "corpId")
        self.lock = threading.Lock()
        self.expires = 0

    def authorize(self, state):
        return "https://login.dingtalk.com/oauth2/auth?" + urlencode(dict(
            redirect_uri=self.origin + CALLBACK, response_type="code", client_id=self.client,
            scope="openid", prompt="consent", corpId=self.corp, state=state))

    def directory(self, path, **data):
        with self.lock:
            if self.expires <= time.monotonic():
                doc = request("/v1.0/oauth2/accessToken", dict(appKey=self.client, appSecret=self.secret))
                self.token = field(doc, "accessToken")
                self.expires = time.monotonic() + max(0, min(int(doc["expireIn"]), 7200) - 120)
            token = self.token
        return request("/topapi/" + path, data, app_token=token)

    def member(self, userid):
        row = self.directory("v2/user/get", userid=userid)
        if row.get("active") is False or field(row, "userid") != userid:
            raise Denied
        if row.get("active") is not True:
            raise ValueError("Cannot verify membership")
        return field(row, "unionid"), field(row, "name")

    def exchange(self, code):
        doc = request("/v1.0/oauth2/userAccessToken", dict(
            clientId=self.client, clientSecret=self.secret, code=code, grantType="authorization_code"))
        me = request("/v1.0/contact/users/me", user_token=field(doc, "accessToken"))
        union = field(me, "unionId")
        try:
            result = self.directory("user/getbyunionid", unionid=union)
        except Denied as exc:
            raise Denied((union, None)) from exc
        if result.get("contact_type", 0) != 0:
            raise Denied((union, None))
        userid = field(result, "userid")
        try:
            verified, name = self.member(userid)
        except Denied as exc:
            # The corporate directory resolved this user from the OAuth identity.
            raise Denied((union, userid)) from exc
        if union != verified:
            raise Denied((union, userid))
        return union, userid, name
