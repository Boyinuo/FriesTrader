"""Regression checks for the stand-alone dry-run examples."""
import json
from pathlib import Path
import runpy
import subprocess
import sys
import unittest
from unittest.mock import patch


DEMO = Path(__file__).resolve().parents[1] / "examples" / "offline.py"


class OfflineExamples(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.report = json.loads(subprocess.check_output(
            [sys.executable, str(DEMO), "--json"], encoding="utf-8", timeout=60
        ))

    def test_usdt_spot_dry_run_only(self):
        self.assertEqual(self.report["mode"], "dry_run")
        self.assertEqual(self.report["category"], "spot")
        self.assertEqual(self.report["quote_coin"], "USDT")
        examples = runpy.run_path(str(DEMO))["examples"]
        for field, value in [("mode", "live"), ("category", "linear"), ("quote_coin", "USDC")]:
            execution = {"mode": "dry_run", "category": "spot", "quote_coin": "USDT"}
            execution[field] = value
            cfg = json.dumps({"execution": execution})
            with self.subTest(field=field), patch.object(Path, "read_text", return_value=cfg), \
                    patch("subprocess.run") as launch:
                with self.assertRaisesRegex(SystemExit, "dry_run"):
                    examples()
                launch.assert_not_called()

    def test_entry_top_up_and_gap(self):
        new, held, gap = self.report["buys"]
        for case, amount in [(new, 100), (held, 30)]:
            self.assertTrue(case["entry_gate"]["passed"])
            self.assertEqual(case["rank_candidates"][0]["symbol"], "DEMOUSDT")
            self.assertEqual(case["held_usdt"] + amount, 100)
            plan = case["position_sizing"]["results"][0]
            self.assertTrue(plan["passed"])
            self.assertEqual(plan["dollar_amount"], amount)
        self.assertEqual(gap["entry_gate"]["blocking_conditions"], ["entry_price_gap"])
        self.assertNotIn("position_sizing", gap)

    def test_cascading_take_profit(self):
        tiers = self.report["take_profit"]["fired_this_cycle"]
        self.assertEqual([tier["quantity_sold"] for tier in tiers], [25, 18.75])

    def test_trailing_stop(self):
        stop = self.report["stop_loss"]
        self.assertEqual(stop["stop_reference_price"], 140)
        self.assertEqual(stop["stop_pct_used"], 0.05)
        self.assertEqual(stop["action"], "sell_full_position")

    def test_conviction_trim(self):
        trim = self.report["conviction_trim"]
        self.assertEqual(trim["consecutive_cycles"], 3)
        self.assertEqual(trim["trim_dollar_amount"], 20)

    def test_daily_loss_limit(self):
        pnl = self.report["pnl_pct"]
        self.assertEqual(pnl["daily_pnl_pct"], -0.05)
        self.assertTrue(pnl["entries_halted"])


if __name__ == "__main__":
    unittest.main()
