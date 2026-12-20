"""CLI-level order automation tests with synthetic candles and a fake exchange."""
from contextlib import ExitStack, redirect_stdout
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from io import StringIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import friestrader as app
from scripts import auto_trade as auto, live_ledger as ledger


class AutoTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.state = Path(stack.enter_context(tempfile.TemporaryDirectory())) / "state"
        stack.enter_context(patch.object(app, "STATE", self.state))
        stack.enter_context(patch.object(app, "ENV_FILE", self.state.parent / ".env"))
        stack.enter_context(patch.object(app.us_close, "for_trading", return_value=None))
        self.output = stack.enter_context(redirect_stdout(StringIO()))
        stack.enter_context(patch("subprocess.run", side_effect=AssertionError("Unexpected process")))
        stack.enter_context(patch("scripts.market_data.urlopen", side_effect=AssertionError("Unexpected HTTP")))
        self.gateway = stack.enter_context(patch.object(ledger, "gateway", side_effect=self.exchange))
        self.load = stack.enter_context(patch.object(auto, "load_bars", side_effect=self.history))
        self.market = stack.enter_context(patch.object(auto, "public_get", side_effect=self.market_item))
        self.now = datetime(2025, 3, 5, 0, 1, tzinfo=timezone.utc)
        stack.enter_context(patch.object(auto, "utcnow", side_effect=lambda: self.now))
        self.sleep = stack.enter_context(patch.object(auto.time, "sleep"))
        self.bid, self.ask = "99.99", "100.00"
        self.creates = []
        self.statuses = []
        app.init_legacy()
        self.path = self.state / "auto-demo.json"
        self.cfg_path = self.state / "auto.json"
        self.cfg = json.loads(self.cfg_path.read_text(encoding="utf-8"))
        self.configure(symbols=["BTCUSDT"])

    def configure(self, **fields):
        self.cfg.update(fields)
        self.cfg_path.write_text(json.dumps(self.cfg), encoding="utf-8")

    def history(self, symbols, start, end, *, network):
        self.assertEqual(network, self.cfg["network"])
        self.assertEqual(end, (self.now.date() - timedelta(days=1)).isoformat())
        rows = [dict(date=(self.now.date() - timedelta(days=364-i)).isoformat(),
                     open=99, close=100 if i > 320 else 85, high=101, low=80,
                     turnover=2_000_000, volume=20_000) for i in range(364)]
        return {s: rows for s in symbols}

    def market_item(self, path, params, *, network):
        self.assertEqual(network, self.cfg["network"])
        self.assertEqual(params["category"], "spot")
        item = dict(symbol=params["symbol"])
        if path.endswith("tickers"):
            item.update(bid1Price=self.bid, ask1Price=self.ask)
        else:
            self.assertEqual(path, "/v5/market/instruments-info")
            item.update(status="Trading", quoteCoin="USDT", baseCoin=params["symbol"][:-4],
                        priceFilter={"tickSize": "0.01"},
                        lotSizeFilter={"basePrecision": "0.0001", "quotePrecision": "0.0001",
                                       "minOrderAmt": "5", "maxLimitOrderQty": "3"})
        return dict(category="spot", list=[item])

    def exchange(self, network, op, **fields):
        self.assertEqual(network, self.cfg["network"])
        if op == "identity":
            return dict(keyId="a" * 64)
        self.assertEqual(fields["keyId"], "a" * 64)
        if op == "quota":
            return dict(symbol=fields["symbol"], side=fields["side"], spotMaxTradeAmount="100",
                        walletBalance="10", locked="0", spotBorrow="0", borrowAmount="0")
        if op == "create":
            self.assertEqual(fields["confirm"], "SUBMIT_" + network.upper())
            self.assertEqual(self.book()["orders"][-1]["status"], "Pending")
            self.creates.append(fields)
            return dict(orderId="1122", orderLinkId=fields["orderLinkId"])
        self.assertEqual(op, "status")
        if self.statuses:
            return self.statuses.pop(0)
        row = self.book()["orders"][-1]
        return dict(orderType="Limit", isLeverage="0", timeInForce="IOC", orderId="1122",
                    orderLinkId=fields["orderLinkId"], symbol=fields["symbol"], side=fields["side"],
                    orderStatus="Filled", qty=row["qty"], price=row["price"], cumExecQty=row["qty"],
                    cumExecValue=format(Decimal(row["qty"]) * Decimal(row["price"]), "f"),
                    cumFeeDetail={"USDT": "0.004"}, updatedTime=str(int(self.now.timestamp() * 1000)))

    def book(self):
        return json.loads(self.path.read_text(encoding="utf-8"))

    def invoke(self, *args):
        auto.run(app.command_parser().parse_args(["auto", *args]), self.state, app.load_rules, app.run_lock)

    def test_default_preview_ignores_paper_and_model_and_never_opens_gateway(self):
        for name in ("paper_account.json", "trade_log.jsonl", "pending_proposals.jsonl"):
            (self.state / name).write_text("invalid", encoding="utf-8")
        self.invoke()
        self.configure(enabled=True)
        self.invoke()
        self.gateway.assert_not_called()
        self.assertFalse(self.path.exists())
        self.assertIn("BTCUSDT 买入 0.0600", self.output.getvalue())

    def test_explicit_opt_in_locks_and_exact_flags(self):
        with self.assertRaisesRegex(ValueError, "未启用下单"):
            self.invoke("--submit", "demo")
        self.configure(enabled=True)
        with self.assertRaisesRegex(ValueError, "网络不匹配"):
            self.invoke("--submit", "mainnet")
        with self.assertRaisesRegex(ValueError, "--daily"):
            self.invoke("--daily")
        with app.run_lock(), self.assertRaisesRegex(ValueError, "running.lock"):
            self.invoke("--submit", "demo")
        (self.state / "AUTO_STOP").touch()
        with self.assertRaisesRegex(ValueError, "AUTO_STOP"):
            self.invoke("--submit", "demo")
        self.gateway.assert_not_called()
        self.load.assert_not_called()

    def test_round_trip_and_repeat_day_never_duplicates(self):
        self.configure(enabled=True)
        self.statuses = [None, {"orderStatus": "New"}]
        self.invoke("--submit", "demo")
        self.assertEqual(self.sleep.call_count, 2)
        self.invoke("--submit", "demo")
        self.assertEqual(len(self.creates), 1)
        self.assertEqual(self.creates[0]["side"], "Buy")
        self.now += timedelta(days=1)
        self.bid, self.ask = "90.00", "90.01"
        self.invoke("--submit", "demo")
        self.assertEqual([r["side"] for r in self.creates], ["Buy", "Sell"])
        self.assertEqual(self.creates[1]["qty"], "0.0600")
        account = ledger.portfolio(self.book(), self.now.date())
        self.assertEqual(account, (Decimal("99.392"), {}, Decimal("-0.608"), Decimal("-0.608")))
        self.assertFalse((self.state / "running.lock").exists())

    def test_pending_blocks_submission_and_can_sync_when_disabled(self):
        self.configure(enabled=True)
        self.statuses = [None] * 5
        for _ in range(2):
            with self.assertRaisesRegex(ValueError, "请勿重复提交"):
                self.invoke("--submit", "demo")
        self.assertEqual(self.book()["orders"][-1]["status"], "Pending")
        self.configure(enabled=False)
        (self.state / "AUTO_STOP").touch()
        self.invoke("--sync", "demo")
        self.assertEqual(self.book()["orders"][-1]["status"], "Filled")
        self.assertEqual(len(self.creates), 1)

    def test_invalid_settings_and_allowlist_never_reach_private_api(self):
        original = self.cfg.copy()
        for bad in (dict(enabled="true"), dict(symbols=["SOLUSDT"]), dict(symbols=["BTCUSDT"]*2),
                    dict(max_spread_bps=float("nan")), dict(max_daily_usdt=101), dict(max_orders_per_day=True)):
            self.cfg = original.copy()
            self.configure(**{"enabled": True, **bad})
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.invoke("--submit", "demo")
        self.gateway.assert_not_called()

    def test_testnet_settings_are_migrated_only_explicitly_without_trading_permission(self):
        self.configure(enabled=True, network="testnet", symbols=[])
        before = self.cfg_path.read_bytes()
        with self.assertRaisesRegex(ValueError, "friestrader.py init"):
            self.invoke()
        cfg = auto.settings(self.state, migrate=True)
        self.assertEqual(cfg["network"], "demo")
        self.assertFalse(cfg["enabled"])
        self.assertTrue(cfg["inherit_symbols"])
        self.assertEqual(self.cfg_path.read_bytes(), before)
        for network in ("demo ", "TESTNET", None, True, "production"):
            self.configure(network=network)
            with self.subTest(network=network), self.assertRaisesRegex(ValueError, "网络"):
                auto.settings(self.state, migrate=True)
        self.gateway.assert_not_called()
        self.load.assert_not_called()

    def test_demo_sync_and_submit_leave_testnet_ledger_untouched(self):
        old = self.state / "auto-testnet.json"
        old.write_bytes(b"unreadable old ledger")
        with self.assertRaisesRegex(ValueError, "没有可同步"):
            self.invoke("--sync", "demo")
        self.gateway.assert_not_called()
        self.configure(enabled=True)
        self.invoke("--submit", "demo")
        self.invoke("--sync", "demo")
        self.assertEqual(self.book()["network"], "demo")
        self.assertEqual(self.creates[0]["confirm"], "SUBMIT_DEMO")
        self.assertEqual(old.read_bytes(), b"unreadable old ledger")

    def test_empty_array_follows_only_local_spot_pairs_without_writing_config(self):
        self.configure(symbols=[])
        self.invoke()
        self.assertEqual([call.args[0] for call in self.load.call_args_list], [["BTCUSDT"], ["ETHUSDT"]])
        path = self.state / "risk_rules.json"
        rules = app.load_rules(path)
        rules["universe"]["symbols"] = ["SOLUSDT"]
        path.write_text(json.dumps(rules), encoding="utf-8")
        self.assertEqual(auto.settings(self.state)["symbols"], ["SOLUSDT"])
        self.assertEqual(json.loads(self.cfg_path.read_text(encoding="utf-8"))["symbols"], [])
        self.gateway.assert_not_called()

    def test_invalid_or_missing_allowlist_always_blocks(self):
        self.configure(enabled=True)
        for value in (None, "", {}, False, [""]):
            self.configure(symbols=value)
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.invoke("--submit", "demo")
        del self.cfg["symbols"]
        self.configure()
        with self.assertRaises(ValueError):
            self.invoke("--submit", "demo")
        self.gateway.assert_not_called()

    def test_order_and_daily_limits(self):
        self.configure(enabled=True, max_order_usdt=5)
        self.invoke("--submit", "demo")
        self.assertFalse(self.creates)
        self.configure(symbols=["BTCUSDT", "ETHUSDT"], max_order_usdt=8, max_daily_usdt=10)
        self.now += timedelta(days=1)
        self.invoke("--submit", "demo")
        self.assertEqual(len(self.creates), 1)
        self.assertIn("超出单笔或每日 USDT 限额", self.output.getvalue())

    def test_short_history_is_skipped_only_for_an_unheld_pair(self):
        self.configure(enabled=True, symbols=["BTCUSDT", "ETHUSDT"])
        def short(symbols, *args, **kwargs):
            if symbols == ["ETHUSDT"]:
                raise auto.InsufficientHistory("too short")
            return self.history(symbols, *args, **kwargs)
        self.load.side_effect = short
        self.invoke("--submit", "demo")
        self.assertEqual([r["symbol"] for r in self.creates], ["BTCUSDT"])
        self.now += timedelta(days=1)
        self.load.side_effect = auto.InsufficientHistory("held")
        with self.assertRaisesRegex(ValueError, "held"):
            self.invoke("--submit", "demo")

    def test_fresh_quote_and_emergency_stop_before_post(self):
        self.configure(enabled=True)
        self.bid = "80"
        with self.assertRaisesRegex(ValueError, "价差过大"):
            self.invoke("--submit", "demo")
        self.bid = "99.99"
        def stop_on_quota(network, op, **fields):
            if op == "quota":
                (self.state / "AUTO_STOP").touch()
            return self.exchange(network, op, **fields)
        self.gateway.side_effect = stop_on_quota
        with self.assertRaisesRegex(ValueError, "AUTO_STOP"):
            self.invoke("--submit", "demo")
        self.assertFalse(self.creates)
        self.assertFalse(self.path.exists())

    def test_daily_loop_releases_lock_and_stops_before_next_cycle(self):
        self.configure(enabled=True)
        def stop(seconds):
            self.assertFalse((self.state / "running.lock").exists())
            (self.state / "AUTO_STOP").touch()
        self.sleep.side_effect = stop
        self.invoke("--submit", "demo", "--daily")
        self.assertEqual(len(self.creates), 1)
        self.sleep.assert_called_once()

    def test_continuous_requires_explicit_demo_submission(self):
        for flags in ((), ("--submit", "mainnet"), ("--sync", "demo"),
                      ("--check-positions", "demo"), ("--sync-leverage", "demo")):
            with self.subTest(flags=flags), self.assertRaisesRegex(ValueError, "--submit demo"):
                self.invoke("--continuous", *flags)
        self.configure(enabled=True, network="mainnet")
        with self.assertRaisesRegex(ValueError, "网络不匹配"):
            self.invoke("--continuous", "--submit", "demo")
        self.gateway.assert_not_called()
        self.load.assert_not_called()
        self.sleep.assert_not_called()

    def test_continuous_spot_polls_but_cannot_sell_until_next_utc_day(self):
        self.configure(enabled=True)
        start = self.now = self.now.replace(hour=23, minute=53)

        def advance(seconds):
            self.assertFalse((self.state / "running.lock").exists())
            self.assertLessEqual(seconds, 30)
            self.now += timedelta(seconds=seconds)
            self.bid, self.ask = "90.00", "90.01"
            if self.now > start + timedelta(minutes=10):
                (self.state / "AUTO_STOP").touch()

        self.sleep.side_effect = advance
        with patch.object(auto.time, "monotonic", side_effect=lambda: (self.now - start).total_seconds()):
            self.invoke("--continuous", "--submit", "demo")
        self.assertEqual(self.load.call_count, 3)
        self.assertEqual([r["side"] for r in self.creates], ["Buy", "Sell"])
        self.assertEqual([r["date"] for r in self.book()["orders"]], ["2025-03-05", "2025-03-06"])
        self.assertIn("今日已尝试交易该标的", self.output.getvalue())

    def test_continuous_anchors_start_times_and_skips_missed_intervals(self):
        self.configure(enabled=True)
        start, calls = self.now, []

        def work(*args, repeat):
            self.assertTrue(repeat)
            self.assertTrue((self.state / "running.lock").exists())
            calls.append((self.now - start).total_seconds())
            if len(calls) == 1:
                self.now += timedelta(seconds=17)
            elif len(calls) == 2:
                self.now += timedelta(seconds=425)
            else:
                (self.state / "AUTO_STOP").touch()

        def advance(seconds):
            self.now += timedelta(seconds=seconds)
            self.assertLessEqual(self.now, start + timedelta(minutes=16))

        self.sleep.side_effect = advance
        with patch.object(auto.time, "monotonic", side_effect=lambda: (self.now - start).total_seconds()), \
                patch.object(auto, "cycle", side_effect=work):
            self.invoke("--submit", "demo", "--continuous")
        self.assertEqual(calls, [0, 300, 900])

    def test_continuous_rechecks_settings_on_wakeup_before_trading(self):
        self.configure(enabled=True)
        start = self.now

        def advance(seconds):
            self.now += timedelta(seconds=seconds)
            self.assertLessEqual(self.now, start + timedelta(minutes=5))
            if self.now == start + timedelta(minutes=5):
                self.configure(max_orders_per_day=9)

        self.sleep.side_effect = advance
        with patch.object(auto.time, "monotonic", side_effect=lambda: (self.now - start).total_seconds()):
            self.invoke("--submit", "demo", "--continuous")
        self.load.assert_called_once()
        self.assertIn("已停止", self.output.getvalue())

    def test_continuous_only_restarts_safe_checks_and_survives_more_than_a_day(self):
        self.configure(enabled=True)
        start = self.now

        def resume(seconds):
            self.assertLessEqual(self.sleep.call_count, 2)
            self.now += timedelta(hours=25)

        self.sleep.side_effect = resume
        with patch.object(auto.time, "monotonic", side_effect=lambda: (self.now - start).total_seconds()), \
                patch.object(auto, "cycle", side_effect=[auto.MarketUnavailable("行情连接失败"),
                                                         auto.ExpiredCycle("报价过期"),
                                                         ValueError("订单未确认")]) as run:
            with self.assertRaisesRegex(ValueError, "订单未确认"):
                self.invoke("--submit", "demo", "--continuous")
        self.assertEqual(run.call_count, 3)
        self.assertEqual(self.output.getvalue().count("下轮重新检查"), 2)
        self.assertFalse((self.state / "running.lock").exists())

    def test_new_mainnet_ledger_is_separate_even_with_same_symbol(self):
        self.configure(enabled=True)
        self.invoke("--submit", "demo")
        self.path = self.state / "auto-mainnet.json"
        self.configure(network="mainnet")
        self.invoke("--submit", "mainnet")
        self.assertEqual(self.book()["network"], "mainnet")
        self.assertEqual(self.creates[-1]["confirm"], "SUBMIT_MAINNET")


if __name__ == "__main__":
    unittest.main()
