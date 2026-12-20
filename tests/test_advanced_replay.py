"""No exchange or model is consulted by an enhanced historical replay."""
from contextlib import redirect_stdout
from datetime import date, timedelta
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import friestrader
from scripts import backtest
from scripts.backtest_engine import simulate
from scripts.perp_backtest import DAY_MS, EPOCH, HOUR_MS, validate_controls


FIRST = date(2025, 3, 15)
SYMBOL = "ZZZUSDT"


def bar(n, op, close, volume=100):
    return dict(date=(FIRST + timedelta(days=n)).isoformat(), open=op, high=max(op, close),
                low=min(op, close), close=close, volume=volume, turnover=volume * op)


def series(*today):
    return [bar(n, 100 + n, 101 + n) for n in range(-60, 0)] + list(today)


def hours(bars):
    return backtest._synthetic_hours(bars, FIRST - timedelta(days=10))


class EnhancedReplayTest(unittest.TestCase):
    def setUp(self):
        self.rules = friestrader.perp_defaults("linear")[0]
        self.rules["universe"]["symbols"] = [SYMBOL]
        self.rules["strategy"] = dict(mode="enhanced", risk_fraction=.003)
        guard = patch("scripts.market_data.urlopen", side_effect=AssertionError("HTTP not expected"))
        guard.start()
        self.addCleanup(guard.stop)

    def replay(self, bars, *, candles=None, fee=0, **kwargs):
        last = bars[SYMBOL][-1]["date"]
        return simulate(self.rules, bars, FIRST.isoformat(), last, 1000, fee, 0,
                        market="linear", hourly=hours(bars) if candles is None else candles, **kwargs)

    def test_prior_candles_only_and_risk_sizing(self):
        self.rules["strategy"]["risk_fraction"] = .0002
        stable = self.replay({SYMBOL: series(bar(0, 100, 101))})
        drop = self.replay({SYMBOL: series(bar(0, 100, 90))})
        self.assertEqual(stable["signals"], drop["signals"])
        self.assertEqual(stable["trades"], drop["trades"])
        self.assertEqual(stable["signals"][0]["stop_fraction"], .02)
        self.assertAlmostEqual(stable["trades"][0]["notional"], 10)
        self.assertTrue(stable["signals"][0]["entry"])

    def test_custom_technical_score_and_atr_stop_drive_replay_without_report_bias(self):
        self.rules["strategy"].update(risk_fraction=.0004,
                                      factors=dict(atr_stop_multiplier=4, volume_ratio_full_score=2,
                                                   report_weight_pct=80))
        result = self.replay({SYMBOL: series(bar(0, 100, 101))})
        self.assertEqual(result["signals"][0]["score"], 94)
        self.assertEqual(result["signals"][0]["stop_fraction"], .04)
        self.assertAlmostEqual(result["trades"][0]["notional"], 10)

    def test_ranking_reserves_order_count_and_notional(self):
        weak = "AAAUSDT"
        bars = {s: series(bar(0, 100, 101)) for s in (weak, SYMBOL)}
        bars[weak][-2]["volume"] = 80
        self.rules["universe"]["symbols"] = [weak, SYMBOL]
        cfg = dict(max_orders_per_day=3, max_order_usdt=50, max_daily_usdt=70)
        result = self.replay(bars, limits_cfg=cfg)
        self.assertTrue(all(row["entry"] for row in result["signals"]))
        self.assertGreater(result["signals"][1]["score"], result["signals"][0]["score"])
        trade, = result["trades"]
        self.assertEqual(trade["symbol"], SYMBOL)
        self.assertAlmostEqual(trade["notional"], 35)
        cfg.update(max_daily_usdt=200)
        self.assertEqual(len(self.replay(bars, limits_cfg=cfg)["trades"]), 1)
        cfg.update(max_orders_per_day=1)
        self.assertFalse(self.replay(bars, limits_cfg=cfg)["trades"])

    def test_hourly_gap_and_settlement_at_stop_then_after_stop(self):
        bars = {SYMBOL: series(dict(bar(0, 100, 100), low=91))}
        hourly = hours(bars)
        rows = hourly[SYMBOL][-24:]
        rows[1].update(close=91, low=91)
        rows[2].update(open=91, low=91)
        # Price at 02:00 is already through the stop. Only the 02:00
        # settlement is charged, not the one after the reduce-only fill.
        t = (FIRST - EPOCH).days * DAY_MS
        funding = {SYMBOL: {FIRST.isoformat(): [(t + 2 * HOUR_MS, .01), (t + 3 * HOUR_MS, .02)]}}
        result = self.replay(bars, candles=hourly, intraday_stops=True, funding=funding)
        entry, exit_ = result["trades"]
        self.assertEqual((exit_["hour_utc"], exit_["reason"], exit_["price"]), (2, "stop_loss", 91))
        self.assertAlmostEqual(result["summary"]["funding_pnl"], -entry["quantity"] * 91 * .01)
        self.assertEqual(result["funding"][-1]["signed_quantity"], 0)
        self.assertEqual(len(self.replay(bars, candles=hourly)["trades"]), 1)
        rows[1].update(low=90)
        with self.assertRaisesRegex(ValueError, "不一致"):
            self.replay(bars, candles=hourly, intraday_stops=True)

    def test_bounded_partial_exit_leaves_correct_collateral_and_fees(self):
        bars = {SYMBOL: series(bar(0, 100, 90), bar(1, 110, 110), bar(2, 91, 91))}
        cfg = dict(max_orders_per_day=2, max_order_usdt=50, max_daily_usdt=100)
        result = self.replay(bars, limits_cfg=cfg, fee=.001)
        entry, part, rest = result["trades"]
        self.assertEqual((part["reason"], rest["reason"]), ("trend_exit", "stop_loss"))
        self.assertAlmostEqual(part["notional"], 50)
        self.assertAlmostEqual(part["margin"] + rest["margin"], entry["margin"])
        self.assertAlmostEqual(part["quantity"] + rest["quantity"], entry["quantity"])
        self.assertEqual(result["summary"]["partial_exits"], 1)
        self.assertFalse(result["positions"])
        self.assertAlmostEqual(1000 + result["summary"]["realized_pnl"], result["summary"]["final_equity"])

    def test_bad_config_or_missing_hourly_fails(self):
        bars = {SYMBOL: series(bar(0, 100, 101))}
        with self.assertRaisesRegex(ValueError, "小时线"):
            self.replay(bars, candles={})
        for cfg in (None, {"mode": "unknown"}, {"risk_fraction": True}, {"risk_fraction": 0},
                    {"risk_fraction": 2}, {"risk_fraction": float("nan")}, {"factors": None},
                    {"factors": {"weights": {"daily": -10}}}):
            with self.subTest(cfg=cfg), self.assertRaisesRegex(ValueError, "strategy"):
                validate_controls({**self.rules, "strategy": cfg}, "linear")
        with self.assertRaisesRegex(ValueError, "上限"):
            self.replay(bars, limits_cfg={"max_order_usdt": 0})

    def test_enhanced_demo_export_and_byte_identical_csv_replay(self):
        args = friestrader.command_parser().parse_args(["backtest", "--market", "linear", "--demo",
                                                       "--start", "2025-01-01", "--end", "2025-03-31"])
        args.strategy, args.intraday_stops = "enhanced", True
        rules = friestrader.perp_defaults("linear")[0]
        with TemporaryDirectory() as folder, redirect_stdout(io.StringIO()):
            path = backtest.run(args, rules, Path(folder))
            summary = json.loads((path / "summary.json").read_text(encoding="utf-8"))
            self.assertFalse(summary["parameters"]["ai_report_used"])
            self.assertGreater(summary["trade_count"], 0)
            self.assertIn("未", (path / "report.html").read_text(encoding="utf-8"))
            args.demo, args.csv = False, path / "candles.csv"
            with self.assertRaisesRegex(ValueError, "hourly-csv"):
                backtest.run(args, rules, Path(folder))
            args.hourly_csv = path / "hourly.csv"
            again = backtest.run(args, rules, Path(folder))
            for name in ("trades.csv", "signals.csv", "equity.csv", "hourly.csv"):
                self.assertEqual((path / name).read_bytes(), (again / name).read_bytes())

    def test_threshold_overrides_only_affect_current_replay(self):
        args = friestrader.command_parser().parse_args([
            "backtest", "--market", "linear", "--demo", "--strategy", "enhanced",
            "--start", "2025-01-01", "--end", "2025-01-08", "--min-volume-ratio", "10"])
        self.rules["strategy"]["factors"] = {"atr_stop_multiplier": 3}
        with TemporaryDirectory() as folder, redirect_stdout(io.StringIO()):
            path = backtest.run(args, self.rules, Path(folder))
            stats = json.loads((path / "summary.json").read_bytes())
            self.assertEqual(stats["trade_count"], 0)
            self.assertEqual(stats["parameters"]["rules"]["strategy"]["filters"]["min_volume_ratio"], 10)
            self.assertNotIn("filters", self.rules["strategy"])
            factors = stats["parameters"]["rules"]["strategy"]["factors"]
            self.assertEqual(factors["atr_stop_multiplier"], 3)
            self.assertEqual(factors["weights"]["adx"], 15)
            self.assertEqual(self.rules["strategy"]["factors"], {"atr_stop_multiplier": 3})
            self.assertIn("3 倍 ATR", (path / "report.html").read_text(encoding="utf-8"))
            args.min_adx = -1
            with self.assertRaisesRegex(ValueError, "min_adx"):
                backtest.run(args, self.rules, Path(folder))
