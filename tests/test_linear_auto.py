"""Offline checks for the shared linear budget and legacy order-book boundaries."""
from contextlib import ExitStack, redirect_stdout
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from io import StringIO
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import friestrader as app
from scripts import auto_trade, live_ledger as ledger, markets, perp_trade


class LinearAutoTest(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        stack.enter_context(patch.object(app, "STATE", self.root))
        stack.enter_context(patch.object(app.us_close, "for_trading", return_value=dict(
            day="2026-11-26", session="2026-11-25", market_risk="低", bias_scale=100,
            stocks=[dict(ticker="ANT", risk="低", bias=0)])))
        self.out = stack.enter_context(redirect_stdout(StringIO()))
        self.now = datetime(2026, 11, 26, 0, 3, tzinfo=timezone.utc)
        stack.enter_context(patch.object(auto_trade, "utcnow", side_effect=lambda: self.now))
        stack.enter_context(patch("scripts.market_data.urlopen", side_effect=AssertionError("Unexpected HTTP")))
        stack.enter_context(patch("subprocess.run", side_effect=AssertionError("Unexpected subprocess")))
        self.gateway = stack.enter_context(patch.object(ledger, "gateway", side_effect=self.exchange))
        self.tick = dict(markPrice="100", indexPrice="100", fundingRate="0", bid1Price="99.99", ask1Price="100")
        self.ticker = stack.enter_context(patch.object(markets, "ticker", return_value=self.tick))
        self.symbols = {"ANTUSDT": "stock", "ETHUSDT": "", "XAUUSDT": "commodity"}
        self.snapshots = stack.enter_context(patch.object(perp_trade, "snapshots", side_effect=self.quotes))
        self.path = self.root / "linear" / "auto-demo.json"
        self.configure()

    def configure(self, market="linear", **limits):
        state = self.root / market
        state.mkdir(exist_ok=True)
        rules, cfg = app.perp_defaults(market)
        if market == "linear":
            rules["universe"]["symbols"] = list(self.symbols)
        cfg.update(enabled=True, symbols=[], **limits)
        (state / "auto.json").write_text(json.dumps(cfg), encoding="utf-8")
        (state / "risk_rules.json").write_text(json.dumps(rules), encoding="utf-8")

    def invoke(self, market="linear", submit="demo", sync=None, daily=False):
        args = SimpleNamespace(market=market, submit=submit, sync=sync, daily=daily)
        auto_trade.run(args, self.root, app.load_rules, app.run_lock)

    def quotes(self, market, symbols, today, *, network, held):
        self.assertEqual((market, symbols, today, network, held),
                         ("linear", list(self.symbols), self.now.date(), "demo", {}))
        data = {}
        for symbol, kind in self.symbols.items():
            item = dict(symbol=symbol, baseCoin=symbol[:-4], quoteCoin="USDT", settleCoin="USDT",
                        contractType="LinearPerpetual", status="Trading", symbolType=kind,
                        marketRegion="US" if kind == "stock" else "",
                        priceFilter=dict(tickSize="0.01", minPrice="0.01", maxPrice="5000"),
                        leverageFilter=dict(minLeverage="1", maxLeverage="10", leverageStep="0.01"),
                        lotSizeFilter=dict(qtyStep="0.001", minOrderQty="0.001", maxOrderQty="10",
                                           minNotionalValue="5"))
            data[symbol] = dict(instrument=item, ticker=self.tick, direction="long", mark=Decimal(100))
        return data

    def exchange(self, network, op, **fields):
        self.assertTrue((self.root / "running.lock").is_file())
        self.assertEqual(network, "demo")
        if op == "identity":
            return {"keyId": "a" * 64}
        self.assertEqual(fields["market"], "linear")
        symbol = fields["symbol"]
        self.assertIn(symbol, self.symbols)
        if op == "position":
            if self.path.is_file():
                for order in self.read()["orders"]:
                    if order["symbol"] == symbol and order["status"] == "Filled":
                        return dict(symbol=symbol, positionIdx=0, positionStatus="Normal", side=order["side"],
                                    size=order["filled"], avgPrice=order["price"], openOrders=False, leverage="1")
            return dict(symbol=symbol, positionIdx=0, positionStatus="Normal", side="", size="0",
                        openOrders=False, leverage="1")
        if op == "margin":
            return {"availableUsd": "1000"}
        if op == "funding":
            return {"events": [dict(id=symbol, transactionTime=str(fields["startTime"]), funding="-0.1")]}
        row = self.read()["orders"][-1]
        self.assertEqual((row["symbol"], row["status"]), (symbol, "Pending"))
        self.assertEqual(row["orderLinkId"], ledger.link_id("a" * 64, row["date"], symbol, "linear"))
        if op == "create":
            return dict(orderId=symbol, orderLinkId=row["orderLinkId"])
        self.assertEqual(op, "status")
        return dict(orderId=symbol, orderStatus="Filled", orderLinkId=row["orderLinkId"], side="Buy",
                    symbol=symbol, orderType="Limit", timeInForce="IOC", reduceOnly=False, positionIdx=0,
                    price=row["price"], qty=row["qty"], cumExecQty=row["qty"],
                    cumExecValue=str(Decimal(row["qty"]) * 100), cumFeeDetail={"USDT": "0.01"},
                    updatedTime=str(int(self.now.timestamp() * 1000)))

    def read(self):
        return json.loads(self.path.read_text(encoding="utf-8"))

    def test_single_mixed_book_funding_and_daily_guard(self):
        self.invoke()
        signals = [line.split()[0] for line in self.out.getvalue().splitlines() if "| 信号" in line]
        self.assertEqual(signals, ["ETHUSDT", "ANTUSDT", "XAUUSDT"])
        self.invoke()
        self.snapshots.assert_called_once()
        self.assertEqual([c.kwargs["network"] for c in self.ticker.call_args_list], ["demo"] * len(self.symbols))
        self.now += timedelta(hours=2)
        self.invoke(submit=None, sync="demo")
        book = self.read()
        self.assertEqual(book["market"], "linear")
        self.assertEqual([r["symbol"] for r in book["orders"]], list(self.symbols))
        self.assertEqual({r["market"] for r in book["funding"]}, {"linear"})
        wallet, held, daily, weekly = perp_trade.portfolio(book, self.now.date())
        self.assertEqual(set(held), set(self.symbols))
        self.assertEqual((wallet, daily, weekly), (Decimal("999.67"), Decimal("-0.33"), Decimal("-0.33")))

    def test_invalid_submit_or_sync_network_stops_before_any_io(self):
        for network in ("testnet", "../mainnet", False, 1):
            with self.subTest(network=network), self.assertRaisesRegex(ValueError, "网络"):
                self.invoke(submit=network)
            with self.subTest(sync=network), self.assertRaisesRegex(ValueError, "网络"):
                self.invoke(submit=None, sync=network)
        self.snapshots.assert_not_called()
        self.gateway.assert_not_called()
        self.assertFalse(self.path.exists())

    def test_unconfirmed_funding_does_not_reserve_phantom_opening_slots(self):
        with patch.object(perp_trade, "sync_funding", side_effect=ValueError("资金费分页游标缺失或格式无效")), \
                patch.object(perp_trade, "prepare") as prepare, \
                self.assertRaisesRegex(ValueError, "资金费同步失败"):
            self.invoke()
        prepare.assert_not_called()
        self.assertEqual(self.out.getvalue().count("资金费同步失败，暂停开仓"), len(self.symbols))
        self.assertNotIn("持仓已达上限", self.out.getvalue())
        self.assertFalse(self.path.exists())
        self.assertTrue(all(c.args[1] in ("identity", "position") for c in self.gateway.call_args_list))

    def test_one_daily_limit_and_one_wakeup_across_assets(self):
        self.configure(max_order_usdt=20, max_daily_usdt=40)
        with patch.object(auto_trade.time, "sleep", side_effect=lambda _: (self.root / "AUTO_STOP").touch()):
            self.invoke(daily=True)
        self.assertEqual([row["symbol"] for row in self.read()["orders"]], ["ANTUSDT", "ETHUSDT"])
        self.assertIn("超出单笔或每日 USDT 限额", self.out.getvalue())
        self.assertIn("00:03:00", self.out.getvalue())

    def legacy_book(self, name):
        self.configure(name)
        path = self.root / name / self.path.name
        old = ledger.load_book(path, "demo", Decimal(1000), market=name, leverage=1)
        ledger.save(path, dict(old, keyId="a" * 64))
        return path

    def review(self, *action):
        args = app.command_parser().parse_args(["auto", "--market", "linear", *action])
        auto_trade.run(args, self.root, app.load_rules, app.run_lock)

    def test_review_is_read_only_and_sync_changes_only_unmatched_empty_contracts(self):
        lev = dict.fromkeys(self.symbols, "10")
        lev["ETHUSDT"] = "1.00"
        writes = []

        def exchange(network, op, **fields):
            if op == "identity":
                return self.exchange(network, op, **fields)
            symbol = fields["symbol"]
            if op == "position":
                return dict(self.exchange(network, op, **fields), leverage=lev[symbol])
            self.assertEqual((network, op, fields["confirm"], fields["leverage"]),
                             ("demo", "setLeverage", "SYNC_DEMO_LEVERAGE", 1))
            writes.append(symbol)
            lev[symbol] = "1"
            return dict(symbol=symbol, leverage="1", changed=True)

        self.gateway.side_effect = exchange
        with self.assertRaisesRegex(ValueError, "2 个合约杠杆"):
            self.review("--check-positions", "demo")
        self.assertIn("ANTUSDT | 空仓 | 无挂单 | 10 倍", self.out.getvalue())
        self.assertFalse(writes)
        self.review("--sync-leverage", "demo")
        self.review("--check-positions", "demo")
        self.review("--sync-leverage", "demo")
        self.assertEqual(writes, ["ANTUSDT", "XAUUSDT"])
        self.assertFalse(self.path.exists())
        self.snapshots.assert_not_called()

    def test_position_failure_blocks_whole_batch_before_leverage_changes(self):
        for issue, reason in ((dict(openOrders=True), "挂单"), (dict(side="Buy", size="1"), "持仓"),
                              (dict(positionStatus="Adl"), "仓位状态"), (dict(positionIdx=1), "单向")):
            def exchange(network, op, **fields):
                self.assertIn(op, ("identity", "position"))
                row = self.exchange(network, op, **fields)
                if op == "position":
                    row["leverage"] = "10"
                    if fields["symbol"] == "XAUUSDT":
                        row.update(issue)
                return row
            self.gateway.side_effect = exchange
            with self.subTest(issue=issue), self.assertRaisesRegex(ValueError, "XAUUSDT.*" + reason):
                self.review("--sync-leverage", "demo")
        self.assertFalse(self.path.exists())

    def test_diagnostics_never_implicitly_sync_during_submit(self):
        def exchange(network, op, **fields):
            self.assertIn(op, ("identity", "position"))
            row = self.exchange(network, op, **fields)
            if op == "position":
                row.update(leverage="10")
            return row
        self.gateway.side_effect = exchange
        with self.assertRaisesRegex(ValueError, "ANTUSDT.*账户 10 倍，配置 1 倍.*--sync-leverage demo"):
            self.invoke()
        self.gateway.side_effect = [dict(keyId="a"*64), ValueError("Invalid linear position: isReduceOnly")]
        with self.assertRaisesRegex(ValueError, "ANTUSDT.*仅允许减仓"):
            self.invoke()
        self.assertFalse(self.path.exists())

    def test_sync_rejects_live_mismatch_and_stop_before_query(self):
        self.configure(network="mainnet")
        with self.assertRaisesRegex(ValueError, "网络不匹配"):
            self.review("--sync-leverage", "demo")
        self.configure()
        (self.root / "AUTO_STOP").touch()
        with self.assertRaisesRegex(ValueError, "AUTO_STOP"):
            self.review("--sync-leverage", "demo")
        self.gateway.assert_not_called()

    def test_legacy_books_block_submission_but_allow_preview(self):
        for name in ("stock-perp", "crypto-perp"):
            path = self.legacy_book(name)
            with self.subTest(old=name), self.assertRaisesRegex(ValueError, "冲突的永续账本"):
                self.invoke()
            self.snapshots.assert_not_called()
            self.invoke(submit=None)
            self.snapshots.assert_called_once()
            self.snapshots.reset_mock()
            path.unlink()
        self.gateway.assert_not_called()
        self.assertFalse(self.path.exists())

    def test_only_linear_is_callable_and_sync_keeps_old_book_identities(self):
        self.invoke()
        self.gateway.reset_mock()
        originals = {}
        for name in ("stock-perp", "crypto-perp"):
            path = self.legacy_book(name)
            originals[path] = path.read_bytes()
            with self.subTest(new=name), self.assertRaisesRegex(ValueError, "--market linear"):
                self.invoke(name)
        self.gateway.assert_not_called()
        self.invoke(submit=None, sync="demo")
        self.assertEqual([c.args[1] for c in self.gateway.call_args_list].count("identity"), 3)
        for path, before in originals.items():
            self.assertEqual(path.read_bytes(), before)
        self.assertEqual(len(self.read()["orders"]), 3)

    def test_conflict_rechecked_after_quotes_and_scoped_to_network(self):
        self.configure("stock-perp")
        old = self.root / "stock-perp"
        (old / "auto-mainnet.json").touch()

        def insert_ledger(*args, **kwargs):
            (old / self.path.name).touch()
            return self.tick

        self.ticker.side_effect = insert_ledger
        with self.assertRaisesRegex(ValueError, "冲突的永续账本"):
            self.invoke()
        self.ticker.assert_called_once()
        self.assertFalse(self.path.exists())
        self.assertNotIn("create", [call.args[1] for call in self.gateway.call_args_list])
