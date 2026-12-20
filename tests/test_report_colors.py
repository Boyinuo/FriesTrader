"""Terminal styling must not reach exported reports or machine-readable examples."""
from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import friestrader
from scripts import backtest


ROOT = Path(__file__).resolve().parents[1]
ANSI = re.compile(r"\x1b\[[0-9;]*m")


class ReportColors(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.state = Path(folder.name)

    def replay(self, market, force, *options):
        rules = (friestrader.load_rules(friestrader.TEMPLATES / "risk_rules.json") if market == "spot"
                 else friestrader.perp_defaults(market)[0])
        args = friestrader.command_parser().parse_args(
            ["backtest", "--market", market, "--demo", "--start", "2025-01-01", "--end", "2025-02-01",
             *options])
        stream = io.StringIO()
        with patch.dict(os.environ, FORCE_COLOR=force, NO_COLOR=""), redirect_stdout(stream), \
                patch("scripts.market_data.urlopen", side_effect=AssertionError("Unexpected network")):
            target = backtest.run(args, rules, self.state)
        output = stream.getvalue().replace(str(target), "<run>")
        return output, {path.name: path.read_bytes() for path in target.iterdir()}

    def test_backtest_labels_values_and_identical_exports(self):
        for market, label in (("spot", "94m现货"), ("linear", "95mUSDT 永续")):
            with self.subTest(market=market):
                plain, baseline = self.replay(market, "0")
                colored, exports = self.replay(market, "1")
                self.assertNotIn("\x1b", plain)
                self.assertEqual(ANSI.sub("", colored), plain)
                self.assertIn(f"\x1b[{label}\x1b[0m | 2025-01-01", colored)
                stats = json.loads(exports["summary.json"])
                equity = f"{stats['final_equity']:,.2f} USDT"
                self.assertIn(f"\x1b[96m期末权益\x1b[0m \x1b[1;93m{equity}\x1b[0m", colored)
                for field in ("total_return", "max_drawdown", "benchmark_return"):
                    value = stats[field]
                    code = "1;92" if value > 0 else "1;91" if value < 0 else "90"
                    self.assertIn(f"\x1b[{code}m{value:.2%}\x1b[0m", colored)
                self.assertIn("\x1b[92m回测报告\x1b[0m <run>", colored)
                if market != "spot":
                    self.assertIn("\x1b[92m开多\x1b[0m ", colored)
                    self.assertIn("\x1b[91m开空\x1b[0m ", colored)
                    self.assertIn("\x1b[1;94m1 倍\x1b[0m", colored)
                    self.assertIn("\x1b[90m+0.0000 USDT\x1b[0m", colored)
                self.assertEqual(exports, baseline)
                self.assertFalse(any(b"\x1b" in data for data in exports.values()))
                self.assertEqual(stats["parameters"]["market"], market)

    def test_enhanced_replay_status_and_counts_keep_exports_plain(self):
        options = ("--strategy", "enhanced", "--intraday-stops")
        plain, baseline = self.replay("linear", "0", *options)
        output, exports = self.replay("linear", "1", *options)
        self.assertEqual(ANSI.sub("", output), plain)
        self.assertIn("\x1b[95m增强策略\x1b[0m | \x1b[94m整点复核止损\x1b[0m", output)
        self.assertIn("\x1b[93m未使用 AI 日报\x1b[0m", output)
        stats = json.loads(exports["summary.json"])
        for key, label, code in (("blocked_exits", "限额阻止退出", "1;91"),
                                 ("partial_exits", "部分减仓", "1;93")):
            count = stats[key]
            expected = code if count else "90"
            self.assertIn(f"\x1b[93m{label}\x1b[0m \x1b[{expected}m{count} 次\x1b[0m", output)
        self.assertEqual(exports, baseline)
        self.assertFalse(any(b"\x1b" in data for data in exports.values()))

    def demo(self, *options, no_color=""):
        return subprocess.check_output(
            [sys.executable, "-I", "-B", "-X", "utf8", str(ROOT / "examples" / "offline.py"), *options],
            cwd=self.state, env=dict(os.environ, FORCE_COLOR="1", NO_COLOR=no_color),
            encoding="utf-8", timeout=60)

    def test_standalone_offline_labels_and_plain_text(self):
        colored, plain = self.demo(), self.demo(no_color="1")
        self.assertNotIn("\x1b", plain)
        self.assertEqual(ANSI.sub("", colored), plain)
        self.assertIn("\x1b[95mFriesTrader 离线演示\x1b[0m", colored)
        self.assertIn("提案价 \x1b[1;96m40 USDT\x1b[0m", colored)
        self.assertIn("\x1b[96m卖一价\x1b[0m \x1b[1;91m40.60 USDT\x1b[0m", colored)
        self.assertIn("\x1b[92m拟新建仓\x1b[0m \x1b[1;93m100.00 USDT\x1b[0m", colored)
        self.assertIn("\x1b[1;95m18.75 DEMO\x1b[0m", colored)
        self.assertIn("\x1b[1;91m8.57%\x1b[0m", colored)
        self.assertIn("\x1b[1;91m-5.0%\x1b[0m", colored)
        self.assertIn("\x1b[93m跳过买入\x1b[0m，入场价差超限", colored)
        self.assertIn("动作 拟全部卖出", plain)
        self.assertIn("模拟模式", plain)
        self.assertNotRegex(plain, "dry_run|entry_price_gap|sell_full_position")
        help_text = self.demo("--help")
        self.assertIn("\x1b[95m用法\x1b[0m", help_text)
        self.assertIn("以 JSON 格式输出全部计算结果", help_text)

    def test_standalone_offline_json_stays_plain_when_forced(self):
        raw = self.demo("--json")
        self.assertNotIn("\x1b", raw)
        self.assertNotIn(r"\u001b", raw)
        self.assertEqual(json.loads(raw)["mode"], "dry_run")
