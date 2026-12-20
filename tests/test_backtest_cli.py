"""Exercise the backtest command in isolated directories, with no exchange access."""
from contextlib import redirect_stdout
import csv
from datetime import date, datetime, timedelta, timezone
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import friestrader
from scripts import backtest


ROOT = Path(__file__).resolve().parents[1]


def read_csv(folder, name):
    with (folder / name).open(encoding="utf-8-sig", newline="") as stream:
        return list(csv.DictReader(stream))


def summary(folder):
    return json.loads((folder / "summary.json").read_text(encoding="utf-8"))


class BacktestCliTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.state = Path(temp.name)
        self.rules = friestrader.load_rules(friestrader.TEMPLATES / "risk_rules.json")
        self.parser = friestrader.command_parser()
        guard = patch("scripts.market_data.urlopen", side_effect=AssertionError("Network access"))
        guard.start()
        self.addCleanup(guard.stop)

    def run_command(self, *args):
        parsed = self.parser.parse_args(["backtest", *args])
        with redirect_stdout(io.StringIO()):
            return backtest.run(parsed, self.rules, self.state)

    def test_launcher_demo_exports_complete_report_without_initialization(self):
        proc = subprocess.run([
            sys.executable, "-B", "-c",
            "import sys, pathlib, friestrader as f; from unittest.mock import patch; "
            "root = pathlib.Path(sys.argv.pop(1)); "
            "f.STATE = root / '.friestrader'; f.TEST_OUTPUT = root / '.test'; "
            "patch('scripts.market_data.urlopen', side_effect=AssertionError('Network access')).start(); "
            "sys.exit(f.main())",
            str(self.state), "backtest", "--demo",
        ], cwd=ROOT, capture_output=True, timeout=30, check=True)
        self.assertIn("虚构行情演示", proc.stdout.decode("utf-8"))
        self.assertEqual(list(self.state.iterdir()), [self.state / ".test"])
        folder, = (self.state / ".test" / "backtests" / "spot").iterdir()
        self.assertEqual({p.name for p in folder.iterdir()},
                         {"report.html", "summary.json", "trades.csv", "equity.csv", "candles.csv"})
        report = (folder / "report.html").read_text(encoding="utf-8")
        for text in ("虚构行情演示", "模拟成交", "策略回撤", "等权买入持有", "<svg", "日线策略"):
            self.assertIn(text, report)
        self.assertNotIn("https://", report)
        stats = summary(folder)
        self.assertEqual(stats["parameters"]["source"], "demo")
        self.assertEqual(stats["parameters"]["rules"], self.rules)
        self.assertEqual(stats["initial_cash"], 10_000)
        self.assertEqual((stats["start"], stats["end"]), ("2025-01-01", "2025-12-31"))
        trades = read_csv(folder, "trades.csv")
        self.assertEqual({row["side"] for row in trades}, {"buy", "sell"})
        self.assertEqual(len(trades), stats["trade_count"])
        self.assertEqual(len(read_csv(folder, "equity.csv")), 365)
        self.assertEqual(len(read_csv(folder, "candles.csv")),
                         (365 + stats["parameters"]["warmup_days"]) * len(self.rules["universe"]["symbols"]))

    def test_exact_csv_replay_with_custom_costs_dates_and_symbol(self):
        args = ["--start", "2024-03-01", "--end", "2024-10-01", "--cash", "2100", "--symbols",
                "SOLUSDT", "--fee-bps", "3.25", "--slippage-bps", "8"]
        first = self.run_command("--demo", *args)
        replay = self.run_command("--csv", str(first / "candles.csv"), *args)
        self.assertNotEqual(first, replay)
        for name in ("trades.csv", "equity.csv", "candles.csv"):
            self.assertEqual((first / name).read_bytes(), (replay / name).read_bytes())
        stats = summary(replay)
        self.assertEqual(stats["parameters"]["source"], "csv")
        self.assertEqual(stats["parameters"]["symbols"], ["SOLUSDT"])
        self.assertEqual(stats["parameters"]["fee_bps"], 3.25)
        self.assertEqual(stats["parameters"]["slippage_bps"], 8)
        self.assertEqual(stats["initial_cash"], 2100)
        self.assertEqual(stats["final_equity"], summary(first)["final_equity"])
        self.assertEqual(self.rules, friestrader.load_rules(friestrader.TEMPLATES / "risk_rules.json"))

    def test_online_source_requests_full_history_and_handles_single_day_without_trades(self):
        self.rules["position_sizing"]["max_position_pct_of_account"] = 0
        day = "2024-09-03"
        warmup = backtest.warmup_days(self.rules)
        last = date.fromisoformat(day)
        first = last - timedelta(days=warmup)
        with patch.object(backtest, "load_bars", return_value=backtest._synthetic(["ETHUSDT"], first, last)) as load:
            folder = self.run_command("--start", day, "--end", day, "--symbols", "ETHUSDT")
        load.assert_called_once_with(["ETHUSDT"], first.isoformat(), day, csv_path=None)
        stats = summary(folder)
        self.assertEqual(stats["parameters"]["source"], "bybit")
        self.assertEqual(stats["total_return"], 0)
        self.assertIsNone(stats["win_rate"])
        self.assertEqual(read_csv(folder, "trades.csv"), [])
        self.assertIn("本期未触发交易", (folder / "report.html").read_text(encoding="utf-8"))

    def test_invalid_arguments_fail_before_loading_or_saving(self):
        today = datetime.now(timezone.utc).date().isoformat()
        with patch.object(backtest, "load_bars", side_effect=AssertionError("Unexpected request")):
            with self.assertRaisesRegex(ValueError, "有效的 --start 和 --end 日期"):
                self.run_command("--start", "2025-02-29", "--end", "2025-03-01")
            for args in ([], ["--start", "2024-01-01"], ["--start", today, "--end", today],
                         ["--start", "2024-02-01", "--end", "2024-01-01"], ["--demo", "--cash", "0"],
                         ["--demo", "--cash", "nan"], ["--demo", "--slippage-bps", "-2"],
                         ["--demo", "--fee-bps", "inf"], ["--demo", "--slippage-bps", "10000"],
                         ["--demo", "--symbols", "BTCUSDT", "BTCUSDT"], ["--demo", "--symbols", "eth"]):
                with self.subTest(args=args), self.assertRaises(ValueError):
                    self.run_command(*args)
        self.assertEqual(list(self.state.iterdir()), [])

    def test_write_failure_does_not_publish_partial_run(self):
        with patch.object(backtest, "_csv", side_effect=OSError("disk full")), self.assertRaises(OSError):
            self.run_command("--demo", "--start", "2025-02-01", "--end", "2025-02-01")
        self.assertEqual(list((self.state / "backtests" / "spot").iterdir()), [])


if __name__ == "__main__":
    unittest.main()
