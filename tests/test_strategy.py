"""Synthetic, offline tests of the same rules used in replay and automatic orders."""
from copy import deepcopy
from datetime import date, timedelta
import json
from pathlib import Path
import unittest

from scripts.backtest_engine import simulate
from scripts.strategy import decide, warmup_days


START = date(2025, 1, 6)  # Monday, UTC.
BTC, ETH = "BTCUSDT", "ETHUSDT"


def candle(day, opening, close=None):
    close = opening if close is None else close
    return {"date": (START + timedelta(days=day)).isoformat(), "open": opening, "close": close,
            "high": max(opening, close), "low": min(opening, close), "volume": 1000,
            "turnover": 2_000_000}


def signal(last=100.0):
    return [candle(i, 80 if i < -30 else last) for i in range(-364, 0)]


def holding(qty=1, fired=None):
    return {"quantity": qty, "average_cost": 100, "entry_date": candle(-4, 100)["date"],
            "fired": fired or []}


class DailyStrategyTests(unittest.TestCase):
    def setUp(self):
        template = Path(__file__).resolve().parents[1] / "templates" / "risk_rules.json"
        self.rules = json.loads(template.read_bytes())
        self.rules["universe"]["symbols"] = [BTC]
        self.bars = {BTC: signal()}

    def orders(self, positions=None, price=100, daily=0, weekly=0):
        return decide(self.rules, self.bars, positions or {}, 1000, {s: price for s in self.bars},
                      daily, weekly, 1000)

    def replay(self, *rows, fee=0, slip=0):
        bars = {BTC: self.bars[BTC] + [candle(i, *args) for i, args in enumerate(rows)]}
        return simulate(self.rules, bars, START.isoformat(), bars[BTC][-1]["date"], 1000, fee, slip)

    def test_technical_entry_constrained_by_trend_liquidity_gap_and_extension(self):
        self.assertEqual(warmup_days(self.rules), 364)
        self.assertEqual(self.orders()[0]["amount"], 60)
        self.assertTrue(self.orders(price=103))
        self.assertFalse(self.orders(price=103.01))
        self.rules["position_sizing"]["max_position_pct_of_account"] = 0.02
        self.assertEqual(self.orders()[0]["amount"], 20)
        self.bars[BTC][-1]["turnover"] = 1
        self.assertFalse(self.orders())
        self.bars[BTC] = signal()
        self.bars[BTC][-1] = candle(-1, 115)
        self.assertFalse(self.orders(price=115))
        self.bars[BTC] = signal()
        self.bars[BTC][-199:-100] = [candle(i, 180) for i in range(-199, -100)]
        self.assertFalse(self.orders())
        self.assertEqual(self.orders({BTC: holding()})[0]["reason"], "trend_exit")

    def test_requires_positive_momentum_and_one_signal(self):
        self.bars[BTC] = signal(82)
        self.bars[BTC][0]["high"] = 120
        self.assertFalse(self.orders(price=82))
        self.bars[BTC][-1]["volume"] = 2000
        self.assertTrue(self.orders(price=82))
        self.bars[BTC][-1]["volume"] = 1000
        self.bars[BTC][0]["high"] = 83
        self.assertTrue(self.orders(price=82))
        self.bars[BTC] = signal(80)
        self.assertFalse(self.orders(price=80))
        self.bars[BTC] = signal()[1:]
        self.assertFalse(self.orders())

    def test_rank_slots_buffer_and_no_top_up(self):
        self.rules["universe"]["symbols"] = [ETH, BTC]
        self.bars[ETH] = signal(99)
        sizing = self.rules["position_sizing"]
        sizing["min_cash_buffer_pct"] = 0.90
        self.assertEqual([o["symbol"] for o in self.orders()], [BTC])
        sizing["min_cash_buffer_pct"] = 0.10
        sizing["max_concurrent_positions"] = 1
        self.assertEqual([o["symbol"] for o in self.orders()], [BTC])
        self.assertFalse(self.orders({BTC: holding(qty=0.01)}))
        sizing["max_concurrent_positions"] = 4
        self.assertEqual([o["symbol"] for o in self.orders({BTC: holding(qty=0.01)})], [ETH])
        self.assertEqual([o["symbol"] for o in self.orders({BTC: holding()}, price=90)], [BTC])

    def test_loss_limits_block_buys_but_allow_exits(self):
        self.assertFalse(self.orders(daily=-50))
        self.assertFalse(self.orders(weekly=-100))
        self.assertTrue(self.orders(daily=-49, weekly=-99))
        stop = self.orders({BTC: holding()}, price=95, daily=-50)
        self.assertEqual(stop[0]["reason"], "stop_loss")
        self.rules["stop_loss"]["mode"] = "fixed"
        self.assertFalse(self.orders({BTC: holding()}, price=95))
        self.assertEqual(self.orders({BTC: holding()}, price=93)[0]["reason"], "stop_loss")

    def test_technical_allocation_applies_to_both_preview_and_replay_with_position_cap(self):
        sizing = self.rules["position_sizing"]
        sizing["technical_position_pct"] = .04
        self.assertEqual(self.orders()[0]["amount"], 40)
        self.assertAlmostEqual(self.replay((100,))["trades"][0]["quantity"], .4)
        sizing["max_position_pct_of_account"] = .02
        self.assertEqual(self.orders()[0]["amount"], 20)
        sizing["technical_position_pct"] = 0
        self.assertFalse(self.orders())

    def test_profit_tiers_cascade_once_and_trailing_stop_starts_at_entry(self):
        held = {BTC: holding(100)}
        snapshot = deepcopy(held)
        sale = self.orders(held, price=135)[0]
        self.assertEqual(sale["tiers"], [0.15, 0.3])
        self.assertEqual(sale["quantity"], 43.75)
        self.assertEqual(held, snapshot)
        held[BTC]["fired"] = sale["tiers"]
        self.bars[BTC][-5]["high"] = 200  # predates this holding
        self.assertFalse(self.orders(held, price=135))
        self.bars[BTC][-3]["high"] = 150
        self.assertEqual(self.orders(held, price=135)[0]["reason"], "trailing_stop")

    def test_bad_controls_and_prices_fail_closed(self):
        for section, key, value in (("position_sizing", "max_concurrent_positions", True),
                                    ("position_sizing", "technical_position_pct", True),
                                    ("position_sizing", "technical_position_pct", -0.1),
                                    ("position_sizing", "technical_position_pct", 1.1),
                                    ("stop_loss", "mode", "disabled"),
                                    ("entry_extension", "enabled", "false"),
                                    ("loss_limits", "weekly_loss_limit_pct_of_account", float("nan"))):
            with self.subTest(key=key):
                bad = deepcopy(self.rules)
                bad[section][key] = value
                with self.assertRaises(ValueError):
                    warmup_days(bad)
        with self.assertRaises(ValueError):
            self.orders(price=float("nan"))
        with self.assertRaises(ValueError):
            self.orders({ETH: holding()})

    def test_replay_no_lookahead_and_no_intraday_fills(self):
        rising = self.replay((100, 160), (160,), (70,))
        falling = self.replay((100, 70), (70,), (100,))
        self.assertEqual(rising["trades"][0], falling["trades"][0])
        self.assertEqual(rising["trades"][1]["date"], "2025-01-07")
        self.assertEqual(rising["trades"][1]["tiers"], [0.15, 0.3, 0.5])
        self.assertEqual(falling["trades"][1]["price"], 70)
        self.assertEqual(falling["trades"][1]["reason"], "stop_loss")
        self.assertEqual(rising["trades"][2]["reason"], "trailing_stop")
        self.assertAlmostEqual(rising["summary"]["max_drawdown"], rising["equity"][-1]["equity"] / 1036 - 1)
        self.assertEqual(rising["summary"]["win_rate"], 0.5)
        self.assertEqual(rising["summary"]["open_positions"], 0)
        self.assertEqual(rising["summary"]["benchmark_return"], 70 / 100 - 1)
        json.dumps(rising, allow_nan=False)

    def test_round_trip_cost_basis_fees_and_benchmark(self):
        result = self.replay((100,), (90,), fee=0.001, slip=0.002)
        buy, sell = result["trades"]
        qty = 60 / (1.001 * 100 * 1.002)
        self.assertAlmostEqual(buy["quantity"], qty)
        self.assertAlmostEqual(sell["realized_pnl"], qty * 90 * 0.998 * 0.999 - 60)
        self.assertAlmostEqual(result["summary"]["final_equity"], 1000 + sell["realized_pnl"])
        self.assertAlmostEqual(result["summary"]["fees"], buy["fee"] + sell["fee"])
        self.assertAlmostEqual(result["summary"]["benchmark_return"], 90 / (1.001 * 100 * 1.002) - 1)
        self.assertEqual(result["summary"]["win_rate"], 0)
        self.assertIsNone(result["summary"]["profit_loss_ratio"])

    def test_realized_weekly_loss_expires_on_monday(self):
        self.rules["loss_limits"]["weekly_loss_limit_pct_of_account"] = 0.001
        result = self.replay((100,), (90, 100), *[(100,)] * 6)
        self.assertEqual([(r["date"], r["side"]) for r in result["trades"]],
                         [("2025-01-06", "buy"), ("2025-01-07", "sell"), ("2025-01-13", "buy")])

    def test_no_trades_and_invalid_period(self):
        self.bars[BTC] = signal(80)
        result = self.replay((80,))
        self.assertEqual(result["trades"], [])
        self.assertEqual(result["summary"]["final_equity"], 1000)
        self.assertIsNone(result["summary"]["win_rate"])
        self.assertIsNone(result["summary"]["sharpe"])
        with self.assertRaises(ValueError):
            self.replay((80,), slip=-0.001)
        self.bars[BTC].pop(0)
        with self.assertRaises(ValueError):
            self.replay((80,))


if __name__ == "__main__":
    unittest.main()
