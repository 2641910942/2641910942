"""Optional loopback employee portal; use an HTTPS reverse proxy, never expose directly."""
import argparse
from datetime import datetime, timezone
import hmac
from html import escape
from http.cookies import SimpleCookie, CookieError
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import pwd
import secrets
import re
import threading
import time
from urllib.parse import parse_qs, urlsplit

import dingtalk_sso as ding
import employee_keys as keys
import employee_control as control

SESSION = "__Secure-hf_employee"
STATE = "__Secure-hf_oauth"
SESSION_TTL = 8 * 3600
STATE_TTL = 600
PORT = 8788
MODEL = "DeepSeek-V4.1-Flash-1214"
TOKEN = re.compile(r"[A-Za-z0-9_-]{43}\Z", re.ASCII)
ROOT = "/employee/"
SDK = "https://g.alicdn.com/dingding/dingtalk-jsapi/3.0.25/dingtalk.open.js"


class Sessions:
    def __init__(self, clock=time.time):
        self.clock = clock
        self.lock = threading.Lock()
        self.states, self.sessions = {}, {}

    def _clean(self, values):
        now = self.clock()
        for k in list(values):
            if values[k][0] <= now:
                del values[k]
        if len(values) >= 4096:
            del values[next(iter(values))]

    def state(self):
        token = secrets.token_urlsafe(32)
        with self.lock:
            self._clean(self.states)
            self.states[keys.digest(token)] = (self.clock()+STATE_TTL,)
        return token

    def consume(self, token, cookie):
        if not TOKEN.fullmatch(token or "") or not TOKEN.fullmatch(cookie or "") or not hmac.compare_digest(token,cookie):
            return False
        with self.lock:
            row = self.states.pop(keys.digest(token), None)
        return row is not None and row[0] > self.clock()

    def login(self, userid, epoch):
        token, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        with self.lock:
            self._clean(self.sessions)
            self.sessions[keys.digest(token)] = (self.clock()+SESSION_TTL, userid, csrf, epoch)
        return token

    def get(self, token):
        if not TOKEN.fullmatch(token or ""):
            return None
        with self.lock:
            row = self.sessions.get(keys.digest(token))
            return row[1:] if row and row[0] > self.clock() else None

    def logout(self, token):
        if TOKEN.fullmatch(token or ""):
            with self.lock:
                self.sessions.pop(keys.digest(token), None)


def cookie(name, value="", max_age=0):
    return f"{name}={value}; Path={ROOT}; Secure; HttpOnly; SameSite=Lax; Max-Age={max_age}"


def page(title, body):
    return f"""<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>{escape(title)} · DeepSeek</title>
<style>
*{{box-sizing:border-box}}body{{margin:0;background:#f2f5fb;font:16px/1.65 system-ui,sans-serif;color:#16243f}}main{{max-width:700px;margin:8vh auto;padding:20px}}section{{background:white;padding:clamp(24px,5vw,48px);border:1px solid #dbe3f0;border-radius:24px;box-shadow:0 16px 64px #203e7211}}h1{{font-size:clamp(24px,5vw,37px);margin:0 0 12px}}h2{{font-size:18px}}small,.muted{{color:#52617a}}.tag{{color:#2b64da;font-size:13px;letter-spacing:.1em;font-weight:700}}input[readonly]{{width:100%;font:14px monospace;padding:12px;border:1px solid #c6d2e5;border-radius:10px;overflow:auto}}button,a.btn{{display:inline-block;background:#1759db;color:white;text-decoration:none;border:0;border-radius:10px;padding:12px 18px;font:600 15px system-ui;cursor:pointer}}button.secondary{{background:#e7eefb;color:#244b9b}}button.danger{{background:#fff0f0;color:#9b2033}}form{{display:inline-block;margin:8px 8px 0 0}}.note{{border-left:4px solid #f5a623;padding:8px 12px;background:#fff8ee}}label{{font-weight:600;display:block;margin-top:16px}}footer{{margin-top:24px;color:#52617a;font-size:13px}}@media(max-width:500px){{main{{margin:3vh auto;padding:12px}}}}
</style><main><section><div class="tag">DEEPSEEK · 员工服务</div><h1>{escape(title)}</h1>{body}<footer>仅限授权企业员工使用 · 请勿分享 API Key</footer></section></main></html>"""


def format_time(value):
    return datetime.fromtimestamp(value, timezone.utc).strftime("%Y-%m-%d %H:%M UTC") if value else "—"


def dashboard(cfg, member, csrf, issued=None):
    url, name = escape(cfg["api_base_url"], quote=True), escape(member["name"])
    csrf = escape(csrf, quote=True)
    def form(action, label, style=""):
        return f'<form method="post" action="{ROOT}{action}"><input type="hidden" name="csrf" value="{csrf}"><button class="{style}">{label}</button></form>'
    suffix, expires = member["key_suffix"], member["key_expires"]
    active = bool(suffix and expires and expires > time.time())
    detail = f'<p>当前 Key：<b>••••{escape(suffix)}</b> · 到期 {format_time(expires)}</p>' if active else "<p>尚无有效 API Key。</p>"
    if issued:
        detail = '<div class="note"><b>新 Key 仅在此显示一次。</b> 请立即复制到你的客户端或密码管理器。</div>' +             f'<label>API Key</label><input readonly value="{escape(issued,quote=True)}" aria-label="API Key">'
    return page(f"{name}，欢迎", f'<p class="muted">个人 OpenAI 兼容接入凭证</p><label>Base URL</label><input readonly value="{url}" aria-label="Base URL">'
        f'<label>Model</label><input readonly value="{MODEL}">{detail}'
        f'{form("key","重新签发（旧 Key 立即失效）" if active else "生成个人 API Key")}'
        f'{form("revoke","撤销 Key","danger") if active else ""}{form("logout","退出登录","secondary")}'
        '<p class="muted">每位员工只有一个有效 Key；遗忘时重新签发。离职或退出授权部门后停止接受新请求。API Key 不等于钉钉账号访问凭证。</p>')


def server(cfg, store, client, port=PORT, sessions=None):
    auth = sessions or Sessions()

    class Handler(BaseHTTPRequestHandler):
        def setup(self):
            super().setup()
            self.connection.settimeout(15)

        def log_message(self, *args):
            # No URLs, authorization codes, request bodies, cookies, or API keys in logs.
            pass

        def send(self, status, body="", *, cookies=(), location=None, script_nonce=None):
            data = body.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Pragma", "no-cache")
            csp = "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'"
            if script_nonce:
                csp += f"; script-src {SDK} 'nonce-{script_nonce}'"
            self.send_header("Content-Security-Policy", csp)
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            for c in cookies:
                self.send_header("Set-Cookie", c)
            if location is not None:
                self.send_header("Location", location)
            self.end_headers()
            self.wfile.write(data)

        def cookies(self):
            try:
                c = SimpleCookie(self.headers.get("Cookie",""))
                return {k:v.value for k,v in c.items()}
            except CookieError:
                return {}

        def identity(self):
            session = auth.get(self.cookies().get(SESSION))
            if not session:
                return None
            member = store.get(session[0])
            return (member, session[1]) if (member and not member["blocked"] and
                member["membership_until"]>time.time() and member["session_epoch"]==session[2]) else None

        def error(self, status, title, msg):
            self.send(status,page(title,f"<p>{escape(msg)}</p><a class='btn' href='{ROOT}'>返回登录</a>"))

        def complete_login(self, member):
            epoch=store.verify_member(member,enroll=True,session=True)
            if epoch is None:
                raise ding.LoginDenied()
            auth.logout(self.cookies().get(SESSION))
            token = auth.login(member["userid"],epoch)
            return self.send(303,cookies=[cookie(STATE),cookie(SESSION,token,SESSION_TTL)],location=ROOT)

        def do_GET(self):
            u = urlsplit(self.path)
            if u.path == ROOT:
                identity = self.identity()
                if identity:
                    return self.send(200, dashboard(cfg,*identity))
                return self.send(200,page("员工登录",
                    f'<p>使用企业钉钉账号登录，获取个人 API Key、统一推理地址和模型名。</p><a class="btn" href="{ROOT}login">使用钉钉登录</a>'))
            if u.path == ROOT+"workbench":
                if self.identity():
                    return self.send(303,location=ROOT)
                state, nonce = auth.state(), secrets.token_urlsafe(24)
                corp = escape(cfg["corp_id"],quote=True)
                appid = escape(cfg["client_id"],quote=True)
                body = f"""<p id="status">正在从钉钉读取企业身份…</p>
<form hidden id="auth" method="post" action="{ROOT}workbench"><input name="state" value="{state}">
<input name="code" id="code"><input id="corp" value="{corp}"><input id="appid" value="{appid}"></form>
<a class="btn" href="{ROOT}login">浏览器扫码登录</a>
<script src="{SDK}"></script><script nonce="{nonce}">
function fail(){{document.getElementById('status').textContent='免登未完成，请使用扫码登录。'}}
try {{
 dd.ready(function() {{
  const corpId=document.getElementById('corp').value,clientId=document.getElementById('appid').value;
  const success=function(r){{if(!r.code){{fail();return;}}document.getElementById('code').value=r.code;
    document.getElementById('auth').submit();}};
  if(typeof dd.requestAuthCode==='function')dd.requestAuthCode({{corpId,clientId,success,fail}});
  else dd.runtime.permission.requestAuthCode({{corpId,onSuccess:success,onFail:fail}});
 }});
 dd.error(fail);
}} catch(e){{fail();}}
</script>"""
                return self.send(200,page("钉钉工作台免登",body),cookies=[cookie(STATE,state,STATE_TTL)],script_nonce=nonce)
            if u.path == ROOT+"login":
                state = auth.state()
                return self.send(303, cookies=[cookie(STATE,state,STATE_TTL)], location=client.login_url(state))
            if u.path == ROOT+"callback":
                if len(u.query)>4096:
                    return self.error(400,"登录失败","无效的登录回调。")
                query = parse_qs(u.query)
                state = query.get("state",[])
                codes = query.get("authCode",[]) + query.get("code",[])
                if len(state)!=1 or len(codes)!=1 or not auth.consume(state[0],self.cookies().get(STATE)):
                    return self.error(403,"登录失败","登录请求已失效，请重新开始。")
                try:
                    return self.complete_login(client.oauth(codes[0]))
                except ding.LoginDenied:
                    return self.error(403,"没有访问权限","当前账号不是获准的企业员工。")
                except (ding.DirectoryUnavailable, ValueError):
                    return self.error(503,"暂时无法登录","钉钉或授权服务暂不可用，请稍后重试。")
            return self.error(404,"页面不存在","请从员工入口登录。")

        def do_POST(self):
            if self.path not in (ROOT+"key", ROOT+"revoke", ROOT+"logout", ROOT+"workbench"):
                return self.error(404,"页面不存在","无效操作。")
            length = self.headers.get_all("Content-Length",[])
            if (len(length)!=1 or "Transfer-Encoding" in self.headers or
                    not re.fullmatch(r"[0-9]{1,4}",length[0]) or not 0<int(length[0])<=2048 or
                    self.headers.get("Content-Type","").split(";")[0]!="application/x-www-form-urlencoded"):
                return self.error(400,"无效请求","请求格式错误。")
            try:
                form = parse_qs(self.rfile.read(int(length[0])).decode("ascii"),max_num_fields=2)
            except (UnicodeError, ValueError):
                return self.error(400,"无效请求","请求格式错误。")
            if self.path == ROOT+"workbench":
                state, codes = form.get("state",[]), form.get("code",[])
                if len(state)!=1 or len(codes)!=1 or not auth.consume(state[0],self.cookies().get(STATE)):
                    return self.error(403,"登录失败","免登请求已失效。")
                try:
                    return self.complete_login(client.workbench(codes[0]))
                except ding.LoginDenied:
                    return self.error(403,"没有访问权限","当前账号不是获准的企业员工。")
                except (ding.DirectoryUnavailable,ValueError):
                    return self.error(503,"暂时无法登录","钉钉或授权服务暂不可用。")
            identity = self.identity()
            if not identity:
                return self.error(403,"登录过期","请重新登录。")
            member, csrf = identity
            submitted = form.get("csrf",[])
            if (len(submitted)!=1 or not TOKEN.fullmatch(submitted[0])
                    or not hmac.compare_digest(csrf,submitted[0])):
                return self.error(403,"请求被拒绝","请从员工页面执行操作。")
            user = member["userid"]
            if self.path.endswith("logout"):
                auth.logout(self.cookies().get(SESSION))
                return self.send(303,cookies=[cookie(SESSION)],location=ROOT)
            if self.path.endswith("revoke"):
                if not store.revoke(user,expected_epoch=member["session_epoch"]):
                    return self.error(403,"登录过期","请重新登录。")
                return self.send(303,location=ROOT)
            # Recheck membership when signing/rotating, not just at original login.
            try:
                verified=client.member(user)
                if not store.verify_member(verified,expected_epoch=member["session_epoch"]):
                    raise PermissionError()
                token=store.issue(user,expected_epoch=member["session_epoch"])
            except ding.LoginDenied:
                store.invalidate_membership(user,expected_epoch=member["session_epoch"])
                return self.error(403,"没有访问权限","员工权限已失效。")
            except PermissionError:
                return self.error(403,"登录过期","请重新登录。")
            except ding.DirectoryUnavailable:
                return self.error(503,"暂时无法签发","钉钉通讯录暂不可用。")
            return self.send(200,dashboard(cfg,store.get(user),csrf,token))

    return ThreadingHTTPServer(("127.0.0.1",port),Handler)


def refresh(store, client):
    for row in store.members():
        try:
            member=client.member(row["userid"],row["unionid"])
            store.verify_member(member)
        except ding.LoginDenied:
            store.invalidate_membership(row["userid"])
        except ding.DirectoryUnavailable:
            # Temporary failure never extends authorization; gateway rejects after TTL.
            continue


def refresh_loop(store, client, stop):
    while not stop.is_set():
        try:
            refresh(store,client)
        except Exception:
            # Do not log any personal data/secrets. Existing freshness expires automatically.
            print("Employee directory refresh failed",flush=True)
        stop.wait(300)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action",choices=["serve","list","revoke","disable","enable"])
    parser.add_argument("userid",nargs="?")
    args=parser.parse_args()
    cfg=ding.load_config()
    store=keys.Store(keys.DB,cfg["corp_id"])
    if args.action=="list":
        print(json.dumps(store.list(),ensure_ascii=False,indent=2))
    elif args.action in ("revoke","disable","enable"):
        if not args.userid:
            parser.error("userid is required")
        found = store.enable(args.userid,source="cli") if args.action=="enable" else store.revoke(args.userid,block=args.action=="disable",source="cli")
        if not found:
            parser.error("employee not found")
        print("Updated")
    else:
        client=ding.DingTalk(cfg)
        stop=threading.Event()
        sync=control.Sync(store,client)
        with control.server(store,sync,control.SOCKET,pwd.getpwnam("hf-panel").pw_uid) as admin, server(cfg,store,client) as app:
            threading.Thread(target=refresh_loop,args=(store,client,stop),daemon=True).start()
            threading.Thread(target=sync.loop,args=(stop,),daemon=True).start()
            threading.Thread(target=admin.serve_forever,daemon=True).start()
            try:
                app.serve_forever()
            finally:
                stop.set()
                sync.trigger()
                admin.shutdown()
                control.SOCKET.unlink(missing_ok=True)


if __name__=="__main__":
    main()
