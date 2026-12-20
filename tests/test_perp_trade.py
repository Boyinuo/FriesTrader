"""Full perpetual application path with a fake Bybit exchange and no subprocesses or sockets."""
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from io import StringIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import friestrader as app
from scripts import auto_trade, live_ledger as ledger, markets, perp_trade


class PerpetualTest(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        temp = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.root = temp / "state"
        stack.enter_context(patch.object(app, "STATE", self.root))
        stack.enter_context(patch.object(app, "ENV_FILE", temp / ".env"))
        stack.enter_context(patch.object(app.us_close, "for_trading", return_value=dict(
            day="2026-11-25", session="2026-11-24", market_risk="低", bias_scale=100,
            stocks=[dict(ticker="ANT", risk="低", bias=0)])))
        stack.enter_context(patch("scripts.market_data.urlopen", side_effect=AssertionError("Unexpected HTTP")))
        stack.enter_context(patch("subprocess.run", side_effect=AssertionError("Unexpected process")))
        self.output = stack.enter_context(redirect_stdout(StringIO()))
        app.init_legacy()
        self.market_name = "linear"
        self.state = self.root / self.market_name
        # These original regression fixtures intentionally provide just 20 closes.
        rules = self.read("risk_rules.json")
        self.assertEqual(rules["strategy"]["mode"], "enhanced")
        rules["strategy"]["mode"] = "legacy"
        (self.state / "risk_rules.json").write_text(json.dumps(rules), encoding="utf-8")
        self.cfg = self.read("auto.json")
        self.select("ANTUSDT")
        self.now = datetime(2026, 11, 25, 0, 1, tzinfo=timezone.utc)
        self.trend = 1
        self.tick = dict(lastPrice="100", markPrice="100", indexPrice="100", fundingRate="-0.0001",
                         bid1Price="99.99", ask1Price="100")
        self.size, self.side, self.average = "0", "", ""
        self.available, self.leverage, self.open_orders = "1000", "1", False
        self.creates = []
        self.refused = self.uncertain = self.wrong_reduce = self.partial = False
        self.funding_error = False
        self.private = stack.enter_context(patch.object(ledger, "gateway", side_effect=self.exchange))
        self.history = stack.enter_context(patch.object(perp_trade, "load_bars", side_effect=self.bars))
        self.quote = stack.enter_context(patch.object(markets, "quote", side_effect=self.market))
        stack.enter_context(patch.object(markets, "ticker", side_effect=lambda *a, **kw: self.tick))
        stack.enter_context(patch.object(auto_trade, "utcnow", side_effect=lambda: self.now))

    def select(self, symbol):
        self.symbol = symbol
        self.set_watchlist([symbol])
        self.configure(symbols=[symbol])

    def set_watchlist(self, symbols):
        rules = self.read("risk_rules.json")
        rules["universe"]["symbols"] = symbols
        (self.state / "risk_rules.json").write_text(json.dumps(rules), encoding="utf-8")

    def read(self, name):
        return json.loads((self.state / name).read_text(encoding="utf-8"))

    def book(self):
        return self.read(f"auto-{self.cfg['network']}.json")

    def configure(self, **data):
        self.cfg.update(data)
        (self.state / "auto.json").write_text(json.dumps(self.cfg), encoding="utf-8")

    def invoke(self, *action):
        args = app.command_parser().parse_args(["auto", "--market", self.market_name, *action])
        auto_trade.run(args, self.root, app.load_rules, app.run_lock)

    def demo_cycle(self, *, repeat=True):
        cfg = auto_trade.settings(self.state, "linear")
        rules = app.load_rules(self.state / "risk_rules.json", "linear")
        perp_trade.cycle(self.state, cfg, rules, lambda path: app.load_rules(path, "linear"),
                         "demo", repeat=repeat)

    def open_demo_long_before_stop(self, **limits):
        self.configure(enabled=True, **limits)
        self.demo_cycle(repeat=False)
        self.assertEqual(len(self.creates), 1)
        self.assertFalse(self.creates[0]["reduceOnly"])
        self.assertEqual(self.side, "Buy")
        self.tick.update(lastPrice="92", markPrice="92", indexPrice="92", bid1Price="91.99", ask1Price="92")

    def next_demo_cycle(self):
        self.now += timedelta(minutes=5)
        self.demo_cycle()

    def web_close(self, *, next_day=False):
        self.configure(enabled=True)
        self.invoke("--submit", "demo")
        entry, = self.book()["orders"]
        self.now += timedelta(days=int(next_day), minutes=5)
        self.size, self.side, self.average = "0", "", ""
        stamp = int(self.now.timestamp() * 1000) - 1_000
        opened = dict(symbol=self.symbol, orderId=entry["orderId"], orderLinkId=entry["orderLinkId"],
                      execId="entry", execType="Trade", createType="CreateByUser", side=entry["side"],
                      execTime=str(entry["fill_time_ms"]), execQty=entry["filled"], execValue=entry["value"],
                      execPrice=entry["price"], execFee=entry["quote_fee"], feeCurrency="USDT", closedSize="0")
        qty = Decimal(entry["filled"])
        closed = dict(opened, orderId="external", orderLinkId="", execId="exit", createType="CreateByClosing",
                      side="Sell", execTime=str(stamp), execPrice="101", execValue=str(qty * 101),
                      closedSize=entry["filled"], execFee="0.02")
        fills = [closed, dict(opened, execType="Funding", execId="funding", execTime=str(stamp-1)), opened]

        def exchange(network, op, **fields):
            if op == "executions":
                self.assertEqual((network, fields["symbol"], fields["market"]), ("demo", self.symbol, "linear"))
                return dict(fills=fills)
            if op == "funding":
                self.assertLess(fields["endTime"], stamp)
                return {"events": [dict(id="fund", transactionTime=str(stamp-1), funding="-0.1")]}
            return self.exchange(network, op, **fields)

        self.private.reset_mock()
        self.private.side_effect = exchange
        self.history.reset_mock()
        return fills

    def test_demo_loop_imports_before_signals_once_and_honors_manual_exit_day(self):
        fills = self.web_close(next_day=True)
        path = self.state / "auto-demo.json"
        original = path.read_bytes()
        entry = self.book()["orders"][0]
        with patch.object(perp_trade.us_close, "start", wraps=perp_trade.us_close.start) as research:
            def check_before_quotes(*args, **kw):
                self.assertIn("manual_closes", self.book())
                self.assertTrue(research.called)
                return self.bars(*args, **kw)
            self.history.side_effect = check_before_quotes
            self.demo_cycle()
            self.next_demo_cycle()
        book = self.book()
        self.assertEqual(len(self.creates), 1)
        self.assertEqual([c.args[1] for c in self.private.call_args_list].count("executions"), 1)
        self.assertEqual([c.args[1] for c in self.private.call_args_list].count("funding"), 2)
        self.assertEqual(book["orders"], [entry])
        self.assertEqual(book["manual_closes"], [dict(after=entry["orderLinkId"], symbol=self.symbol, fills=fills[:1])])
        backup, = (self.state / "backups").glob("*.json")
        self.assertEqual(backup.read_bytes(), original)
        wallet, held, daily, weekly = perp_trade.portfolio(book, self.now.date())
        net = Decimal(entry["filled"]) - Decimal("0.12")
        self.assertEqual((held, daily, weekly), ({}, net, net - Decimal("0.01")))
        self.assertEqual(wallet, Decimal(book["allocation"]) + weekly)
        self.assertIn("今日已手动平仓", self.output.getvalue())
        self.assertNotIn(self.symbol, perp_trade.perp_closes.closed_on(book, self.now.date() + timedelta(days=1)))

    def test_sync_web_close_even_when_disabled_and_without_restarting_a_cycle(self):
        fills = self.web_close()
        first = fills[0]
        half = Decimal(first["execQty"]) / 2
        first.update(execQty=str(half), closedSize=str(half), execValue=str(half * 101), execFee="0.01")
        fills.insert(1, dict(first, execId="exit2"))
        self.configure(enabled=False)
        (self.root / "AUTO_STOP").touch()
        for _ in range(2):
            self.invoke("--sync", "demo")
        self.assertEqual(len(self.book()["manual_closes"]), 1)
        self.assertEqual(len(self.creates), 1)
        self.history.assert_not_called()
        self.assertEqual(perp_trade.portfolio(self.book(), self.now.date())[1], {})

    def test_manual_adjustment_or_unproved_close_stops_before_research_and_leaves_book_intact(self):
        fills = self.web_close()
        original = self.book()
        close = fills[0]
        for change in (dict(createType="CreateByUser"), dict(side="Buy"), dict(closedSize="0"),
                       dict(execQty="0.1", closedSize="0.1", execValue="10.1"), dict(feeCurrency="BTC"),
                       dict(execTime=fills[-1]["execTime"]), dict(execId="entry"), dict(execType="BustTrade")):
            with self.subTest(change=change), self.assertRaises(ValueError):
                fills[0] = dict(close, **change)
                self.demo_cycle()
        fills[0] = close
        with patch.object(perp_trade.perp_funding, "refresh", side_effect=ValueError("资金费异常")), \
                self.assertRaisesRegex(ValueError, "资金费异常"):
            self.demo_cycle()
        for size, side in (("0.1", "Buy"), ("1", "Sell")):
            self.size, self.side = size, side
            with self.assertRaisesRegex(ValueError, "持仓方向或数量"):
                self.demo_cycle()
        self.assertEqual(self.book(), original)
        self.assertFalse((self.state / "backups").exists())
        self.history.assert_not_called()
        self.assertEqual(len(self.creates), 1)

    def bars(self, symbols, start, end, *, market, network):
        self.assertEqual(market, self.market_name)
        last = datetime.fromisoformat(end).date()
        return {s: [dict(date=(last - timedelta(days=19-i)).isoformat(), close=100+(i-19)*self.trend)
                    for i in range(20)] for s in symbols}

    def market(self, market, symbol, **kwargs):
        self.assertEqual(market, self.market_name)
        crypto = symbol in ("BTCUSDT", "BNBUSDT", "ETHUSDT")
        stock = not crypto and symbol not in ("CLUSDT", "XAUUSDT", "XAGUSDT")
        item = dict(symbol=symbol, baseCoin=symbol[:-4], quoteCoin="USDT", settleCoin="USDT",
                    status="Trading", contractType="LinearPerpetual",
                    symbolType="" if crypto else "stock" if stock else "commodity",
                    marketRegion="US" if stock else "",
                    priceFilter=dict(tickSize="0.01", minPrice="0.01", maxPrice="5000"),
                    leverageFilter=dict(minLeverage="1", maxLeverage="10", leverageStep="0.01"),
                    lotSizeFilter=dict(qtyStep="0.001", minOrderQty="0.001", maxOrderQty="10", minNotionalValue="5"))
        return dict(instrument=item, ticker=self.tick)

    def exchange(self, network, op, **fields):
        self.assertEqual(network, self.cfg["network"])
        if op == "identity":
            return {"keyId": "a" * 64}
        self.assertEqual(fields["market"], self.market_name)
        self.assertEqual(fields["symbol"], self.symbol)
        self.assertEqual(fields["keyId"], "a" * 64)
        if op == "position":
            return dict(symbol=self.symbol, side=self.side, size=self.size, avgPrice=self.average,
                        leverage=self.leverage, liqPrice="", positionIdx=0, positionStatus="Normal",
                        openOrders=self.open_orders)
        if op == "funding":
            if self.funding_error:
                raise ValueError("funding unavailable")
            return {"events": []}
        if op == "margin":
            return dict(availableUsd=self.available)
        row = self.book()["orders"][-1]
        self.assertEqual(row["status"], "Pending")
        self.assertEqual(row["reduceOnly"], fields["reduceOnly"])
        self.assertEqual(row["orderLinkId"], fields["orderLinkId"])
        if op == "create":
            self.creates.append(fields)
            self.assertEqual(fields["confirm"], "SUBMIT_" + network.upper())
            if self.refused:
                raise ledger.Refused("mock refusal")
            if self.uncertain:
                raise TimeoutError("test timeout")
            return dict(orderId="123", orderLinkId=row["orderLinkId"])
        self.assertEqual(op, "status")
        filled = Decimal(row["qty"]) / (2 if self.partial else 1)
        if row["reduceOnly"]:
            self.size = str(Decimal(self.size) - filled)
            if Decimal(self.size) == 0:
                self.side, self.average = "", ""
        else:
            self.size, self.side, self.average = str(filled), row["side"], row["price"]
        return dict(orderType="Limit", timeInForce="IOC", orderId="123", positionIdx=0,
                    reduceOnly=row["reduceOnly"] != self.wrong_reduce, symbol=self.symbol, side=row["side"],
                    orderStatus="Cancelled" if self.partial else "Filled", orderLinkId=row["orderLinkId"],
                    price=row["price"], qty=row["qty"], cumExecQty=str(filled),
                    cumExecValue=str(filled * Decimal(row["price"])), cumFeeDetail={"USDT": "0.01"},
                    updatedTime=str(int(self.now.timestamp() * 1000)))

    def test_init_isolated_and_spot_cannot_authorize_perps(self):
        for market in ("crypto-perp", "stock-perp", "tradfi-perp"):
            self.assertFalse((self.root / market).exists())
        self.assertEqual(self.cfg["market"], "linear")
        self.assertFalse(self.cfg["enabled"])
        self.assertEqual(self.cfg["leverage"], 1)
        self.assertEqual(self.cfg["network"], "demo")
        with self.assertRaises(ValueError):
            app.load_rules(self.state / "risk_rules.json", "spot")
        self.configure(max_order_usdt=55)
        app.init_legacy()
        self.assertEqual(self.read("auto.json")["max_order_usdt"], 55)
        self.assertNotEqual(ledger.link_id("x", "2026-12-01", "ETHUSDT", "spot"),
                            ledger.link_id("x", "2026-12-01", "ETHUSDT", "linear"))

    def test_linear_watchlist_keeps_explicit_allowlist_separate(self):
        self.assertEqual(self.cfg["symbols"], [self.symbol])
        symbols = [self.symbol, "ETHUSDT", "AMDSTOCKUSDT", "CLUSDT", "XAGUSDT", "XAUUSDT"]
        self.set_watchlist(symbols)
        cfg = auto_trade.settings(self.state, self.market_name)
        self.assertEqual(cfg["symbols"], [self.symbol])
        self.invoke()
        self.assertEqual([call.args[1] for call in self.quote.call_args_list], [self.symbol])
        self.assertIn("USDT 永续 1倍 限价 IOC", self.output.getvalue())
        self.quote.reset_mock()
        app.run_perp_phase("paper", self.market_name)
        self.assertEqual({call.args[1] for call in self.quote.call_args_list}, set(symbols))
        self.configure(symbols=["XAUUSDT"])
        self.quote.reset_mock()
        self.invoke()
        self.assertEqual([call.args[1] for call in self.quote.call_args_list], ["XAUUSDT"])
        self.private.assert_not_called()

    def test_empty_auto_list_follows_mixed_linear_watchlist_changes(self):
        self.configure(enabled=True, symbols=[])
        for symbols in (["ETHUSDT", "BTCUSDT", "BNBUSDT", self.symbol],
                        [self.symbol, "ETHUSDT", "AMDSTOCKUSDT", "CLUSDT", "XAGUSDT", "XAUUSDT"]):
            self.set_watchlist(symbols)
            cfg = auto_trade.settings(self.state, self.market_name)
            self.assertEqual(cfg["symbols"], symbols)
            self.assertTrue(cfg["inherit_symbols"])
            self.quote.reset_mock()
            self.invoke()
            self.assertCountEqual([call.args[1] for call in self.quote.call_args_list], symbols)
            self.assertEqual(self.read("auto.json")["symbols"], [])
        self.private.assert_not_called()

    def test_empty_auto_list_requires_valid_same_market_watchlist(self):
        self.configure(enabled=True, symbols=[])
        path = self.state / "risk_rules.json"
        rules = self.read("risk_rules.json")
        for symbols in ([], None, ["ANTUSDT", "ANTUSDT"], ["bad"]):
            rules["universe"]["symbols"] = symbols
            path.write_text(json.dumps(rules), encoding="utf-8")
            with self.subTest(symbols=symbols), self.assertRaises(ValueError):
                self.invoke("--submit", "demo")
        path.write_bytes((self.root / "risk_rules.json").read_bytes())
        with self.assertRaises(ValueError):
            self.invoke("--submit", "demo")
        self.private.assert_not_called()
        self.history.assert_not_called()

    def test_inherited_allowlist_allows_mock_submission_but_keeps_caps(self):
        self.configure(enabled=True, symbols=[], max_order_usdt=20)
        self.invoke("--submit", "demo")
        self.assertEqual(len(self.creates), 1)
        self.assertEqual(self.creates[0]["symbol"], self.symbol)
        self.assertLessEqual(Decimal(self.creates[0]["qty"]) * Decimal(self.creates[0]["price"]), 20)
        self.assertEqual(self.read("auto.json")["symbols"], [])

    def test_linear_watchlist_command_offline(self):
        self.set_watchlist(["ETHUSDT", "ANTUSDT", "XAUUSDT"])
        with patch.object(app.sys, "argv", ["friestrader.py", "watchlist", "--market", "linear"]):
            self.assertEqual(app.main(), 0)
        self.assertIn("自选（3） ETHUSDT ANTUSDT XAUUSDT", self.output.getvalue())
        self.assertIn("自动交易白名单（1，指定标的） ANTUSDT", self.output.getvalue())
        self.configure(symbols=[])
        app.show_watchlist("linear")
        self.assertIn("自动交易白名单（3，全部自选） ETHUSDT ANTUSDT XAUUSDT", self.output.getvalue())
        self.private.assert_not_called()
        self.history.assert_not_called()
        self.quote.assert_not_called()

    def test_removed_perpetual_market_names_are_rejected(self):
        parser = app.command_parser()
        for market in ("crypto-perp", "tradfi-perp", "stock-perp"):
            for command in ("watchlist", "quote", "paper", "a", "b", "backtest", "auto"):
                with self.subTest(market=market, command=command), redirect_stderr(StringIO()):
                    with self.assertRaises(SystemExit) as err:
                        extra = ["--symbols", "ETHUSDT"] if command == "quote" else []
                        parser.parse_args([command, "--market", market, *extra])
                    self.assertEqual(err.exception.code, 2)

    def test_market_and_allowlist_change_blocks_submit_before_post(self):
        self.configure(enabled=True, symbols=[])
        def change(*args, **kwargs):
            rules = self.read("risk_rules.json")
            rules["universe"]["symbols"] = ["XAUUSDT"]
            (self.state / "risk_rules.json").write_text(json.dumps(rules), encoding="utf-8")
            return self.tick
        with patch.object(markets, "ticker", side_effect=change), self.assertRaisesRegex(ValueError, "配置已变更"):
            self.invoke("--submit", "demo")
        self.assertFalse(self.creates)

    def test_explicit_network_and_stop_before_private_requests(self):
        with self.assertRaisesRegex(ValueError, "未启用下单"):
            self.invoke("--submit", "demo")
        self.configure(enabled=True)
        with self.assertRaisesRegex(ValueError, "网络不匹配"):
            self.invoke("--submit", "mainnet")
        (self.root / "AUTO_STOP").touch()
        with self.assertRaisesRegex(ValueError, "AUTO_STOP"):
            self.invoke("--submit", "demo")
        self.configure(leverage=True)
        with self.assertRaisesRegex(ValueError, "杠杆"):
            self.invoke("--submit", "demo")
        self.private.assert_not_called()

    def test_public_preview_does_not_open_private_gateway(self):
        self.configure(enabled=True)
        for fraction, qty in ((0.05, "0.500"), (0.06, "0.600")):
            with self.subTest(fraction=fraction), patch.object(perp_trade, "MARGIN_FRACTION", fraction):
                self.invoke()
                self.assertIn(f"开多 {qty} @ 100", self.output.getvalue())
        self.assertEqual(self.history.call_args.kwargs["network"], "demo")
        self.assertEqual(self.quote.call_args.kwargs["network"], "demo")
        self.assertFalse((self.state / "auto-demo.json").exists())
        self.private.assert_not_called()

    def test_unavailable_book_funding_spread_basis_and_minimum_block_entries(self):
        for edits in ({"bid1Price": ""}, {"ask1Price": "101"}, {"indexPrice": "120"},
                      {"fundingRate": "0.0031"}, {"fundingRate": "NaN"}):
            with self.subTest(edits=edits), patch.dict(self.tick, edits):
                self.invoke()
        self.configure(max_order_usdt=4)
        self.invoke()
        self.assertNotIn("开多", self.output.getvalue())
        self.assertIn("买卖盘不全，跳过", self.output.getvalue())
        self.assertIn("低于最低下单要求", self.output.getvalue())
        self.private.assert_not_called()

    @patch.object(perp_trade, "MARGIN_FRACTION", 0.06)
    def test_long_entry_partial_reduce_and_no_flip(self):
        self.configure(enabled=True)
        self.invoke("--submit", "demo")
        self.invoke("--submit", "demo")
        self.assertEqual(len(self.creates), 1)
        self.assertEqual(self.creates[0]["side"], "Buy")
        self.assertFalse(self.creates[0]["reduceOnly"])
        self.assertEqual(self.size, "0.600")
        self.now += timedelta(days=1)
        self.trend, self.partial = -1, True
        self.invoke("--submit", "demo")
        self.assertTrue(self.creates[1]["reduceOnly"])
        self.assertEqual(self.creates[1]["side"], "Sell")
        wallet, held, daily, _ = perp_trade.portfolio(self.book(), self.now.date())
        self.assertEqual(held[self.symbol]["quantity"], Decimal("0.300"))
        self.assertEqual(wallet, Decimal("999.977"))
        self.assertEqual(daily, Decimal("-0.013"))
        self.assertIn("仍有未平仓数量", self.output.getvalue())
        self.assertEqual(len(self.creates), 2)

    def test_crypto_short_mainnet_and_stop_loss_reduce_only_with_funding_outage(self):
        self.select("ETHUSDT")
        self.configure(enabled=True, network="mainnet", leverage=2)
        self.trend, self.leverage = -1, "2"
        self.invoke("--submit", "mainnet")
        self.assertEqual(self.creates[0]["side"], "Sell")
        self.assertEqual(Decimal(self.creates[0]["qty"]), 1)
        self.assertEqual(self.history.call_args.kwargs["network"], "mainnet")
        self.assertEqual(self.quote.call_args.kwargs["network"], "mainnet")
        self.now += timedelta(days=1)
        self.funding_error = True
        self.tick.update(markPrice="108", bid1Price="107.99", ask1Price="108", indexPrice="108")
        self.invoke("--submit", "mainnet")
        self.assertTrue(self.creates[1]["reduceOnly"])
        self.assertEqual(self.creates[1]["side"], "Buy")
        self.assertEqual(self.book()["orders"][-1]["reason"], "stop_loss")
        self.assertGreater(Decimal(self.size), 0)
        self.assertIn("无法全部平仓", self.output.getvalue())

    @patch.object(perp_trade, "MARGIN_FRACTION", 0.06)
    def test_manual_position_leverage_orders_and_margin_block(self):
        self.configure(enabled=True)
        for name, value in (("size", "1"), ("leverage", "2"), ("open_orders", True), ("available", "60")):
            with self.subTest(name=name), patch.object(self, name, value), self.assertRaises(ValueError):
                self.invoke("--submit", "demo")
        self.assertFalse(self.creates)

    def test_stop_or_quote_change_during_final_review_never_sends(self):
        self.configure(enabled=True)

        def stop(*args, **kwargs):
            (self.root / "AUTO_STOP").touch()
            return self.tick

        with patch.object(markets, "ticker", side_effect=stop), self.assertRaisesRegex(ValueError, "AUTO_STOP"):
            self.invoke("--submit", "demo")
        (self.root / "AUTO_STOP").unlink()
        with patch.object(markets, "ticker", return_value=dict(self.tick, ask1Price="100.01")):
            self.invoke("--submit", "demo")
        self.assertFalse(self.creates)
        self.assertIn("最新报价超出 IOC 限价", self.output.getvalue())

    def test_bad_book_in_final_review_is_localized_and_stops_submission(self):
        self.configure(enabled=True)
        with patch.object(markets, "ticker", return_value=dict(self.tick, ask1Price="")):
            with self.assertRaisesRegex(ValueError, "ANTUSDT 买卖盘不全.*已停止后续下单"):
                self.invoke("--submit", "demo")
        self.assertFalse(self.creates)

    def test_unheld_short_history_does_not_block_existing_holding(self):
        history = self.bars([self.symbol], None, (self.now.date() - timedelta(days=1)).isoformat(),
                            market=self.market_name, network="demo")
        def available(symbols, *args, **kwargs):
            if symbols == ["NEWUSDT"]:
                raise perp_trade.InsufficientHistory("recent listing")
            return history
        self.history.side_effect = available
        data = perp_trade.snapshots(self.market_name, [self.symbol, "NEWUSDT"], self.now.date(),
                                    network="demo", held={self.symbol: {}})
        self.assertEqual(list(data), [self.symbol])
        self.history.side_effect = perp_trade.InsufficientHistory("held contract missing")
        with self.assertRaisesRegex(ValueError, "held contract"):
            perp_trade.snapshots(self.market_name, [self.symbol], self.now.date(), held={self.symbol: {}})

    def test_skip_only_unheld_missing_data_and_never_misclassified_assets(self):
        def missing(symbols, *args, **kwargs):
            if symbols == ["AMZNUSDT"]:
                raise perp_trade.MissingMarketData("AMZNUSDT missing")
            return self.bars(symbols, *args, **kwargs)
        self.history.side_effect = missing
        symbols = ["AMZNUSDT", self.symbol]
        self.assertEqual(list(perp_trade.snapshots(self.market_name, symbols, self.now.date(), held={})),
                         [self.symbol])
        with self.assertRaisesRegex(ValueError, "AMZNUSDT missing"):
            perp_trade.snapshots(self.market_name, symbols, self.now.date(), held={"AMZNUSDT": {}})
        self.quote.side_effect = ValueError("wrong market")
        with self.assertRaisesRegex(ValueError, "wrong market"):
            perp_trade.snapshots(self.market_name, symbols, self.now.date(), held={})

    def test_demo_repeat_rechecks_flat_day_without_duplicating_entry(self):
        self.configure(enabled=True)
        self.trend = 0
        self.demo_cycle()
        self.assertEqual(self.book()["last_cycle"], self.now.date().isoformat())
        self.assertFalse(self.creates)

        self.now += timedelta(minutes=5)
        self.trend = 1
        self.quote.reset_mock()
        self.demo_cycle(repeat=False)
        self.quote.assert_not_called()
        self.assertFalse(self.creates)

        self.demo_cycle()
        self.assertEqual(len(self.creates), 1)
        self.assertFalse(self.creates[0]["reduceOnly"])
        self.assertEqual(self.book()["orders"][0]["status"], "Filled")
        self.now += timedelta(minutes=5)
        self.quote.reset_mock()
        self.demo_cycle()
        self.quote.assert_called_once()
        self.assertEqual(len(self.creates), 1)
        self.assertEqual(len(self.book()["orders"]), 1)

    def test_demo_repeat_allows_one_intraday_stop_then_reentry_next_utc_day(self):
        self.now = self.now.replace(hour=23, minute=46)
        day = self.now.date().isoformat()
        initial_tick = self.tick.copy()
        self.open_demo_long_before_stop()
        self.next_demo_cycle()
        self.assertEqual(len(self.creates), 2)
        entry, close = self.creates
        self.assertTrue(close["reduceOnly"])
        self.assertEqual(close["side"], "Sell")
        self.assertEqual(Decimal(self.size), 0)
        book = self.book()
        self.assertEqual(book["orders"][1]["reason"], "stop_loss")
        exit_id = ledger.link_id(book["keyId"], day, self.symbol, "linear", intraday_exit=True)
        self.assertNotEqual(exit_id, entry["orderLinkId"])
        self.assertEqual(close["orderLinkId"], exit_id)
        self.assertEqual(book["orders"][1]["orderLinkId"], exit_id)

        self.tick.update(initial_tick)
        self.next_demo_cycle()  # 23:56 UTC, flat and eligible except for the same-day guard
        self.assertEqual(len(self.creates), 2)
        self.next_demo_cycle()  # 00:01 UTC
        self.assertEqual(len(self.creates), 3)
        self.assertFalse(self.creates[2]["reduceOnly"])
        self.assertEqual(self.book()["orders"][2]["date"], self.now.date().isoformat())

    def test_demo_repeat_partial_entry_and_partial_stop_never_send_a_third_order(self):
        self.partial = True
        self.open_demo_long_before_stop()
        filled = Decimal(self.book()["orders"][0]["filled"])
        self.assertLess(filled, Decimal(self.creates[0]["qty"]))
        self.next_demo_cycle()
        self.assertEqual(len(self.creates), 2)
        close = self.creates[1]
        self.assertTrue(close["reduceOnly"])
        self.assertEqual(close["side"], "Sell")
        self.assertEqual(Decimal(close["qty"]), filled)
        remaining = Decimal(self.size)
        self.assertTrue(0 < remaining < filled)
        self.partial = False
        self.next_demo_cycle()
        self.assertEqual(len(self.creates), 2)
        self.assertEqual(Decimal(self.size), remaining)

    def test_demo_intraday_stop_respects_daily_order_count(self):
        self.open_demo_long_before_stop(max_orders_per_day=1)
        self.next_demo_cycle()
        self.assertEqual(len(self.creates), 1)
        self.assertIn("已达到每日订单数量上限", self.output.getvalue())

    def test_demo_intraday_stop_respects_daily_notional(self):
        self.open_demo_long_before_stop(max_order_usdt=40, max_daily_usdt=40)
        self.next_demo_cycle()
        self.assertEqual(len(self.creates), 1)
        self.assertIn("超出单笔或每日 USDT 限额", self.output.getvalue())

    def test_demo_repeat_refused_intraday_stop_is_not_resubmitted(self):
        self.open_demo_long_before_stop()
        self.refused = True
        with self.assertRaises(ledger.Refused):
            self.next_demo_cycle()
        self.assertEqual(self.book()["orders"][1]["status"], "Rejected")
        self.refused = False
        self.next_demo_cycle()
        self.assertEqual(len(self.creates), 2)
        self.assertGreater(Decimal(self.size), 0)

    def test_demo_repeat_unknown_intraday_stop_reconciles_without_resubmitting(self):
        self.open_demo_long_before_stop()
        self.uncertain = True
        with self.assertRaisesRegex(ValueError, "提交结果未知"):
            self.next_demo_cycle()
        self.assertEqual(self.book()["orders"][1]["status"], "Pending")
        self.uncertain = False
        self.next_demo_cycle()
        self.assertEqual(self.book()["orders"][1]["status"], "Filled")
        self.assertEqual(Decimal(self.size), 0)
        self.assertEqual(len(self.creates), 2)

    def test_demo_repeat_rejects_future_cycle_before_quotes(self):
        self.configure(enabled=True)
        self.trend = 0
        self.demo_cycle()
        self.now -= timedelta(days=1)
        self.quote.reset_mock()
        with self.assertRaisesRegex(ValueError, "账本日期晚于今天"):
            self.demo_cycle()
        self.quote.assert_not_called()
        self.assertFalse(self.creates)

    def test_demo_repeat_refusal_consumes_attempt_until_next_utc_day(self):
        self.configure(enabled=True)
        self.refused = True
        with self.assertRaises(ledger.Refused):
            self.demo_cycle()
        self.assertEqual(self.book()["orders"][0]["status"], "Rejected")
        self.refused = False
        self.now += timedelta(minutes=5)
        self.quote.reset_mock()
        self.demo_cycle()
        self.quote.assert_called_once()
        self.assertEqual(len(self.creates), 1)
        self.now += timedelta(days=1)
        self.demo_cycle()
        self.assertEqual(len(self.creates), 2)
        self.assertNotEqual(self.creates[0]["orderLinkId"], self.creates[1]["orderLinkId"])

    def test_demo_repeat_reconciles_unknown_order_before_rechecking(self):
        self.configure(enabled=True)
        self.uncertain = True
        with self.assertRaisesRegex(ValueError, "提交结果未知"):
            self.demo_cycle()
        self.assertEqual(self.book()["orders"][0]["status"], "Pending")
        self.uncertain = False
        self.wrong_reduce = True
        self.now += timedelta(minutes=5)
        self.quote.reset_mock()
        with self.assertRaisesRegex(ValueError, "尚未确认"):
            self.demo_cycle()
        self.quote.assert_not_called()
        self.assertEqual(self.book()["orders"][0]["status"], "Pending")
        self.wrong_reduce = False
        self.now += timedelta(minutes=5)
        self.demo_cycle()
        self.quote.assert_called_once()
        self.assertEqual(self.book()["orders"][0]["status"], "Filled")
        self.assertEqual(len(self.creates), 1)

    def test_continuous_rebuilds_after_filled_order_crosses_utc_midnight(self):
        self.configure(enabled=True)
        start = self.now = self.now.replace(hour=23, minute=59, second=58)

        def exchange(network, op, **fields):
            if op == "status":
                self.now += timedelta(seconds=3)
            return self.exchange(network, op, **fields)

        def wait(seconds):
            self.assertFalse((self.root / "running.lock").exists())
            self.now += timedelta(seconds=seconds)
            if self.now > start + timedelta(minutes=5):
                (self.root / "AUTO_STOP").touch()

        self.private.side_effect = exchange
        with patch.object(auto_trade.time, "monotonic", side_effect=lambda: (self.now - start).total_seconds()), \
                patch.object(auto_trade.time, "sleep", side_effect=wait):
            self.invoke("--submit", "demo", "--continuous")
        self.assertEqual(len(self.creates), 1)
        self.assertEqual(self.history.call_count, 2)
        entry, = self.book()["orders"]
        self.assertEqual(entry["date"], start.date().isoformat())
        self.assertEqual(entry["fill_date"], self.now.date().isoformat())
        self.assertEqual(self.book()["last_cycle"], entry["fill_date"])
        self.assertIn("UTC 日期已变更", self.output.getvalue())

    def test_continuous_funding_refresh_across_midnight_discards_old_cycle(self):
        self.configure(enabled=True)
        self.demo_cycle()
        self.now = self.now.replace(hour=23, minute=59, second=58)
        refresh = perp_trade.sync_funding

        def rollover(path, book):
            self.now += timedelta(seconds=3)
            refresh(path, book)

        with patch.object(perp_trade, "sync_funding", side_effect=rollover), \
                self.assertRaises(auto_trade.ExpiredCycle):
            self.demo_cycle()
        self.next_demo_cycle()
        self.assertEqual(len(self.creates), 1)
        self.assertEqual(self.book()["last_cycle"], self.now.date().isoformat())

    def test_continuous_skips_unavailable_position_read_then_checks_again(self):
        self.configure(enabled=True)
        start = self.now

        def exchange(network, op, **fields):
            if op == "position" and self.now == start:
                raise ledger.ReadUnavailable("模拟盘账户暂时无法读取。")
            return self.exchange(network, op, **fields)

        def wait(seconds):
            self.now += timedelta(seconds=seconds)
            if self.now > start + timedelta(minutes=5):
                (self.root / "AUTO_STOP").touch()

        self.private.side_effect = exchange
        with patch.object(auto_trade.time, "monotonic", side_effect=lambda: (self.now - start).total_seconds()), \
                patch.object(auto_trade.time, "sleep", side_effect=wait):
            self.invoke("--submit", "demo", "--continuous")
        self.assertEqual(len(self.creates), 1)
        self.assertEqual(self.history.call_count, 2)
        self.assertIn("下轮重新检查", self.output.getvalue())
        self.assertEqual(self.book()["orders"][0]["fill_time_ms"], int((start.timestamp() + 300) * 1000))

    def test_continuous_order_timeout_requires_reconciliation_before_next_check(self):
        self.configure(enabled=True)
        self.uncertain = True
        with patch.object(auto_trade.time, "sleep", side_effect=AssertionError("cannot retry POST")), \
                self.assertRaisesRegex(ValueError, "提交结果未知"):
            self.invoke("--submit", "demo", "--continuous")
        self.assertEqual(len(self.creates), 1)
        self.assertEqual(self.book()["orders"][0]["status"], "Pending")
        self.assertFalse((self.root / "running.lock").exists())

    def test_daily_runner_sleeps_without_lock_and_exits_on_global_stop(self):
        self.configure(enabled=True)

        def stop(_seconds):
            self.assertFalse((self.root / "running.lock").exists())
            (self.root / "AUTO_STOP").touch()

        with patch.object(auto_trade.time, "sleep", side_effect=stop) as sleep:
            self.invoke("--submit", "demo", "--daily")
        sleep.assert_called_once()
        self.assertIn("00:03:00", self.output.getvalue())
        self.assertEqual(len(self.creates), 1)

    def test_timeout_sync_does_not_resubmit_and_checks_reduce_only(self):
        self.configure(enabled=True)
        self.uncertain = True
        with self.assertRaisesRegex(ValueError, "auto --market linear --sync demo"):
            self.invoke("--submit", "demo")
        self.assertEqual(self.book()["orders"][0]["status"], "Pending")
        self.configure(enabled=False)
        self.wrong_reduce = True
        with self.assertRaisesRegex(ValueError, "订单查询结果与账本不符"):
            self.invoke("--sync", "demo")
        self.wrong_reduce = False
        self.invoke("--sync", "demo")
        self.assertEqual(self.book()["orders"][0]["status"], "Filled")
        self.assertEqual(len(self.creates), 1)
        with self.assertRaisesRegex(ValueError, "账本"):
            ledger.load_book(self.state / "auto-demo.json", "demo", market="spot")

    def test_research_and_paper_never_submit_or_mix_markets(self):
        with patch.object(app, "codex_json", return_value={self.symbol: "示例复核"}) as codex:
            app.run_perp_phase("paper", self.market_name)
            codex.assert_not_called()
            with self.assertRaisesRegex(ValueError, "friestrader.py a --market linear"):
                app.run_perp_phase("b", self.market_name)
            app.run_perp_phase("a", self.market_name)
            app.run_perp_phase("b", self.market_name)
            self.assertEqual(codex.call_count, 2)
        record = self.read("trade_log.jsonl")
        self.assertFalse(record["placed"])
        self.assertFalse(record["preview"]["reduceOnly"])
        self.assertEqual(record["market"], self.market_name)
        recap = (self.state / "trade_log_recent.md").read_text(encoding="utf-8")
        self.assertIn("USDT 永续 · 模拟复核", recap)
        self.assertIn(f"{self.symbol} · 看多 · 顺势开仓", recap)
        self.assertNotIn("\x1b", recap)
        self.assertEqual((record["direction"], record["reason"]), ("long", "trend"))
        self.assertFalse((self.root / "trade_log.jsonl").exists())
        self.assertEqual(self.history.call_args.kwargs["network"], "mainnet")
        self.assertEqual({c.kwargs["network"] for c in self.quote.call_args_list}, {"mainnet"})
        self.private.assert_not_called()


if __name__ == "__main__":
    unittest.main()
