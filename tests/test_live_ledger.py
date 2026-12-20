"""Offline recovery, fill accounting and funding checks. Every gateway call is mocked."""
from contextlib import redirect_stdout
from copy import deepcopy
from datetime import date, datetime, timezone
from decimal import Decimal
from io import StringIO
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from scripts import live_ledger as ledger


NETWORK = "demo"
FINGERPRINT = "a" * 64
ALLOCATION = Decimal("1000")
MONDAY = date(2025, 1, 6)


def intent(side="Buy", day="2025-01-06", qty="2", price="100"):
    return dict(date=day, symbol="BTCUSDT", side=side, qty=qty, price=price,
                quote_step="0.01", base_step="0.0001", tiers=[] if side == "Buy" else [0.15],
                orderLinkId=ledger.link_id(FINGERPRINT, day, "BTCUSDT"))


def receipt(row):
    return {"orderId": "exchange-" + row["date"], "orderLinkId": row["orderLinkId"]}


def exchange_order(row, **overrides):
    stamp = datetime.fromisoformat(row["date"]).replace(tzinfo=timezone.utc)
    return {
        **receipt(row), "symbol": row["symbol"], "side": row["side"],
        "orderType": "Limit", "timeInForce": "IOC", "isLeverage": "0",
        "qty": row["qty"], "price": row["price"], "orderStatus": "Filled",
        "cumExecQty": row["qty"], "cumExecValue": str(Decimal(row["qty"]) * Decimal(row["price"])),
        "cumFeeDetail": {"USDT": "0"}, "updatedTime": str(int(stamp.timestamp() * 1000)),
        **overrides,
    }


class LiveLedgerTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "ledger.json"
        gateway = patch("scripts.live_ledger.gateway", autospec=True)
        self.gateway = gateway.start()
        self.addCleanup(gateway.stop)
        # Any unexpected private call fails without launching a process.
        self.gateway.side_effect = [{"keyId": FINGERPRINT}]
        self.book = ledger.load_book(self.path, NETWORK, ALLOCATION, private=True)
        self.gateway.assert_called_once_with(NETWORK, "identity")
        self.gateway.reset_mock()
        output = redirect_stdout(StringIO())
        output.__enter__()
        self.addCleanup(output.__exit__, None, None, None)

    def read(self):
        return json.loads(self.path.read_text(encoding="utf-8"))

    def operations(self):
        return [c.args[1] for c in self.gateway.call_args_list]

    def fill(self, row, **overrides):
        self.gateway.side_effect = [receipt(row), exchange_order(row, **overrides)]
        ledger.submit(self.path, self.book, row)

    def test_persists_pending_before_post_and_ack_before_lookup(self):
        row = intent()

        def inspect(network, op, **fields):
            self.assertEqual(network, NETWORK)
            self.assertEqual(fields["keyId"], FINGERPRINT)
            self.assertEqual(fields["orderLinkId"], row["orderLinkId"])
            pending, = self.read()["orders"]
            self.assertEqual(pending["status"], "Pending")
            if op == "create":
                self.assertEqual(fields["confirm"], "SUBMIT_DEMO")
                self.assertNotIn("orderId", pending)
                return receipt(row)
            self.assertEqual(op, "status")
            self.assertEqual(pending["orderId"], receipt(row)["orderId"])
            return exchange_order(row)

        self.gateway.side_effect = inspect
        ledger.submit(self.path, self.book, row)
        self.assertEqual(self.operations(), ["create", "status"])
        self.assertEqual(self.read()["orders"][0]["status"], "Filled")

    def test_unknown_submission_never_resubmitted_during_recovery(self):
        row = intent()
        self.gateway.side_effect = [
            subprocess.TimeoutExpired("synthetic-gateway", 1),
            None, exchange_order(row, orderStatus="New"), exchange_order(row),
        ]
        with self.assertRaisesRegex(ValueError, "请勿重试"):
            ledger.submit(self.path, self.book, row)
        self.assertEqual(self.read()["orders"][0]["status"], "Pending")
        for _ in range(2):
            recovered = ledger.load_book(self.path, NETWORK)
            with self.assertRaisesRegex(ValueError, "请勿重复提交"):
                ledger.sync(self.path, recovered)
            with self.assertRaisesRegex(ValueError, "订单尚未确认"):
                ledger.portfolio(recovered, MONDAY)
            self.assertEqual(self.read()["orders"][0]["status"], "Pending")

        ledger.sync(self.path, recovered)
        confirmed = self.path.read_bytes()
        restarted = ledger.load_book(self.path, NETWORK)
        ledger.sync(self.path, restarted)
        self.assertEqual(self.path.read_bytes(), confirmed)
        self.assertEqual(self.operations(), ["create", "status", "status", "status"])
        cash, holdings, daily, weekly = ledger.portfolio(restarted, MONDAY)
        self.assertEqual((cash, holdings["BTCUSDT"]["quantity"], daily, weekly), (800, 2, 0, 0))

    def test_mismatched_ack_does_not_invent_a_rejection(self):
        row = intent()
        self.gateway.side_effect = [dict(receipt(row), orderLinkId="wrong")]
        with self.assertRaisesRegex(ValueError, "提交结果未知"):
            ledger.submit(self.path, self.book, row)
        self.assertEqual(self.operations(), ["create"])
        pending, = self.read()["orders"]
        self.assertEqual(pending["status"], "Pending")
        self.assertNotIn("orderId", pending)

    def test_old_demo_order_with_no_match_stays_pending_and_recoverable(self):
        row = dict(intent(), status="Pending")
        self.book["orders"].append(row)
        ledger.save(self.path, self.book)
        before = self.path.read_bytes()
        self.gateway.side_effect = [None, exchange_order(row)]
        with patch.object(ledger, "datetime") as clock:
            clock.now.return_value = datetime(2025, 1, 14, tzinfo=timezone.utc)
            with self.assertRaisesRegex(ValueError, "7 天"):
                ledger.sync(self.path, self.book)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(row["status"], "Pending")
        ledger.sync(self.path, self.book)
        self.assertEqual(self.operations(), ["status", "status"])
        self.assertEqual(self.read()["orders"][0]["status"], "Filled")

    def test_unsupported_network_blocks_load_and_submission_before_io(self):
        for wrong in (True, None, "testnet", "DEMO"):
            with self.subTest(wrong=wrong), self.assertRaisesRegex(ValueError, "网络"):
                ledger.load_book(self.path, wrong, ALLOCATION, private=True)
            with self.subTest(wrong=wrong), self.assertRaisesRegex(ValueError, "网络"):
                ledger.submit(self.path, dict(self.book, network=wrong), intent())
        self.gateway.assert_not_called()
        self.assertFalse(self.path.exists())

    def test_explicit_refusal_and_zero_fill_cancellation_have_no_position(self):
        self.gateway.side_effect = [ledger.Refused("Bybit retCode 170131")]
        with self.assertRaises(ledger.Refused):
            ledger.submit(self.path, self.book, intent())
        self.assertEqual(self.read()["orders"][0]["status"], "Rejected")
        self.fill(intent(day="2025-01-07"), orderStatus="Cancelled", cumExecQty="0", cumExecValue="0")
        restarted = ledger.load_book(self.path, NETWORK)
        ledger.sync(self.path, restarted)
        self.assertEqual(self.operations(), ["create", "create", "status"])
        self.assertEqual(ledger.portfolio(restarted, date(2025, 1, 7)), (1000, {}, 0, 0))

    def test_terminal_lookup_must_match_original_intent_and_ack(self):
        row = intent()
        row.update(status="Pending", **receipt(row))
        original = deepcopy(row)
        for field, bad in (("orderId", "other"), ("orderLinkId", "other"), ("symbol", "ETHUSDT"),
                           ("side", "Sell"), ("orderType", "Market"), ("timeInForce", "GTC"),
                           ("isLeverage", "1"), ("price", "100.01"), ("qty", "1")):
            with self.subTest(field=field):
                self.gateway.side_effect = [exchange_order(row, **{field: bad})]
                with self.assertRaisesRegex(ValueError, "订单查询结果与账本不符"):
                    ledger.settle(self.book, row)
                self.assertEqual(row, original)

    def test_invalid_execution_or_fees_never_finalize_the_pending_row(self):
        row = dict(intent(), status="Pending")
        invalid = [
            {"cumExecQty": "3"}, {"cumExecQty": "1"}, {"cumExecValue": "0"},
            {"orderStatus": "Rejected"}, {"orderStatus": "Deactivated"},
            {"cumExecValue": "200.02"}, {"cumFeeDetail": {"OTHER": "0.1"}},
            {"cumFeeDetail": None}, {"cumFeeDetail": {}}, {"cumFeeDetail": {"BTC": "2"}},
            {"cumFeeDetail": {"USDT": "200"}}, {"cumFeeDetail": {"USDT": "-1"}},
            {"updatedTime": None}, {"updatedTime": "1500000000000"},
        ]
        for override in invalid:
            with self.subTest(override=override):
                self.gateway.side_effect = [exchange_order(row, **override)]
                with self.assertRaises(ValueError):
                    ledger.settle(self.book, row)
                self.assertEqual(row["status"], "Pending")
                self.assertNotIn("filled", row)
        sale = dict(intent("Sell"), status="Pending")
        self.gateway.side_effect = [exchange_order(sale, cumExecValue="199.98")]
        with self.assertRaisesRegex(ValueError, "超出订单限价"):
            ledger.settle(self.book, sale)

    def test_fee_currencies_partial_exit_and_realized_pnl_are_replayed_once(self):
        self.fill(intent(), cumExecValue="199.70", cumFeeDetail={"BTC": "0.002", "USDT": "0.10"})
        cash, holdings, _, _ = ledger.portfolio(self.book, MONDAY)
        self.assertEqual(cash, Decimal("800.20"))
        self.assertEqual(holdings["BTCUSDT"]["quantity"], Decimal("1.998"))
        self.assertEqual(holdings["BTCUSDT"]["average_cost"], 100)

        sale = intent("Sell", day="2025-01-07", qty="1", price="120")
        self.fill(sale, orderStatus="PartiallyFilledCanceled", cumExecQty="0.5", cumExecValue="60",
                  cumFeeDetail={"BTC": "0.001", "USDT": "0.06"})
        book = ledger.load_book(self.path, NETWORK)
        ledger.sync(self.path, book)
        cash, holdings, daily, weekly = ledger.portfolio(book, date(2025, 1, 7))
        self.assertEqual(cash, Decimal("860.14"))
        self.assertEqual(holdings["BTCUSDT"]["quantity"], Decimal("1.497"))
        self.assertEqual(holdings["BTCUSDT"]["fired"], [0.15])
        self.assertEqual((daily, weekly), (Decimal("9.84"), Decimal("9.84")))
        self.assertEqual(ledger.portfolio(book, date(2025, 1, 8))[2:], (0, Decimal("9.84")))
        self.assertEqual(ledger.portfolio(book, date(2025, 1, 13))[2:], (0, 0))
        self.assertEqual(self.operations(), ["create", "status", "create", "status"])

    def test_partial_entry_and_oversell_protection(self):
        self.fill(intent(), orderStatus="PartiallyFilledCanceled", cumExecQty="0.1",
                  cumExecValue="10", cumFeeDetail={"BTC": "0.0001"})
        cash, holdings, _, _ = ledger.portfolio(self.book, MONDAY)
        self.assertEqual(cash, 990)
        self.assertEqual(holdings["BTCUSDT"]["quantity"], Decimal("0.0999"))
        self.fill(intent("Sell", day="2025-01-07", qty="0.1"))
        with self.assertRaisesRegex(ValueError, "超过策略持仓"):
            ledger.portfolio(self.book, date(2025, 1, 7))

    def test_sell_quota_rejects_loans_locks_unknown_fields_or_other_asset(self):
        row = intent("Sell")
        good = dict(symbol="BTCUSDT", side="Sell", borrowAmount="0", spotBorrow="0",
                    walletBalance="2.1", locked="0.1")
        self.gateway.side_effect = [good]
        ledger.check_funds(self.book, row)
        for field, bad in (("borrowAmount", "0.0001"), ("spotBorrow", "0.0001"), ("spotBorrow", None),
                           ("locked", "0.10000001"), ("walletBalance", "NaN"),
                           ("symbol", "ETHUSDT"), ("side", "Buy")):
            with self.subTest(field=field):
                self.gateway.side_effect = [{**good, field: bad}]
                with self.assertRaises(ValueError):
                    ledger.check_funds(self.book, row)
        self.assertEqual(set(self.operations()), {"quota"})

    def test_buy_quota_excludes_borrowable_amount(self):
        quota = dict(symbol="BTCUSDT", side="Buy", maxTradeAmount="999999")
        self.gateway.side_effect = [dict(quota, spotMaxTradeAmount="199.9999"),
                                    dict(quota, spotMaxTradeAmount="200")]
        with self.assertRaisesRegex(ValueError, "自有 USDT 不足"):
            ledger.check_funds(self.book, intent())
        ledger.check_funds(self.book, intent())
        self.assertEqual(self.operations(), ["quota", "quota"])

    def test_ledger_is_bound_to_its_network_key_allocation_and_unique_order_ids(self):
        self.fill(intent())
        self.gateway.reset_mock()
        with self.assertRaisesRegex(ValueError, "交易账本无效"):
            ledger.load_book(self.path, "mainnet", private=True)
        with self.assertRaisesRegex(ValueError, "分配金额与现有账本不一致"):
            ledger.load_book(self.path, NETWORK, Decimal("1100"), private=True)
        self.gateway.assert_not_called()
        self.gateway.side_effect = [{"keyId": "b" * 64}]
        with self.assertRaisesRegex(ValueError, "交易密钥已变更"):
            ledger.load_book(self.path, NETWORK, private=True)
        self.gateway.assert_called_once_with(NETWORK, "identity")

        self.book["orders"].append(deepcopy(self.book["orders"][0]))
        ledger.save(self.path, self.book)
        with self.assertRaisesRegex(ValueError, "订单无效或重复"):
            ledger.load_book(self.path, NETWORK)

    def test_intraday_exit_id_requires_a_confirmed_opposite_demo_entry(self):
        day, symbol = MONDAY.isoformat(), "BTCUSDT"
        link = ledger.link_id(FINGERPRINT, day, symbol, "linear")
        close = ledger.link_id(FINGERPRINT, day, symbol, "linear", intraday_exit=True)
        entry = dict(intent(), orderLinkId=link, reduceOnly=False, status="Cancelled", filled="1", fill_date=day)
        exit_order = dict(intent("Sell", qty="1"), orderLinkId=close, reduceOnly=True,
                          reason="stop_loss", status="Pending")
        book = dict(self.book, market="linear", leverage=1, orders=[entry, exit_order])
        ledger.save(self.path, book)
        self.assertEqual(ledger.load_book(self.path, NETWORK, market="linear"), book)
        for orders in ([exit_order], [exit_order, entry], [entry, exit_order, exit_order],
                       [dict(entry, filled="0"), exit_order], [dict(entry, status="Pending"), exit_order],
                       [dict(entry, fill_date="2025-01-07"), exit_order], [entry, dict(exit_order, qty="1.01")],
                       [entry, dict(exit_order, side="Buy")], [entry, dict(exit_order, reason="trend")],
                       [entry, dict(exit_order, reduceOnly=False)], [entry, dict(exit_order, orderLinkId=link)]):
            with self.subTest(orders=orders), self.assertRaises(ValueError):
                ledger.save(self.path, dict(book, orders=orders))
                ledger.load_book(self.path, NETWORK, market="linear")
        ledger.save(self.path, dict(book, network="mainnet"))
        with self.assertRaises(ValueError):
            ledger.load_book(self.path, "mainnet", market="linear")
        self.gateway.assert_not_called()


if __name__ == "__main__":
    unittest.main()
