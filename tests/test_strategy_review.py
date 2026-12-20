"""Compare actual offline exports, including unequal strategy warm-up lengths."""
from contextlib import redirect_stdout
from datetime import date
import io
import json
import os
from pathlib import Path
import re
import tempfile
import unittest
from unittest.mock import patch

import friestrader
from scripts import backtest
from scripts.strategy_review import _metric_value, _quarters, compare


class ReviewTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        guard = patch("scripts.market_data.urlopen", side_effect=AssertionError("Unexpected network call"))
        guard.start()
        self.addCleanup(guard.stop)

    def export(self, mode, end="2025-04-04", symbols=("ETHUSDT",)):
        args = friestrader.command_parser().parse_args([
            "backtest", "--market", "linear", "--strategy", mode, "--demo", "--start", "2025-03-05", "--end", end,
            "--symbols", *symbols,
        ])
        with redirect_stdout(io.StringIO()):
            return backtest.run(args, friestrader.perp_defaults("linear")[0], self.root)

    def test_full_reports_accept_reordered_symbols_and_extra_history(self):
        original = self.export("legacy", symbols=("ETHUSDT", "ANTUSDT"))
        enhanced = self.export("enhanced", symbols=("ANTUSDT", "ETHUSDT"))
        expected = json.loads((enhanced / "summary.json").read_text(encoding="utf-8"))
        report = compare(original, enhanced)
        for token in ("虚构行情", "累计净收益率", "最大回撤", "夏普比率", "平均盈亏比", "交易净成本",
                      "持仓总额", "换手倍数", "多仓平仓", "空仓开仓", "限额阻止退出",
                      "2025-Q1 | 27", "2025-Q2 | 4", f"{expected['total_return']:.2%}"):
            self.assertIn(token, report)
        with patch.dict(os.environ, {}, clear=True), \
                patch("sys.argv", ["friestrader.py", "compare", str(original), str(enhanced)]), \
                redirect_stdout(io.StringIO()) as output:
            friestrader.main()
        self.assertEqual(report, output.getvalue().strip())
        with self.assertRaisesRegex(ValueError, "依次"):
            compare(enhanced, original)

    def test_colors_only_apply_to_terminal_views(self):
        folders = self.export("legacy"), self.export("enhanced")
        with patch.dict(os.environ, {"FORCE_COLOR": "1"}, clear=True):
            plain = compare(*folders)
            colored = compare(*folders, terminal=True)
            self.assertNotIn("\x1b", plain)
            self.assertEqual(re.sub(r"\x1b\[[0-9;]*m", "", colored), plain)
            for token in ("95m# USDT", "96mETHUSDT", "92m多仓", "91m空仓", "95m## 自然季度表现"):
                self.assertIn("\x1b[" + token, colored)
            with patch("sys.argv", ["friestrader.py", "compare", *map(str, folders)]), \
                    redirect_stdout(io.StringIO()) as output:
                self.assertEqual(friestrader.main(), 0)
                self.assertEqual(output.getvalue(), colored + "\n")
            with patch.dict(os.environ, {"NO_COLOR": "1"}):
                self.assertEqual(compare(*folders, terminal=True), plain)
        with patch.dict(os.environ, {}, clear=True), redirect_stdout(io.StringIO()):
            self.assertEqual(compare(*folders, terminal=True), plain)

    def test_metric_colors_distinguish_cost_and_return_changes(self):
        with patch.dict(os.environ, {"FORCE_COLOR": "1"}, clear=True):
            for key in ("fees", "slippage_cost", "cost"):
                self.assertEqual(_metric_value(key, "+2", 2, delta=True), "\x1b[1;91m+2\x1b[0m")
                self.assertEqual(_metric_value(key, "-2", -2, delta=True), "\x1b[1;92m-2\x1b[0m")
            self.assertEqual(_metric_value("total_return", "3%", .03), "\x1b[1;92m3%\x1b[0m")
            self.assertEqual(_metric_value("max_drawdown", "-3%", -.03), "\x1b[1;91m-3%\x1b[0m")
            self.assertEqual(_metric_value("sharpe", "—", None), "\x1b[90m—\x1b[0m")

    def test_quarter_uses_previous_close_and_resets_high_water(self):
        rows = [{"date": day, "equity": value} for day, value in (
            ("2024-12-30", 120), ("2024-12-31", 100), ("2025-01-01", 95), ("2025-01-02", 105))]
        first, second = _quarters(rows, 100)
        self.assertEqual(first[:3], ("2024-Q4", 2, 0))
        self.assertAlmostEqual(first[3], -1/6)
        self.assertEqual(second[:2], ("2025-Q1", 2))
        self.assertAlmostEqual(second[2], .05)
        self.assertAlmostEqual(second[3], -.05)

    def test_one_day_undefined_statistics(self):
        report = compare(*(self.export(mode, "2025-03-05") for mode in ("legacy", "enhanced")))
        self.assertIn("| 年化夏普比率 | — | — | — |", report)
        self.assertIn("| 平仓胜率 | — | — | — |", report)

    def test_same_funding_rate_allows_different_positions_but_detects_rate_revision(self):
        symbol = "ETHUSDT"
        start, end = date(2025, 3, 5), date(2025, 4, 4)
        stamp = (start - date(1970, 1, 1)).days * 86_400_000 + 28_800_000

        def fake_days(symbols, first, last, **kwargs):
            return backtest._synthetic(symbols, date.fromisoformat(first), date.fromisoformat(last))

        def fake_hours(symbol, first, last):
            return backtest._synthetic_hours(fake_days([symbol], first, last), date.fromisoformat(first))[symbol]

        def replay(mode, rate):
            args = friestrader.command_parser().parse_args([
                "backtest", "--market", "linear", "--strategy", mode, "--start", str(start), "--end", str(end),
                "--symbols", symbol])
            funding = {symbol: {str(start): [(stamp, rate)]}}
            with redirect_stdout(io.StringIO()), patch.object(backtest, "load_bars", fake_days), \
                    patch.object(backtest, "load_hourly", fake_hours), \
                    patch("scripts.market_data.load_funding", return_value=funding):
                return backtest.run(args, friestrader.perp_defaults("linear")[0], self.root)

        original = replay("legacy", .001)
        self.assertIn("资金费净收入", compare(original, replay("enhanced", .001)))
        with self.assertRaisesRegex(ValueError, "资金费数据不一致"):
            compare(original, replay("enhanced", .002))

    def test_reject_incomparable_settings(self):
        original, enhanced = self.export("legacy"), self.export("enhanced")
        path = enhanced / "summary.json"
        text = path.read_text(encoding="utf-8")
        for key, value in (("start", "2025-03-02"), ("end", "2025-04-01"), ("initial_cash", 50),
                           ("leverage", 2), ("source", "csv"), ("fee_bps", 11), ("slippage_bps", 7),
                           ("funding_source", "historical"), ("intraday_stops", True), ("ai_report_used", True)):
            with self.subTest(key=key):
                edited = json.loads(text)
                (edited if key in edited else edited["parameters"])[key] = value
                path.write_text(json.dumps(edited), encoding="utf-8")
                with self.assertRaises(ValueError):
                    compare(original, enhanced)
        with self.assertRaisesRegex(ValueError, "标的"):
            compare(original, self.export("enhanced", symbols=("BTCUSDT",)))

    def test_reject_different_candles_or_corrupt_equity_or_trades(self):
        original, enhanced = self.export("legacy"), self.export("enhanced")
        for name in ("candles", "equity", "trades"):
            with self.subTest(name=name):
                path = enhanced / f"{name}.csv"
                rows = path.read_text(encoding="utf-8-sig").splitlines(keepends=True)
                self.assertGreater(len(rows), 1)
                lines = rows[:-1]
                if name == "candles":
                    last = rows[-1].split(",")
                    last[-1] = "123.4\n"
                    lines.append(",".join(last))
                path.write_text("".join(lines), encoding="utf-8-sig")
                with self.assertRaises(ValueError):
                    compare(original, enhanced)
                path.write_text("".join(rows), encoding="utf-8-sig")
