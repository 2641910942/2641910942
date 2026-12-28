"""Optional browser smoke test. Uses a local fixture with no systemd access."""
from contextlib import contextmanager
from functools import partial
import http.server
import os
from pathlib import Path
import secrets
import shutil
import sys
import tempfile
import threading
import time
from unittest.mock import patch

from playwright.sync_api import expect, sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from admin import panel
from admin import settings as s
from admin import staff
from test_access import AccessFlow, control, free_base, probe, access
from test_company import office_at
from test_staff import Provider


@contextmanager
def live(server):
    with server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()


def navigate(page, tab):
    # The responsive navigation only becomes visible after the first state response.
    expect(page.locator("#app")).to_be_visible()
    compact = page.locator("#openNav").is_visible()
    if compact:
        page.click("#openNav")
        expect(page.locator("#drawer")).to_be_visible()
    button = page.locator(f'nav [data-nav="{tab}"]')
    button.click()
    expect(button).to_have_attribute("aria-current", "page")
    if compact:
        expect(page.locator("#drawer")).to_be_hidden()
        expect(page.locator("#openNav")).to_have_attribute("aria-expanded", "false")


def preview(page, name):
    # Only screenshots of local fixtures, never a sign-in, secret or key dialog.
    directory = os.getenv("DASHBOARD_PREVIEWS")
    if directory:
        assert not page.locator("dialog[open], #issued:visible, #login:visible").count()
        assert not page.locator("input[type=password]").evaluate_all("nodes => nodes.some(n => n.value)")
        page.screenshot(path=Path(directory) / (name + ".png"), full_page=True, animations="disabled")


def check_layout(page):
    expect(page.locator('#nav [aria-current="page"]')).to_have_text("推理总览")
    preview(page, "overview")
    for width in (1024, 768, 360, 390):
        page.set_viewport_size({"width": width, "height": 900})
        if width <= 760:
            expect(page.locator("#openNav")).to_be_visible()
        else:
            expect(page.locator(".side")).to_be_visible()
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), width
        assert page.locator("#meta span:last-child").evaluate(
            "el => el.offsetHeight <= Math.ceil(parseFloat(getComputedStyle(el).lineHeight))")
        if width == 1024:
            preview(page, "rail")
        if width == 390:
            preview(page, "mobile")
            page.click("#openNav")
            expect(page.locator("#drawer")).to_be_visible()
            page.keyboard.press("Escape")
            expect(page.locator("#openNav")).to_be_focused()
            assert page.locator("#openNav").bounding_box()["height"] >= 48
    page.set_viewport_size({"width": 1512, "height": 1080})
    expect(page.locator("#nav")).to_be_visible()
    page.click("#pause")
    expect(page.locator("#pause")).to_have_attribute("aria-pressed", "true")
    page.click("#pause")
    expect(page.locator("#pause")).to_have_attribute("aria-pressed", "false")


def demo(page):
    handler = partial(http.server.SimpleHTTPRequestHandler, directory=str(panel.HTML.parent))
    with live(http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)) as url:
        page.goto(url)
        assert "模拟数据" in page.inner_text("#status")
        expect(page.locator(".brand b")).to_have_text("推理控制台")
        check_layout(page)
        assert page.evaluate("getComputedStyle(document.documentElement).colorScheme") == "light"
        page.click("#action")
        preview(page, "settings")
        assert "243.2" in page.inner_text("#budget")
        assert page.input_value("#capacity") == page.input_value("#limit") == "64"
        page.select_option("#capacity", "48")
        assert "48 路" in page.inner_text("#budget")
        page.click('[data-mode="tp4"]')
        assert "32 路" in page.inner_text("#budget")
        assert not page.locator("#capacity").count()
        page.click('[data-mode="tp8"]')
        page.select_option("#capacity", "64")
        page.fill("#ram", "128")
        assert page.is_disabled("#review")
        page.fill("#ram", "32")
        page.fill("#limit", "8")
        page.fill("#queueLimit", "12")
        assert "需要重启 API 网关" in page.inner_text("#budget")
        page.click('[data-mode="tp4"]')
        assert "302.4" in page.inner_text("#budget")
        page.click("#review")
        page.click("#apply")
        assert "双 TP4" in page.inner_text("#meta")
        navigate(page, "trend")
        page.click('[data-span="3600"]')
        expect(page.locator('[data-span="3600"]')).to_have_attribute("aria-pressed", "true")
        with page.expect_download() as download:
            page.click("#csv")
        header, *rows = download.value.path().read_text().splitlines()
        assert header == "unix,prefill_tps,decode_tps,tcp,hit_pct,generated_tokens_total"
        assert rows and all(len(row.split(",")) == 6 for row in rows)
        navigate(page, "users")
        preview(page, "queue")
        expect(page.locator("#admission")).to_contain_text("3 / 12")
        expect(page.locator("#admission")).to_contain_text("30002")
        page.fill("#search", "172.30")
        assert page.locator("#peers tr").count() == 3
        navigate(page, "company")
        expect(page.locator("#companyList table")).to_be_visible()
        preview(page, "company")
        navigate(page, "access")
        preview(page, "access")
        page.click("#addKey")
        page.fill("#keyName", "知识库问答")
        assert page.input_value("#clientSecret").startswith("sk-demo-")
        page.check("#clientSaved")
        assert page.is_disabled("#saveClient")
        page.fill("#keyName", "演示助手")
        page.click("#saveClient")
        row = page.locator(".clientRow").filter(has_text="演示助手")
        expect(row).to_have_count(1)
        for op in ("disable", "enable", "rotate", "revoke"):
            row.locator(f'[data-op="{op}"]').click()
            if op == "rotate":
                assert page.is_disabled("#saveClient")
                page.check("#clientSaved")
            page.click("#saveClient")
        expect(row).to_have_count(0)
        page.fill("#baseUrl", "http://0.0.0.0:8100/v1")
        assert page.is_disabled("#applyAccess")
        page.fill("#baseUrl", "http://10.20.30.40:8100/v1")
        assert page.is_disabled("#applyAccess")
        page.check("#lanOk")
        for invalid in ("https://-invalid.example/v1", "https://llm.example.com:65536/v1"):
            page.fill("#clientUrl", invalid)
            assert page.is_disabled("#applyAccess")
        page.fill("#clientUrl", "https://llm.example.com/v1")
        page.click("#generateKey")
        assert page.input_value("#newKey").startswith("sk-demo-")
        assert page.is_disabled("#applyAccess")
        page.check("#savedKey")
        page.click("#applyAccess")
        page.click("#apply")
        page.wait_for_selector("#alert:not([hidden])")
        assert "10.20.30.40" in page.inner_text("#activeDetails")
        assert not page.input_value("#newKey")
        page.click("#useCurl")
        assert "https://llm.example.com/v1/chat/completions" in page.inner_text("#snippet")
        page.click("#testAccess")
        assert "模拟测试" in page.inner_text("#lastCheck")
        page.set_viewport_size({"width": 390, "height": 844})
        for tab in ("overview", "trend", "users", "gpu", "settings", "company", "access"):
            navigate(page, tab)
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), tab
        page.click("#addKey")
        assert page.evaluate("document.getElementById('keyEditor').scrollWidth <= innerWidth")
        page.click("#cancelClient")
        expect(page.locator("#clientSecret")).to_have_value("")


def admin(page, tmp):
    token = secrets.token_hex(32)
    fake_metrics = dict(generated_tokens_total=10, prefill_tokens_total=299)
    with patch.multiple(s, JOB=tmp/"request.json", ACTIVE=tmp/"settings.json",
                        RESULT=tmp/"result.json", LIVE=tmp/"live.json", DRAIN=tmp/"drain"):
        s.write_json(s.LIVE, dict(mode="tp8", time=time.time(), peers=[], tcp=1, workers=0, active=1))
        collector = panel.Collector(tmp/"db")
        with patch.object(panel, "host", return_value=dict(total=1536, workers=10, free=240)), \
                patch.object(panel, "metrics", return_value=fake_metrics), patch.object(panel, "gpus", return_value=[]):
            collector.sample()
        office = office_at(tmp/"company")
        who = office.login("corp", "member", "staff", "员工 <运营>")
        office.record(who, 200, False, (999, 456, 300))
        with live(panel.server(collector, token, 0, office=office)) as url:
            page.goto(url)
            page.click("#tryDemo")
            assert "模拟数据" in page.inner_text("#status")
            page.click("#openNav")
            page.click("#backLogin")
            page.fill("#password", "bad")
            page.click("#signin button")
            page.wait_for_selector("#authErr:not(:empty)")
            s.DRAIN.touch()
            page.fill("#password", token)
            page.click("#signin button")
            expect(page.locator("#status")).to_contain_text("维护中")
            page.click("#action")
            page.fill("#cache", "960")
            expect(page.locator("#review")).to_be_disabled()
            s.DRAIN.unlink()
            page.click("#refresh")
            expect(page.locator("#status")).to_contain_text("运行中")
            page.click("#review")
            with page.expect_response(url + "/api/apply") as response:
                page.click("#apply")
            assert response.value.status == 202
            assert s.read_json(s.JOB)["config"]["tp8"]["cache"] == 960
            navigate(page, "company")
            expect(page.locator("#companyList")).to_contain_text("员工 <运营>")
            page.select_option("#period", "week")
            expect(page.locator("#usageNote")).to_contain_text("1,455")
            page.click("#editDefault")
            page.fill('[name="base"]', "6")
            with page.expect_response(url+"/api/company") as resp:
                page.click("#quota .primary")
            assert resp.value.status == 200
            expect(page.locator("#quotas")).to_contain_text("6 / 16")
            page.click("[data-person]")
            page.uncheck('[name="borrow"]')
            page.fill('[name="base"]', "3")
            page.click("#quota .primary")
            expect(page.locator("#companyList")).to_contain_text("3 / 3")
            assert office.policy()["people"][who]["rule"]["base"] == 3
            page.click("[data-person]")
            page.click('[data-op="reset"]')
            expect(page.locator("#companyList")).to_contain_text("6 / 16")


def employee(page, tmp):
    db = office_at(tmp/"portal")
    provider = Provider()
    other = db.login("example", "other", "b", "Other Employee")
    db.record(other, 200, False, (20202, 1010, 1))
    with (live(staff.server(db, provider, 0)) as url, patch.object(access, "FILE", tmp/"alias.json"),
          patch.object(s, "LIVE", tmp/"staff-live.json")):
        provider.origin = url  # mock the provider's redirect, including the real state cookie
        page.goto(url+"/staff/")
        page.click("#login a")
        expect(page.locator("#name")).to_contain_text("员工 test")
        page.click("#claim")
        expect(page.locator("#secret")).to_contain_text("sk-dd-")
        key = page.inner_text("#secret")
        who = db.authenticate(key)
        assert who and who != other
        db.record(who, 200, False, (7312, 500, 4200))
        expect(page.locator("#claim")).to_contain_text("更换")
        page.click("#dismiss")
        assert key not in page.content()
        page.click('[data-period="month"]')
        expect(page.locator("#stats")).to_contain_text("7,312")
        assert "Other Employee" not in page.content()
        expect(page.locator("#summary")).to_have_attribute("data-online", "false")
        preview(page, "staff-mobile")
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        page.set_viewport_size({"width": 1512, "height": 1080})
        preview(page, "personal")
        page.once("dialog", lambda dlg: dlg.accept())
        page.click("#claim")
        expect(page.locator("#secret")).to_contain_text("sk-dd-")
        assert db.authenticate(key) is None
        expect(page.locator("#claim")).to_be_enabled()
        page.click("#logout")
        expect(page.locator("#login a")).to_be_visible()


def gateway_ui(page):
    flow = AccessFlow("test_change_then_recover")
    try:
        flow.setUp()
        page.goto(f"http://127.0.0.1:{flow.console}")
        page.fill("#password", flow.admin)
        page.click("#signin button")
        navigate(page, "access")
        original = flow.api
        page.click("#addKey")
        page.fill("#keyName", "QA Agent")
        page.select_option("#keyDays", "7")
        client = page.input_value("#clientSecret")
        assert client.startswith("sk-client-")
        page.check("#clientSaved")
        with page.expect_response("**/api/access") as response:
            page.click("#saveClient")
        assert response.value.status == 202
        assert client not in s.JOB.read_text()
        control.main()
        page.click("#refresh")
        expect(page.locator("#clientKeys")).to_contain_text("QA Agent")
        expect(page.locator("#clientSecret")).to_have_value("")
        assert client not in page.content()
        assert flow.api is original
        assert flow.status(client) == 200
        flow.collector.latest["online"] = False
        page.click("#refresh")
        expect(page.locator("#testAccess")).to_be_disabled()
        expect(page.locator('[data-op="revoke"]')).to_be_enabled()
        page.click('[data-op="revoke"]')
        with page.expect_response("**/api/access") as response:
            page.click("#saveClient")
        assert response.value.status == 202
        control.main()
        page.click("#refresh")
        expect(page.locator("#clientKeys")).to_contain_text("尚未添加")
        expect(page.locator("#addKey")).to_be_enabled()
        assert flow.api is original
        assert flow.status(client) == 401
        flow.collector.latest["online"] = True
        page.click("#refresh")
        expect(page.locator("#testAccess")).to_be_enabled()
        base = free_base()
        page.fill("#baseUrl", base)
        page.click("#generateKey")
        value = page.input_value("#newKey")
        assert value.startswith("sk-hf-")
        page.check("#savedKey")
        page.click("#applyAccess")
        assert value not in page.inner_text("#summary")
        with page.expect_response("**/api/access") as response:
            page.click("#apply")
        assert response.value.status == 202
        assert value not in s.JOB.read_text()
        control.main()
        page.click("#refresh")
        # The URL is already in the form before the refresh response arrives.
        expect(page.locator("#lastCheck")).to_contain_text("主机已生效")
        expect(page.locator("#baseUrl")).to_have_value(base)
        assert not page.input_value("#newKey")
        assert value not in page.content()
        assert flow.api.server_port == access.endpoint(base)[1]
        assert probe.get(flow.api.server_port, "/v1/models", value)[0] == 200
        assert probe.get(flow.api.server_port, "/v1/models", flow.initial)[0] == 401
        page.click("#pause")
        page.click("#action")
        page.fill("#limit", "56")
        page.fill("#queueLimit", "80")
        page.fill("#apiWait", "45")
        page.fill("#workerWait", "360")
        page.click("#review")
        assert "需要重启 API 网关" in page.inner_text("#summary")
        with page.expect_response("**/api/apply") as response:
            page.click("#apply")
        assert response.value.status == 202
        with patch.object(control, "host", return_value=dict(total=1536, workers=8)):
            control.main()
        live_gate = flow.api.traffic.gate.snapshot()
        assert [live_gate[k] for k in ("limit", "queueLimit", "apiWait", "workerWait")] == [56, 80, 45, 360]
        page.click("#refresh")
        expect(page.locator("#alert")).to_contain_text("排队配置")
        page.click("#pause")
        page.click("#action")
        page.select_option("#capacity", "48")
        page.fill("#cache", "960")
        page.fill("#reserve", "4")
        page.select_option("#policy", "throughput")
        page.click("#review")
        with page.expect_response("**/api/apply") as response:
            page.click("#apply")
        assert response.value.status == 202
        expect(page.locator("#alert")).to_contain_text("已提交")
        assert "暂停" in page.inner_text("#pause")
        flow.apply_model_fixture()
        page.click("#refresh")
        expect(page.locator("#alert")).to_contain_text("引擎启动参数")
        assert flow.api.traffic.gate.snapshot()["limit"] == 48
        assert flow.launch[flow.launch.index("--max-concurrency")+1] == "48"
        assert flow.launch[flow.launch.index("--mtp-max-verification-token-budget")+1] == "240"
        assert s.load()["tp8"] == dict(capacity=48, cache=960, reserve=4, policy="throughput")
        assert flow.launch[flow.launch.index("--prefix-cache-memory")+1] == "960G"
        assert flow.launch[flow.launch.index("--memory-limit")+1] == "-4G"
        assert flow.launch[flow.launch.index("--scheduler-policy")+1] == "throughput"
        assert probe.get(flow.api.server_port, "/v1/models", value)[0] == 200
    finally:
        flow.doCleanups()


if __name__ == "__main__":
    with sync_playwright() as pl, tempfile.TemporaryDirectory() as directory:
        browser = pl.chromium.launch(executable_path=shutil.which("chromium"), headless=True)
        page = browser.new_page(viewport={"width": 1512, "height": 1080})
        page.set_default_timeout(5000)
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        demo(page)
        admin(page, Path(directory))
        employee(page, Path(directory))
        gateway_ui(page)
        browser.close()
        assert not errors, errors
        print("Desktop, mobile, demo, login and configuration OK")
