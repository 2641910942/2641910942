"""Optional browser smoke test. Uses a local fixture with no systemd access."""
from contextlib import contextmanager
from functools import partial
import http.server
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
import panel
import settings as s
from test_access import AccessFlow, control, free_base, probe, access


@contextmanager
def live(server):
    with server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()


def demo(page):
    handler = partial(http.server.SimpleHTTPRequestHandler, directory=str(panel.HTML.parent))
    with live(http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)) as url:
        page.goto(url)
        assert "模拟数据" in page.inner_text("#status")
        assert page.text_content(".side > :first-child") == "运行监控"
        assert page.evaluate("getComputedStyle(document.documentElement).colorScheme") == "light"
        page.click("#action")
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
        page.click('nav [data-nav="trend"]')
        page.click('[data-span="3600"]')
        with page.expect_download() as download:
            page.click("#csv")
        header, *rows = download.value.path().read_text().splitlines()
        assert header == "unix,prefill_tps,decode_tps,tcp,hit_pct,generated_tokens_total"
        assert rows and all(len(row.split(",")) == 6 for row in rows)
        page.click('nav [data-nav="users"]')
        expect(page.locator("#admission")).to_contain_text("3 / 12")
        expect(page.locator("#admission")).to_contain_text("30002")
        page.fill("#search", "172.30")
        assert page.locator("#peers tr").count() == 3
        page.click('nav [data-nav="access"]')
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
        page.click('nav [data-nav="employees"]')
        expect(page.locator("#empRows")).to_contain_text("张示例")
        expect(page.locator("#empRows tbody tr")).to_have_count(4)
        page.select_option("#empDept","11")
        expect(page.locator("#empRows tbody tr")).to_have_count(1)
        expect(page.locator("#empRows")).to_contain_text("张示例")
        page.select_option("#empDept","10")
        expect(page.locator("#empRows tbody tr")).to_have_count(2)
        page.fill("#empSearch","张")
        expect(page.locator("#empRows tbody tr")).to_have_count(1)
        page.click('[data-emp-action="disable"][data-emp-id="demo-001"]')
        expect(page.locator("#summary")).to_contain_text("旧 Key 立即失效")
        page.click("#apply")
        expect(page.locator("#empRows")).to_contain_text("已禁用")
        page.select_option("#empDept","20")
        expect(page.locator("#empRows tbody tr")).to_have_count(1)
        expect(page.locator("#empRows")).to_contain_text("已禁用")
        page.click('[data-emp-action="enable"][data-emp-id="demo-001"]')
        page.click("#apply")
        expect(page.locator("#empRows")).to_contain_text("未签发")
        page.fill("#empSearch","")
        page.select_option("#empDept","")
        page.click("#syncEmployees")
        expect(page.locator("#empNotice")).to_contain_text("模拟同步")
        page.set_viewport_size({"width": 390, "height": 844})
        for tab in ("overview", "trend", "users", "gpu", "settings", "access","employees"):
            page.click(f'nav [data-nav="{tab}"]')
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), tab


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
        with live(panel.server(collector, token, 0)) as url:
            page.goto(url)
            page.click("#tryDemo")
            assert "模拟数据" in page.inner_text("#status")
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


def gateway_ui(page):
    flow = AccessFlow("test_change_then_recover")
    try:
        flow.setUp()
        page.goto(f"http://127.0.0.1:{flow.console}")
        page.fill("#password", flow.admin)
        page.click("#signin button")
        page.click('nav [data-nav="access"]')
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


def employee_ui(page,tmp):
    import employee_keys as keys
    import employee_usage as usage
    import employee_control as control
    from test_employee_sso import ALICE,BOB,CFG
    token=secrets.token_hex(32)
    keydb=tmp/"employee-keys.db"; udb=tmp/"usage.db"
    store=keys.Store(keydb,CFG["corp_id"])
    store.sync_directory([{"id":1,"name":"全公司","parent":None},{"id":10,"name":"研发","parent":1}],
        [dict(ALICE,dept_ids=[10],active=True),dict(BOB,dept_ids=[10],active=True)])
    store.verify_member(ALICE,enroll=True); a=store.issue("alice")
    ledger=usage.Ledger(udb); stamp=ledger.start("alice"); ledger.finish("alice",stamp,True,(123,45,0))
    sync=control.Sync(store,None)
    with patch.multiple(s,JOB=tmp/"emp-request.json",ACTIVE=tmp/"emp-config.json",RESULT=tmp/"emp-result.json",
                        LIVE=tmp/"emp-live.json",DRAIN=tmp/"emp-drain.json"):
        collector=panel.Collector(tmp/"emp-panel.db")
        with patch.object(panel,"host",return_value=dict(total=1536,workers=0,free=240)), patch.object(panel,"gpus",return_value=[]):
            collector.sample()
        with live(panel.server(collector,token,0,employee_call=lambda req:control.dispatch(store,sync,req),usage_path=udb)) as url:
            page.goto(url)
            page.fill("#password",token); page.click("#signin button")
            page.click('nav [data-nav="employees"]')
            expect(page.locator("#empRows")).to_contain_text("员工甲")
            expect(page.locator("#empRows")).to_contain_text("员工乙")
            expect(page.locator("#empRows")).to_contain_text("123")
            assert a not in page.content()
            page.click('[data-emp-action="disable"][data-emp-id="alice"]'); page.click("#apply")
            expect(page.locator("#empRows")).to_contain_text("已禁用")
            assert not keys.accepts(a,keydb)
            page.click('[data-emp-action="enable"][data-emp-id="alice"]'); page.click("#apply")
            expect(page.locator("#empRows tr").filter(has_text="alice")).to_contain_text("未登录")
            assert store.get("alice")["membership_until"] == 0
            assert not store.get("alice")["blocked"]
            assert not keys.accepts(a,keydb)
            page.click("#syncEmployees")
            expect(page.locator("#empStatus")).to_contain_text("同步中")
            page.set_viewport_size({"width":390,"height":844})
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")

if __name__ == "__main__":
    with sync_playwright() as pl, tempfile.TemporaryDirectory() as directory:
        browser = pl.chromium.launch(executable_path=shutil.which("chromium"), headless=True)
        page = browser.new_page(viewport={"width": 1512, "height": 1080})
        page.set_default_timeout(5000)
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        demo(page)
        admin(page, Path(directory))
        gateway_ui(page)
        employee_ui(page,Path(directory))
        browser.close()
        assert not errors, errors
        print("Desktop, mobile, demo, login and configuration OK")
