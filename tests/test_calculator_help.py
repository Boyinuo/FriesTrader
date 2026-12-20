"""Standalone calculator help and validation are usable outside the project directory."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
HELP = {
    "conviction_trim": "拟减仓金额",
    "entry_gate": "最新卖一价",
    "pnl_pct": "当日已实现损益",
    "position_sizing": "最低加仓金额",
    "stop_loss": "止损参考价",
    "take_profit": "止盈档位",
    "spot_preview": "卖一价",
}


class CalculatorHelp(unittest.TestCase):
    def run_script(self, name, *args):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "terminal.py").write_text('raise AssertionError("Wrong terminal module")', encoding="utf-8")
            return subprocess.run(
                [sys.executable, "-I", "-B", str(SCRIPTS / (name + ".py")), *args],
                capture_output=True, cwd=tmp, encoding="utf-8", timeout=15,
                env=dict(os.environ, NO_COLOR="1", FORCE_COLOR="0"),
            )

    def test_isolated_chinese_help(self):
        for name, label in HELP.items():
            with self.subTest(script=name):
                result = self.run_script(name, "--help")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("用法", result.stdout)
                self.assertIn("显示帮助并退出", result.stdout)
                self.assertIn(label, result.stdout)
                self.assertNotRegex(result.stdout, "usage:|options:|show this help")

    def test_argument_errors_use_chinese_except_json_only_preview(self):
        for name in HELP:
            with self.subTest(script=name):
                result = self.run_script(name)
                if name == "spot_preview":
                    self.assertEqual(result.returncode, 0)
                    self.assertEqual(result.stderr, "")
                    data = json.loads(result.stdout)
                    self.assertFalse(data["passed"])
                    self.assertIn("--side", data["reason"])
                else:
                    self.assertEqual(result.returncode, 2)
                    self.assertIn("参数错误", result.stderr)
                    self.assertIn("缺少必填参数", result.stderr)

    def test_validation_json_is_unchanged(self):
        result = self.run_script("pnl_pct", "--net-deposits-usd", "0", "--daily-realized-usd", "1",
                                 "--weekly-realized-usd", "2", "--daily-limit-pct", ".05",
                                 "--weekly-limit-pct", ".1")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, "")
        self.assertEqual(json.loads(result.stderr), {"error": "net_deposits_usd must be positive"})
