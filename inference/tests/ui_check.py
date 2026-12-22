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

from playwright.sync_api import sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import panel
import settings as s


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
        assert page.evaluate("getComputedStyle(document.documentElement).colorScheme") == "light"
        page.click("#action")
        assert "243.2" in page.inner_text("#budget")
        page.fill("#ram", "128")
        assert page.is_disabled("#review")
        page.fill("#ram", "32")
        page.click('[data-mode="tp4"]')
        assert "302.4" in page.inner_text("#budget")
        page.click("#review")
        page.click("#apply")
        assert "双 TP4" in page.inner_text("#meta")
        page.click('nav [data-nav="trend"]')
        page.click('[data-span="3600"]')
        with page.expect_download() as download:
            page.click("#csv")
        assert "prefill_tps" in download.value.path().read_text()
        page.click('nav [data-nav="users"]')
        page.fill("#search", "172.30")
        assert page.locator("#peers tr").count() == 3
        page.set_viewport_size({"width": 390, "height": 844})
        for tab in ("overview", "trend", "users", "gpu", "settings"):
            page.click(f'nav [data-nav="{tab}"]')
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), tab


def admin(page, tmp):
    token = secrets.token_hex(32)
    fake_metrics = dict(generated_tokens_total=10, prefill_tokens_total=299)
    with patch.multiple(s, JOB=tmp/"request.json", ACTIVE=tmp/"settings.json",
                        RESULT=tmp/"result.json", LIVE=tmp/"live.json"):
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
            page.fill("#password", token)
            page.click("#signin button")
            page.click("#action")
            page.fill("#cache", "960")
            page.click("#review")
            with page.expect_response(url + "/api/apply") as response:
                page.click("#apply")
            assert response.value.status == 202
            assert panel.read_json(s.JOB)["config"]["tp8"]["cache"] == 960


if __name__ == "__main__":
    with sync_playwright() as pl, tempfile.TemporaryDirectory() as directory:
        browser = pl.chromium.launch(executable_path=shutil.which("chromium"), headless=True)
        page = browser.new_page(viewport={"width": 1512, "height": 1080})
        page.set_default_timeout(5000)
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        demo(page)
        admin(page, Path(directory))
        browser.close()
        assert not errors, errors
        print("Desktop, mobile, demo, login and configuration OK")
