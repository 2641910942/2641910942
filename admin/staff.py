"""Private employee portal. No admin credential or control API is available to this process."""
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import http.client
import json
import os
from pathlib import Path
import secrets
import sqlite3
import threading
import time
from urllib.parse import parse_qs, urlsplit

from admin import access
from admin import client_keys
from admin import company
from admin import dingtalk
from llm.deepseek1214 import MODEL
from admin import settings

LOGIN, SESSION = "__Host-hf-login", "__Host-hf-session"
HTML = Path(__file__).with_name("dashboard") / "staff.html"
FAILURES = (ValueError, TypeError, OSError, http.client.HTTPException, KeyError, sqlite3.Error, RecursionError)


class Store:
    """Opaque browser handles. Expiry and consumption use one lock, including on concurrent callbacks."""

    def __init__(self, ttl):
        self.ttl = ttl
        self.lock = threading.Lock()
        self.items = {}

    def create(self, value):
        now = time.monotonic()
        with self.lock:
            while self.items:
                first = next(iter(self.items))
                if len(self.items) < 10000 and self.items[first][0] > now:
                    break
                self.items.pop(first)
            token = secrets.token_urlsafe(32)
            self.items[token] = now + self.ttl, value
            return token

    def get(self, token, *, consume=False):
        with self.lock:
            entry = (self.items.pop if consume else self.items.get)(token, None)
            if entry and entry[0] > time.monotonic():
                return entry[1]
            return None


def refresh(office, provider):
    for row in office.due():
        try:
            union, name = provider.member(row["userid"])
            if office.identity(provider.corp, union) != row["account"]:
                raise dingtalk.Denied
        except dingtalk.Denied:
            office.recheck(row, None)
        except FAILURES:
            # Transient errors never renew the 24h membership deadline.
            print("Directory lookup unavailable", flush=True)
        else:
            office.recheck(row, name)
        time.sleep(0.1)


def monitor(office, provider):
    while True:
        try:
            refresh(office, provider)
        except FAILURES:
            print("Membership check unavailable", flush=True)
        time.sleep(300)


def cookie(key, value, ttl):
    return f"{key}={value}; Path=/; Secure; HttpOnly; SameSite=Lax; Max-Age={ttl}"


def server(office, provider, port=8788):
    office.init_staff()
    pending, sessions = Store(300), Store(8 * 3600)

    class Handler(BaseHTTPRequestHandler):
        timeout = 20

        def log_message(self, *args):
            pass  # never log callback query strings

        def reply(self, status, data=None, *, location=None, cookies=()):
            html = isinstance(data, bytes)
            nonce = secrets.token_urlsafe(24)
            body = data.replace(b"__NONCE__", nonce.encode()) if html else json.dumps(data).encode()
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8" if html else "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", "default-src 'none'; frame-ancestors 'none'; base-uri 'none'; "
                             f"script-src 'nonce-{nonce}'; style-src 'unsafe-inline'; connect-src 'self'; form-action 'none'")
            if location:
                self.send_header("Location", location)
            for item in cookies:
                self.send_header("Set-Cookie", item)
            self.end_headers()
            self.wfile.write(body)

        def dispatch(self):
            try:
                url = urlsplit(self.path)
                query = parse_qs(url.query, keep_blank_values=True, max_num_fields=12)
                jar = SimpleCookie(self.headers.get("Cookie", ""))
                sid = jar[SESSION].value if SESSION in jar else ""
                if self.command == "GET":
                    if url.path == "/staff/":
                        return self.reply(200, HTML.read_bytes())
                    if url.path == "/staff/login":
                        state = secrets.token_urlsafe(32)
                        return self.reply(303, location=provider.authorize(state),
                                          cookies=[cookie(LOGIN, pending.create(state), pending.ttl)])
                    if url.path == dingtalk.CALLBACK:
                        expected = pending.get(jar[LOGIN].value, consume=True) if LOGIN in jar else None
                        codes = query.get("authCode", []) + query.get("code", [])
                        if not expected or query.get("state") != [expected] or len(codes) != 1 or not codes[0]:
                            return self.reply(303, location="/staff/?error=state")
                        started = time.time_ns()
                        try:
                            who, generation = office.login(provider.corp, *provider.exchange(codes[0]), session=True)
                        except dingtalk.Denied as exc:
                            if exc.verified:
                                office.deactivate(provider.corp, *exc.verified, started)
                            return self.reply(303, location="/staff/?error=member")
                        except FAILURES:
                            return self.reply(303, location="/staff/?error=login")
                        sessions.get(sid, consume=True)
                        token = sessions.create((who, generation, secrets.token_urlsafe(32)))
                        return self.reply(303, location="/staff/", cookies=[
                            cookie(LOGIN, "", 0), cookie(SESSION, token, sessions.ttl)])
                session = sessions.get(sid)
                if not session:
                    return self.reply(401)
                who, generation, csrf = session
                if self.command == "POST":
                    if (self.headers.get("Origin") != provider.origin or self.headers.get("X-CSRF") != csrf
                            or self.headers.get("Content-Type") != "application/json"):
                        return self.reply(403)
                    if url.path == "/staff/logout":
                        sessions.get(sid, consume=True)
                        return self.reply(200, cookies=[cookie(SESSION, "", 0)])
                    if url.path == "/staff/claim":
                        size = int(self.headers.get("Content-Length", 0))
                        if not 0 < size <= 256 or "Transfer-Encoding" in self.headers:
                            return self.reply(400)
                        doc = json.loads(self.rfile.read(size))
                        if not isinstance(doc, dict) or doc.keys() != {"previous"}:
                            return self.reply(400)
                        try:
                            key = office.claim(who, doc["previous"], generation)
                        except ValueError:
                            return self.reply(409)
                        return self.reply(200, {"key": key, "id": client_keys.digest(key)[:12]})
                if self.command == "GET" and url.path == "/staff/me":
                    period = query.get("period", ["day"])
                    if query.keys() - {"period"} or len(period) != 1 or period[0] not in ("day", "week", "month"):
                        return self.reply(400)
                    member = office.directory({}, who).get(who, {})
                    if not member.get("active") or member["generation"] != generation:
                        sessions.get(sid, consume=True)
                        return self.reply(401)
                    report = office.report(settings.live_gateway(), period[0], only=who)
                    row, = report.pop("rows")
                    return self.reply(200, dict(report, me=row, csrf=csrf, model=MODEL,
                                                 api=access.load()["client"] or provider.origin + "/v1"))
                return self.reply(404)
            except (CookieError, *FAILURES):
                return self.reply(503)

        do_GET = do_POST = dispatch

    return ThreadingHTTPServer(("127.0.0.1", port), Handler)


if __name__ == "__main__":
    cfg = Path(os.environ["CREDENTIALS_DIRECTORY"]) / "dingtalk.json"
    app = dingtalk.DingTalk(json.loads(cfg.read_text()))
    db = company.installed()
    with server(db, app) as httpd:
        threading.Thread(target=monitor, args=(db, app), daemon=True).start()
        httpd.serve_forever()
