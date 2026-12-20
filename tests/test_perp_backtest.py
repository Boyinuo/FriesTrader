"""Offline linear-contract accounting, timing and report checks."""
from contextlib import redirect_stdout
import csv
from datetime import date, timedelta
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import friestrader
from scripts import backtest
from scripts.backtest_engine import simulate
from scripts.perp_strategy import signal, WARMUP


START = date(2025, 1, 6)  # Monday
EPOCH = (START - date(1970, 1, 1)).days * 86_400_000
SYMBOL = "ETHUSDT"


def day(n):
    return (START + timedelta(days=n)).isoformat()


def bar(n, price, close=None):
    close = price if close is None else close
    return dict(date=day(n), open=price, close=close, high=max(price, close),
                low=min(price, close), turnover=10000000, volume=100000)


def history(trend=1):
    return [bar(i, 100 + i * trend / 2) for i in range(-WARMUP, 0)]


class PerpReplayTests(unittest.TestCase):
    def setUp(self):
        self.rules = friestrader.perp_defaults("linear")[0]
        self.rules["universe"]["symbols"] = [SYMBOL]
        guard = patch("scripts.market_data.urlopen", side_effect=AssertionError("Unexpected network access"))
        guard.start()
        self.addCleanup(guard.stop)

    def replay(self, *candles, trend=1, leverage=1, fee=0, slip=0, funding=None):
        bars = {SYMBOL: history(trend) + list(candles)}
        return simulate(self.rules, bars, day(0), day(len(candles)-1), 1000, fee, slip,
                        market="linear", leverage=leverage, funding=funding)

    def test_completed_candles_only_and_unchanged_prefix(self):
        self.assertEqual(signal(history()), "long")
        self.assertEqual(signal(history(-1)), "short")
        self.assertEqual(signal(history(0)), "flat")
        self.assertEqual(signal(history()[:-1]), "flat")
        rising = self.replay(bar(0, 100, 110), bar(1, 101))
        falling = self.replay(bar(0, 100, 90), bar(1, 101))
        self.assertEqual(rising["trades"][0], falling["trades"][0])
        self.assertEqual(falling["trades"][1]["reason"], "trend_exit")
        self.assertEqual(falling["trades"][1]["price"], 101)
        self.assertEqual(falling["trades"][1]["date"], day(1))
        self.assertEqual(rising["equity"][:1], self.replay(bar(0, 100, 110))["equity"])

    # These accounting examples specify a 60 USDT margin on 1,000 USDT of equity.
    # Keep the hand-calculated fixtures independent from the operator's sizing.
    @patch("scripts.perp_backtest.MARGIN_FRACTION", 0.06)
    def test_both_directions_fees_margin_and_midnight_funding(self):
        for sign in (1, -1):
            with self.subTest(sign=sign):
                out = 100 - sign * 10
                rates = {SYMBOL: {day(0): [(EPOCH, .01), (EPOCH + 28_800_000, .001)],
                                  day(1): [(EPOCH + 86_400_000, .002), (EPOCH + 115_200_000, .03)]}}
                result = self.replay(bar(0, 100), bar(1, out), trend=sign, leverage=2,
                                     fee=.001, slip=.002, funding=rates)
                entry, exit_ = result["trades"]
                self.assertEqual((entry["action"], exit_["action"]), ("open", "close"))
                self.assertEqual(entry["direction"], "long" if sign == 1 else "short")
                self.assertEqual(exit_["side"], "sell" if sign == 1 else "buy")
                self.assertEqual(exit_["reason"], "stop_loss")
                self.assertEqual(entry["margin"], 60)
                self.assertAlmostEqual(entry["notional"], 120)
                qty = 120 / (100 * (1 + sign * .002))
                close = out * (1 - sign * .002)
                funding = -sign * qty * (100 * .001 + out * .002)
                fees = .001 * (120 + qty * close)
                pnl = sign * qty * (close - entry["price"]) + funding - fees
                self.assertAlmostEqual(exit_["realized_pnl"], pnl)
                stats = result["summary"]
                self.assertAlmostEqual(stats["fees"], fees)
                self.assertAlmostEqual(stats["funding_pnl"], funding)
                self.assertAlmostEqual(stats["final_equity"], 1000 + pnl)
                self.assertEqual(stats["close_count"], 1)
                self.assertEqual(stats["win_rate"], 0)
                self.assertEqual(stats["final_margin"], 0)
                self.assertEqual(result["funding"][0]["funding_pnl"], 0)
                self.assertEqual(result["funding"][-1]["funding_pnl"], 0)

    @patch("scripts.perp_backtest.MARGIN_FRACTION", 0.06)
    def test_intraday_margin_breach_and_gap_loss_cap(self):
        result = self.replay(dict(bar(0, 100, 110), low=50), leverage=3)
        self.assertEqual(result["trades"][-1]["reason"], "liquidation")
        self.assertEqual(result["summary"]["liquidations"], 1)
        self.assertGreater(result["summary"]["final_equity"], 940)
        gap = self.replay(bar(0, 100), bar(1, 300), trend=-1, leverage=3)
        self.assertEqual(gap["summary"]["liquidations"], 1)
        self.assertAlmostEqual(gap["summary"]["final_equity"], 940)
        self.assertGreater(gap["summary"]["loss_cap_credit"], 0)

    @patch("scripts.perp_backtest.MARGIN_FRACTION", 0.06)
    def test_loss_limit_slot_buffer_and_invalid_data(self):
        self.rules["loss_limits"]["weekly_loss_limit_pct_of_account"] = .005
        result = self.replay(bar(0, 100), bar(1, 90, 103), bar(2, 104))
        self.assertTrue(result["equity"][-1]["entries_halted"])
        self.assertEqual(len(result["trades"]), 2)
        self.rules["position_sizing"]["min_cash_buffer_pct"] = .95
        self.assertEqual(self.replay(bar(0, 100))["trades"], [])
        for option in ({"leverage": 4}, {"leverage": True}, {"funding": {}},
                       {"funding": {SYMBOL: {day(0): [(EPOCH, .01), (EPOCH, .01)]}}}):
            with self.subTest(option=option), self.assertRaises(ValueError):
                self.replay(bar(0, 100), **option)
        with self.assertRaises(ValueError):
            self.replay(bar(0, 100), bar(2, 100))

    def run_command(self, path, market, *options):
        args = friestrader.command_parser().parse_args(["backtest", "--market", market, *options])
        with redirect_stdout(io.StringIO()):
            return backtest.run(args, friestrader.perp_defaults(args.market)[0], path)

    def test_demo_and_csv_replay_linear_without_network(self):
        with tempfile.TemporaryDirectory() as temp:
            args = ("--start", day(0), "--end", day(180), "--leverage", "3")
            folder = self.run_command(Path(temp), "linear", "--demo", *args)
            self.assertEqual(folder.parent, Path(temp) / "backtests" / "linear")
            stats = json.loads((folder / "summary.json").read_text(encoding="utf-8"))
            self.assertEqual(stats["market"], "linear")
            self.assertEqual(stats["leverage"], 3)
            self.assertGreater(stats["long_entries"], 0)
            self.assertGreater(stats["short_entries"], 0)
            self.assertEqual(stats["parameters"]["funding_source"], "assumed_zero")
            report = (folder / "report.html").read_text(encoding="utf-8")
            for label in ("USDT 永续", "开多", "开空", "资金费为零", "保证金", "平仓胜率", "funding.csv"):
                self.assertIn(label, report)
            replay = self.run_command(Path(temp), "linear", "--csv", str(folder / "candles.csv"), *args)
            self.assertEqual(json.loads((replay / "summary.json").read_text(encoding="utf-8"))["market"], "linear")
            for name in ("equity.csv", "trades.csv", "funding.csv"):
                self.assertEqual((replay / name).read_bytes(), (folder / name).read_bytes())

    def test_partial_warmup_does_not_hide_gaps(self):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            source = folder / "stock.csv"
            args = ("--csv", str(source), "--start", day(0), "--end", day(20), "--symbols", "ANTUSDT")
            for missing in (None, 5):
                with source.open("w", encoding="utf-8", newline="") as stream:
                    writer = csv.DictWriter(stream, fieldnames=["market", "symbol", *bar(0, 100)])
                    writer.writeheader()
                    for n in range(-3, 21):
                        if n != missing:
                            writer.writerow(dict(market="stock-perp", symbol="ANTUSDT", **bar(n, 100+n)))
                if missing is not None:
                    with self.assertRaises(ValueError):
                        self.run_command(folder, "linear", *args)
                    continue
                report = self.run_command(folder, "linear", *args)
                stats = json.loads((report / "summary.json").read_text(encoding="utf-8"))
                self.assertEqual(stats["parameters"]["warmup_days"], 3)
                self.assertEqual(stats["leverage"], 1)
                with (report / "trades.csv").open(encoding="utf-8-sig", newline="") as stream:
                    self.assertEqual(next(csv.DictReader(stream))["date"], day(WARMUP - 3))

    def test_public_replay_requires_historical_rates(self):
        bars = {SYMBOL: history() + [bar(0, 100)]}
        with tempfile.TemporaryDirectory() as temp, patch.object(backtest, "load_bars", return_value=bars), \
                patch("scripts.market_data.load_funding") as rates:
            args = ("--start", day(0), "--end", day(0), "--symbols", SYMBOL)
            rates.return_value = {SYMBOL: {day(0): [(EPOCH + 100, .001)]}}
            folder = self.run_command(Path(temp), "linear", *args)
            rates.assert_called_once_with([SYMBOL], day(0), day(0), market="linear")
            stats = json.loads((folder / "summary.json").read_text(encoding="utf-8"))
            self.assertEqual(stats["parameters"]["funding_source"], "historical")
            self.assertLess(stats["funding_pnl"], 0)
            rates.return_value = {SYMBOL: {}}
            with self.assertRaises(ValueError):
                self.run_command(Path(temp), "linear", *args)

    @patch("scripts.backtest.MARGIN_FRACTION", 0.06)
    @patch("scripts.perp_backtest.MARGIN_FRACTION", 0.06)
    def test_stock_and_commodity_prices_and_funding_use_linear(self):
        symbols = ["ANTUSDT", "CLUSDT", "XAGUSDT", "XAUUSDT"]
        bars = {s: history() + [bar(0, 100)] for s in symbols}
        args = ("--start", day(0), "--end", day(0), "--symbols", *symbols)
        with tempfile.TemporaryDirectory() as temp:
            with patch.object(backtest, "load_bars", return_value=bars) as candles, \
                    patch("scripts.market_data.load_funding") as rates:
                rates.return_value = {s: {day(0): [(EPOCH + 100, .001)]} for s in symbols}
                folder = self.run_command(Path(temp), "linear", *args)
            self.assertEqual(candles.call_args.kwargs["market"], "linear")
            rates.assert_called_once_with(symbols, day(0), day(0), market="linear")
            stats = json.loads((folder / "summary.json").read_text(encoding="utf-8"))
            self.assertEqual(stats["market"], "linear")
            self.assertEqual(stats["parameters"]["symbols"], symbols)
            self.assertAlmostEqual(stats["funding_pnl"], -2.4 / 1.0005)
            replay = self.run_command(Path(temp), "linear", "--csv", str(folder / "candles.csv"), *args)
            self.assertEqual(json.loads((replay / "summary.json").read_text(encoding="utf-8"))["market"], "linear")
            with self.assertRaisesRegex(ValueError, "market"):
                simulate(self.rules, bars, day(0), day(0), 1000, 0, 0, market="tradfi-perp")
            legacy = stats["parameters"]["rules"]
            legacy["execution"]["market"] = "stock-perp"
            result = simulate(legacy, bars, day(0), day(0), 1000, 0, 0, market="stock-perp")
            self.assertEqual(result["summary"]["market"], "tradfi-perp")
