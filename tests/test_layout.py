"""Guard the server layout, installation paths and module entry points."""
import importlib.util
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from admin import access, company, panel, settings, staff
from llm import deepseek1214 as model
from llm.deepseek1214 import runtime, sources

REPO = Path(__file__).resolve().parents[1]
ADMIN = REPO / "admin"
MODEL = REPO / "llm/deepseek1214"


class Layout(unittest.TestCase):
    def test_private_state_is_separate_from_model_artifacts(self):
        admin = Path("/src/admin/data")
        llm = Path("/src/llm/deepseek1214")
        self.assertEqual(model.ROOT, llm)
        db = company.Company(settings.ROOT / "company")
        for path in (access.FILE, access.KEY, db.staff, db.path, db.usage, settings.LIVE,
                     settings.DRAIN, settings.JOB, settings.RESULT):
            self.assertTrue(path.is_relative_to(admin), path)
        self.assertEqual(settings.ACTIVE, llm / "config/settings.json")
        self.assertEqual(runtime.ROOT, llm / "data")
        self.assertEqual(sources.UP, MODEL / "upstream")
        for path in (runtime.core("tp4"), runtime.core("tp8"), runtime.FLARE):
            self.assertTrue(path.is_relative_to(llm / "data"), path)
        for html in (panel.HTML, staff.HTML):
            self.assertTrue(html.is_relative_to(ADMIN / "dashboard"))
            self.assertTrue(html.is_file())

    def test_units_and_python_entry_points(self):
        for unit, module in (("hf-api@", "admin.gateway"), ("hf-panel", "admin.panel"),
                             ("hf-staff", "admin.staff"), ("hf-tune", "admin.apply_settings"),
                             ("hf-engine@", "llm.deepseek1214.runtime")):
            parent = MODEL if unit == "hf-engine@" else ADMIN
            text = (parent / "ops" / f"{unit}.service").read_text()
            self.assertIn("WorkingDirectory=/src\n", text)
            self.assertIn(f"ExecStart=/usr/bin/python3 -Bu -m {module}", text)
            self.assertEqual(Path(importlib.util.find_spec(module).origin).parent, parent)
        tune = (ADMIN / "ops/hf-tune.service").read_text()
        self.assertIn(str(settings.ACTIVE.parent), tune)
        self.assertIn(str(settings.ROOT / "control.lock"), tune)
        self.assertIn(str(settings.JOB), (ADMIN / "ops/hf-tune.path").read_text())

    def test_start_plans_from_outside_checkout(self):
        with tempfile.TemporaryDirectory() as tmp:
            for mode in ("tp4", "tp8"):
                out = subprocess.check_output([MODEL / f"start-{mode}.sh", "--plan"], cwd=tmp, text=True)
                self.assertIn(str(runtime.FLARE), out)
                self.assertIn(str(runtime.core(mode, settings.profile(mode, settings.load()).concurrency)), out)
                self.assertNotIn(str(settings.ROOT / "secrets"), out)

    def test_employee_portal_does_not_load_the_engine(self):
        subprocess.run([sys.executable, "-B", "-c",
                        "import admin.staff, admin.panel, sys; "
                        "assert 'llm.deepseek1214.runtime' not in sys.modules; "
                        "assert 'admin.gateway' not in sys.modules"],
                       cwd=REPO, check=True)

    def test_nginx_separate_limits_and_origin(self):
        template = (ADMIN / "ops/nginx.conf.example").read_text()
        for zone in ("login", "portal", "api"):
            self.assertEqual(template.count(f"limit_req zone=hf_{zone}_rate "), 1)
        self.assertIn("add_header Retry-After 2 always;", template)
        self.assertIn("proxy_set_header X-HF-Client-IP $remote_addr;", template)
        self.assertIn("include /src/admin/data/secrets/proxy.conf;", template)
        self.assertIn("if(current&&!document.hidden&&!busy)", staff.HTML.read_text())

    def test_runtime_data_ignored(self):
        paths = ["admin/data/secrets/api.key", "admin/data/telemetry/live.json",
                 "admin/data/company/control/policy.json", "llm/deepseek1214/data/models/config.json",
                 "llm/deepseek1214/config/settings.json", "llm/another_model/data/build/manifest.json"]
        ignored = subprocess.check_output(
            ["git", "-c", f"safe.directory={REPO}", "check-ignore", "--no-index", *paths], cwd=REPO, text=True)
        self.assertEqual(ignored.splitlines(), paths)
