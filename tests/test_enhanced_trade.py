"""Exercise public snapshots and pure perpetual plans without a trading gateway."""
from contextlib import redirect_stdout
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal as D
import io
from pathlib import Path
import unittest
from unittest.mock import patch

import friestrader
from scripts import perp_trade, us_close
from scripts.backtest import _synthetic_hours
from scripts.market_data import MissingMarketData, intraday_windows
from scripts.perp_strategy import DAILY_HISTORY


DAY = date(2025, 3, 20)
APPLE = "AAPLSTOCKUSDT"
NVIDIA = "NVDAUSDT"
BTC = "BTCUSDT"
ETH = "ETHUSDT"


def report(*stocks, market="中"):
    items = [dict(ticker=ticker, bias=bias, risk=risk, reason="虚构观察", source="https://example.org/source")
             for ticker, bias, risk in stocks]
    sections = {f"s{i}": "虚构数据 [来源](https://example.org/market)" for i in range(16)}
    return us_close.validate(dict(day=DAY.isoformat(), session="2025-03-19", market_risk=market, bias_scale=100,
                                  sections=sections, stocks=items), DAY)


class EnhancedTradeTests(unittest.TestCase):
    def setUp(self):
        self.symbols = [APPLE, NVIDIA, BTC, ETH]
        self.rules, self.cfg = friestrader.perp_defaults("linear")
        self.rules["strategy"] = {"mode": "enhanced", "risk_fraction": .003}
        self.rules["universe"]["symbols"] = self.symbols
        self.cfg.update(symbols=self.symbols, leverage=1, max_orders_per_day=4,
                        max_daily_usdt=D(200), max_order_usdt=D(100), max_spread_bps=D(25))
        self.book = dict(allocation="1000", keyId=None, market="linear", network="demo", orders=[])
        self.held = {}
        self.mark = 100
        self.volume = {}
        self.trend = {}
        for name in ("scripts.market_data.urlopen", "scripts.live_ledger.gateway", "subprocess.run"):
            guard = patch(name, side_effect=AssertionError(f"Unexpected external call to {name}"))
            guard.start()
            self.addCleanup(guard.stop)

    def history(self, symbol):
        bars = []
        step = self.trend.get(symbol, 1)
        for i in range(-DAILY_HISTORY, 0):
            op = 100 + step * i
            close = op + step
            volume = self.volume.get(symbol, 100) if i == -1 else 100
            bars.append(dict(date=(DAY + timedelta(days=i)).isoformat(), open=op, high=max(op, close),
                             low=min(op, close), close=close, volume=volume, turnover=volume * op))
        return bars

    def quote(self, market, symbol, **options):
        stock = symbol in (APPLE, NVIDIA)
        item = dict(symbol=symbol, baseCoin=symbol[:-4], quoteCoin="USDT", settleCoin="USDT",
                    status="Trading", contractType="LinearPerpetual", symbolType="stock" if stock else "",
                    marketRegion="US" if stock else "", underlyingTicker="NVDA" if symbol == NVIDIA else "",
                    priceFilter=dict(tickSize="0.01", minPrice="0.01", maxPrice="5000"),
                    leverageFilter=dict(minLeverage="1", maxLeverage="3", leverageStep="1"),
                    lotSizeFilter=dict(qtyStep="0.001", minOrderQty="0.001", maxOrderQty="50",
                                       minNotionalValue="5"))
        price = str(self.mark)
        tick = dict(indexPrice=price, markPrice=price, ask1Price=price, bid1Price=price, fundingRate="0")
        return dict(instrument=item, ticker=tick)

    def snapshots(self, *symbols, failure=None):
        daily = {s: self.history(s) for s in symbols}
        hourly = _synthetic_hours(daily, DAY - timedelta(days=10))

        def get_hours(symbol, now, count, *, network):
            if failure:
                raise failure
            return intraday_windows(hourly[symbol], now.date().isoformat(), count)

        with patch.object(perp_trade, "load_bars", return_value=daily) as days, \
                patch.object(perp_trade, "load_recent_windows", side_effect=get_hours) as hours, \
                patch.object(perp_trade.markets, "quote", side_effect=self.quote):
            data = perp_trade.snapshots("linear", symbols, DAY, network="demo", held=self.held, enhanced=True,
                                        factors=self.rules["strategy"].get("factors"))
        for s in symbols:
            days.assert_any_call([s], (DAY - timedelta(days=DAILY_HISTORY)).isoformat(), "2025-03-19",
                                 network="demo", market="linear", required_from="2025-02-28")
            hours.assert_any_call(s, datetime(2025, 3, 20, tzinfo=timezone.utc), 60, network="demo")
        return data

    def plan(self, data, research=None, **options):
        perp_trade.apply_research(data, research, self.rules)
        account = (D(1000), self.held, D(0), D(0))
        return perp_trade.plan(self.book, account, data, self.rules, self.cfg, DAY, **options)

    def test_custom_scoring_and_stop_in_preview(self):
        self.rules["strategy"].update(risk_fraction=.0004,
                                      factors=dict(atr_stop_multiplier=4, volume_ratio_full_score=2,
                                                   report_weight_pct=0))
        data = self.snapshots(APPLE)
        rows, _ = self.plan(data, report(("AAPL", -100, "低")))
        self.assertEqual(data[APPLE]["analysis"]["score"], 94)
        self.assertEqual(data[APPLE]["score"], 94)
        self.assertEqual(data[APPLE]["stop"], .04)
        self.assertEqual(D(rows[0]["price"]) * D(rows[0]["qty"]), D(10))
        self.assertEqual(self.plan(data, report(("AAPL", 100, "高")))[0], [])

    def test_ranks_by_strength_then_report_bias_without_changing_direction(self):
        self.rules["position_sizing"]["max_concurrent_positions"] = 1
        self.volume.update({APPLE: 80, NVIDIA: 150})
        for step in (1, -1):
            self.trend.update({APPLE: step, NVIDIA: step})
            data = self.snapshots(APPLE, NVIDIA)
            rows, _ = self.plan(data, report(("AAPL", 0, "中"), ("NVDA", 0, "中")))
            self.assertEqual([r["symbol"] for r in rows], [NVIDIA])
            rows, _ = self.plan(data, report(("AAPL", step * 100, "低"), ("NVDA", -step * 100, "低")))
            self.assertEqual([r["symbol"] for r in rows], [APPLE])
            self.assertEqual(rows[0]["side"], "Buy" if step == 1 else "Sell")
            self.assertFalse(rows[0]["reduceOnly"])
            self.assertEqual(data[APPLE]["analysis"]["score"], step * 95)
            self.assertEqual(data[APPLE]["score"], step * 97)
            self.assertEqual(data[APPLE]["rank_strength"], 96.5)
            self.assertEqual(data[NVIDIA]["score"], step * 40)

    def test_mixed_universe_uses_the_same_technical_weight_and_never_blends_twice(self):
        self.rules["position_sizing"]["max_concurrent_positions"] = 1
        self.volume.update({APPLE: 80, BTC: 150})
        data = self.snapshots(APPLE, BTC)
        rows, _ = self.plan(data, report(("AAPL", 0, "中")))
        self.assertEqual([row["symbol"] for row in rows], [BTC])
        self.assertEqual((data[APPLE]["score"], data[BTC]["score"]), (67, 70))
        # Native +2 contributes 0.6, while +23 contributes 6.9.
        rows, _ = self.plan(data, report(("AAPL", 2, "中")))
        self.assertEqual([row["symbol"] for row in rows], [BTC])
        self.assertEqual(data[APPLE]["rank_strength"], 67.1)
        for _ in range(2):
            rows, _ = self.plan(data, report(("AAPL", 23, "中")))
            self.assertEqual([row["symbol"] for row in rows], [APPLE])
            self.assertEqual((data[APPLE]["score"], data[BTC]["score"]), (73, 70))
            self.assertEqual(data[APPLE]["rank_strength"], 73.4)
            self.assertEqual(data[APPLE]["analysis"]["score"], 95)
            self.assertEqual(data[APPLE]["screen"]["bias"], 23)

    def test_ranking_keeps_differences_hidden_by_rounding(self):
        self.rules["position_sizing"]["max_concurrent_positions"] = 1
        data = self.snapshots(APPLE, NVIDIA)
        data[APPLE]["analysis"]["score"] = 68
        data[NVIDIA]["analysis"]["score"] = 69
        rows, _ = self.plan(data, report(("AAPL", 0, "中"), ("NVDA", 0, "中")))
        self.assertEqual((data[APPLE]["score"], data[NVIDIA]["score"]), (48, 48))
        self.assertEqual([row["symbol"] for row in rows], [NVIDIA])

    def test_unavailable_or_high_risk_research_blocks_only_new_us_stock_orders(self):
        cases = [(None, "不可用"), (report(), "缺少"), (report(("AAPL", 100, "高")), "个股高风险"),
                 (report(("AAPL", 100, "低"), market="高"), "市场高风险")]
        for info, reason in cases:
            with self.subTest(reason=reason):
                data = self.snapshots(APPLE, BTC)
                rows, notes = self.plan(data, info)
                self.assertEqual([r["symbol"] for r in rows], [BTC])
                self.assertNotIn("screen", data[BTC])
                self.assertEqual(data[APPLE]["score"], data[BTC]["score"])
                self.assertIn(reason, notes[APPLE])

    def test_positive_report_cannot_override_volume_or_neutral_signal(self):
        self.volume[APPLE] = 1
        self.trend[NVIDIA] = 0
        data = self.snapshots(APPLE, NVIDIA)
        rows, _ = self.plan(data, report(("AAPL", 100, "低"), ("NVDA", 100, "低")))
        self.assertEqual(rows, [])
        self.assertFalse(data[APPLE]["analysis"]["entry"])
        self.assertEqual(data[NVIDIA]["direction"], "flat")
        self.assertEqual(data[NVIDIA]["score"], 0)

    def test_hourly_failure_blocks_entry_but_keeps_atr_and_trend_exits(self):
        self.mark = 98
        for failure in (MissingMarketData("missing"), OSError("temporary outage")):
            with self.subTest(failure=failure):
                self.held.clear()
                data = self.snapshots(APPLE, failure=failure)
                rows, notes = self.plan(data, report(("AAPL", 10, "低")))
                self.assertEqual(rows, [])
                self.assertIn("小时线", notes[APPLE])
                self.assertEqual(data[APPLE]["direction"], "long")
                self.assertEqual(data[APPLE]["stop"], .02)
                for side, reason in (("long", "stop_loss"), ("short", "trend_exit")):
                    self.held[APPLE] = dict(quantity=D(".25"), average_cost=D(100), side=side)
                    rows, _ = self.plan(data, None, funding_ok=False)
                    self.assertEqual(len(rows), 1)
                    self.assertEqual(rows[0]["reason"], reason)
                    self.assertTrue(rows[0]["reduceOnly"])
                    self.assertEqual(rows[0]["side"], "Sell" if side == "long" else "Buy")

    def test_risk_size_and_reserved_exit_for_same_day_stop(self):
        self.rules["strategy"]["risk_fraction"] = .0002
        self.cfg.update(max_orders_per_day=2)
        rows, notes = self.plan(self.snapshots(BTC, ETH))
        opening, = rows
        self.assertEqual(opening["symbol"], BTC)
        self.assertEqual(D(opening["qty"]) * D(opening["price"]), D("10"))
        self.assertIn("预留", notes[ETH])
        self.book["orders"].append(dict(opening, status="Filled", filled=opening["qty"], fill_date=DAY.isoformat()))
        self.held[BTC] = dict(quantity=D(opening["qty"]), average_cost=D(100), side="long")
        rows, notes = self.plan(self.snapshots(BTC, ETH), repeat=True)
        self.assertEqual(rows, [])
        self.assertIn("预留", notes[ETH])
        self.mark = 98
        rows, _ = self.plan(self.snapshots(BTC, ETH), repeat=True)
        closing, = rows
        self.assertEqual(closing["symbol"], BTC)
        self.assertTrue(closing["reduceOnly"])
        self.assertEqual((closing["reason"], closing["qty"]), ("stop_loss", opening["qty"]))
        self.assertNotEqual(closing["orderLinkId"], opening["orderLinkId"])

    def test_daily_notional_reservation_shrinks_second_candidate(self):
        self.cfg.update(max_order_usdt=D(100), max_daily_usdt=D(150))
        rows, _ = self.plan(self.snapshots(BTC, ETH))
        self.assertEqual([D(r["qty"]) * D(r["price"]) for r in rows], [D(50), D(25)])

    def test_continuous_with_positions_distinguishes_pending_failed_and_ready(self):
        self.cfg.update(symbols=[APPLE, NVIDIA])
        self.held[APPLE] = dict(quantity=D(".25"), average_cost=D(100), side="long")
        stamp = datetime.fromisoformat(DAY.isoformat()).replace(tzinfo=timezone.utc)
        ready = report(("AAPL", 2, "低"), ("NVDA", 37, "低"))
        for done, result, message in ((False, None, "日报生成中"), (True, None, "当日日报不可用"),
                                      (True, ready, "倾向 +37 | 事件风险 低 | ADX")):
            with self.subTest(message=message), redirect_stdout(io.StringIO()) as out, \
                    patch.object(perp_trade.auto_trade, "utcnow", return_value=stamp), \
                    patch.object(perp_trade, "check_active"), patch.object(perp_trade, "check_position"), \
                    patch.object(perp_trade.ledger, "load_book", return_value=self.book), \
                    patch.object(perp_trade.ledger, "sync"), patch.object(perp_trade.ledger, "save"), \
                    patch.object(perp_trade, "sync_funding"), \
                    patch.object(perp_trade.auto_trade, "ready_for_cycle", return_value=True), \
                    patch.object(perp_trade, "portfolio", return_value=(D(1000), self.held, D(0), D(0))), \
                    patch.object(perp_trade, "snapshots", return_value=self.snapshots(APPLE, NVIDIA)), \
                    patch.object(us_close, "start") as start, patch.object(perp_trade, "show", wraps=perp_trade.show) as show:
                start.return_value.done.return_value = done
                start.return_value.result.return_value = result
                perp_trade.check_position.return_value = None
                self.book["last_cycle"] = DAY.isoformat()
                self.cfg["network"] = "demo"
                # Observe planning only. No order may reach the gateway.
                with patch.object(perp_trade.ledger, "gateway", return_value={"availableUsd": "1000"}), \
                        patch.object(perp_trade.markets, "ticker", return_value=self.quote("linear", NVIDIA)["ticker"]), \
                        patch.object(perp_trade.ledger, "submit") as submit:
                    perp_trade.cycle(Path("state/linear"), self.cfg, self.rules, None, "demo", repeat=True)
                self.assertEqual(submit.call_count, int(result is not None))
                self.assertEqual(start.return_value.result.called, done)
                preview = " ".join(out.getvalue().split())
                self.assertIn(message, preview.split("NVDAUSDT | 信号", 1)[1].split("─", 1)[0])
                self.assertEqual(show.call_args.args[2][APPLE], "hold")
                self.assertNotIn("缺少当日美股日报", out.getvalue())

    def test_pending_report_never_delays_stop_and_preview_requotes_after_wait(self):
        self.cfg.update(symbols=[APPLE])
        self.rules["strategy"]["factors"] = {"volume_ratio_full_score": 2}
        self.held[APPLE] = dict(quantity=D(".25"), average_cost=D(100), side="long")
        stamp = datetime.fromisoformat(DAY.isoformat()).replace(tzinfo=timezone.utc)
        for immediate_stop in (True, False):
            self.mark = 98 if immediate_stop else 100
            quotes = [self.snapshots(APPLE)]
            if not immediate_stop:
                self.mark = 98
                quotes.append(self.snapshots(APPLE))
            with self.subTest(immediate_stop=immediate_stop), redirect_stdout(io.StringIO()), \
                    patch.object(perp_trade.auto_trade, "utcnow", return_value=stamp), \
                    patch.object(perp_trade.ledger, "load_book", return_value=self.book), \
                    patch.object(perp_trade, "portfolio", return_value=(D(1000), self.held, D(0), D(0))), \
                    patch.object(perp_trade, "snapshots", side_effect=quotes) as fetch, \
                    patch.object(perp_trade, "show") as show, patch.object(us_close, "start") as start:
                job = start.return_value
                job.done.side_effect = lambda: job.result.called
                job.result.return_value = report(("AAPL", 10, "低"))
                perp_trade.cycle(Path("state/linear"), self.cfg, self.rules, None, None)
                start.assert_called_once_with(Path("state"), DAY)
                self.assertEqual(fetch.call_count, len(quotes))
                for request in fetch.call_args_list:
                    self.assertEqual(request.kwargs["factors"], self.rules["strategy"]["factors"])
                self.assertEqual(job.result.called, not immediate_stop)
                closing, = show.call_args.args[1]
                self.assertEqual(closing["reason"], "stop_loss")
                self.assertTrue(closing["reduceOnly"])
