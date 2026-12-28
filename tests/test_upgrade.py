"""Deployment profile boundaries shared by the dashboard, export and service."""
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
import json
import unittest
from unittest.mock import patch

from admin import apply_settings, settings
from llm.deepseek1214 import runtime, engine_metrics


class Upgrade(unittest.TestCase):
    def test_existing_settings_select_plain_tp4(self):
        old = deepcopy(settings.DEFAULT)
        old["tp4"].pop("dcp", None)
        with TemporaryDirectory() as tmp, patch.object(settings, "ACTIVE", Path(tmp) / "settings.json"):
            settings.ACTIVE.write_text(json.dumps(old))
            cfg = settings.load()
        self.assertIs(cfg["tp4"]["dcp"], False)
        self.assertNotIn("--dcp", runtime.export_args("tp4", "0,1,2,3", cfg))

    def test_dcp_confined_to_four_rank_export(self):
        cfg = deepcopy(settings.DEFAULT)
        cfg["tp4"]["dcp"] = True
        settings.validate(cfg)
        self.assertIn("--dcp", runtime.export_args("tp4", "0,1,2,3", cfg))
        self.assertNotIn("--dcp", runtime.export_args("tp8", "0,1,2,3,4,5,6,7", cfg))
        for value in (0, 1, "false", None):
            cfg["tp4"]["dcp"] = value
            with self.assertRaises(ValueError):
                settings.validate(cfg)
        with self.assertRaises(ValueError):
            settings.for_capacity("tp8", 64, dcp=True)

    def test_switch_validates_candidate_before_changing_active_settings(self):
        cfg = deepcopy(settings.DEFAULT)
        for enabled, flag in ((True, "--dcp"), (False, "--no-dcp")):
            cfg["tp4"]["dcp"] = enabled
            with patch.object(apply_settings, "run") as run:
                apply_settings.artifact("tp4", cfg)
            self.assertEqual(run.call_args.args[-3:], ("artifact", "tp4", flag))

    def test_both_tp4_instances_use_the_selected_export(self):
        cfg = deepcopy(settings.DEFAULT)
        cfg["tp4"]["dcp"] = True
        plan = runtime.plan("tp4", ["0,1,2,3", "4,5,6,7"], [(768, 768)] * 2, cfg)
        commands = runtime.commands("tp4", plan, cfg)
        self.assertEqual(len(commands), 2)
        for cmd in commands:
            self.assertTrue(cmd[cmd.index("run")+1].endswith("-tp4-dcp4.safetensors"))
            self.assertNotIn("--dcp", cmd)
        self.assertNotEqual(runtime.core("tp4"), runtime.core("tp4", dcp=True))

    def test_integer_metrics_ignore_nonfinite_and_fractional_gauges(self):
        data = ("flare_free_request_slots 1.6e1\nflare_active_requests 4.0\n"
                "flare_free_kv_tokens NaN\nflare_total_kv_tokens 1.9\n"
                'flare_cached_kv_tokens{layer="1"} 123\n')
        self.assertEqual(engine_metrics.parse(data), {"free_request_slots": 16, "active_requests": 4})
