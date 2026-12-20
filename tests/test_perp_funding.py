"""Offline reconciliation tests. All account queries use an in-memory gateway."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
import unittest
from unittest.mock import patch

from scripts import live_ledger as ledger
from scripts.perp_funding import refresh, totals


NOW = datetime(2025, 1, 1, 12, tzinfo=timezone.utc)  # ISO week starts in December.
TODAY = NOW.date()
SYMBOL = "ETHUSDT"


def ms(time):
    return int(time.timestamp() * 1000)


def fill(time, qty="2", side="Buy", reduce=False, symbol=SYMBOL):
    return dict(symbol=symbol, status="Filled", filled=qty, qty=qty, side=side, reduceOnly=reduce,
                fill_time_ms=ms(time), fill_date=time.astimezone(timezone.utc).date().isoformat())


def event(uid, time, value):
    return dict(id=uid, transactionTime=str(ms(time)), funding=value)


def book(*orders):
    return dict(network="demo", market="crypto-perp", keyId="b" * 64, orders=list(orders))


class FundingTests(unittest.TestCase):
    def setUp(self):
        mock = patch.object(ledger, "gateway", side_effect=self.query)
        self.gateway = mock.start()
        self.addCleanup(mock.stop)
        self.data = {}

    def query(self, network, op, *, market, keyId, symbol, startTime, endTime):
        self.assertEqual((network, op, keyId), ("demo", "funding", "b" * 64))
        self.assertIn(market, ("crypto-perp", "stock-perp", "tradfi-perp"))
        self.assertTrue(0 <= endTime - startTime < 7 * 86_400_000)
        return {"events": [e for e in self.data.get(symbol, [])
                           if startTime <= int(e["transactionTime"]) <= endTime]}

    def test_no_fill_no_query(self):
        record = book(dict(status="Rejected", qty="1", filled="0"))
        refresh(record, NOW)
        self.gateway.assert_not_called()
        self.assertEqual(totals(record, TODAY), (Decimal(0),) * 3)

    def test_invalid_network_never_queries_funding(self):
        for network in ("testnet", "BAD", True, None):
            record = dict(book(fill(NOW - timedelta(days=1))), network=network)
            with self.subTest(network=network), self.assertRaisesRegex(ValueError, "网络"):
                refresh(record, NOW)
        self.gateway.assert_not_called()

    def test_paginated_signed_totals_and_utc_iso_week(self):
        start = NOW - timedelta(days=15)
        record = book(fill(start, side="Sell"))
        self.data[SYMBOL] = [
            event("one", start, "-1.1"), event("two", start + timedelta(days=7), "0.02"),
            event("three", NOW - timedelta(days=2), "0.137"),
            event("four:0.1", NOW, "-0.000000000000000000000000000001"),
        ]
        refresh(record, NOW.astimezone(timezone(timedelta(hours=8))))
        self.assertEqual(self.gateway.call_count, 3)
        windows = [c.kwargs for c in self.gateway.call_args_list]
        self.assertEqual((windows[0]["startTime"], windows[-1]["endTime"]), (ms(start), ms(NOW)))
        for left, right in zip(windows, windows[1:]):
            self.assertEqual(left["endTime"] + 1, right["startTime"])
        self.assertEqual(totals(json.loads(json.dumps(record)), TODAY), (
            Decimal("-0.943000000000000000000000000001"), Decimal("-1e-30"),
            Decimal("0.136999999999999999999999999999")))

    def test_only_confirmed_holding_intervals_include_partial_reductions(self):
        start = NOW - timedelta(days=3)
        partial, close, reopen = (start + timedelta(hours=n) for n in (12, 24, 48))
        record = book(fill(start), fill(partial, "1", "Sell", True), fill(close, "1", "Sell", True),
                      fill(reopen, side="Sell"))
        record["market"] = "stock-perp"
        before = timedelta(milliseconds=1)
        self.data[SYMBOL] = [event(str(i), time, str(2**i)) for i, time in enumerate(
            (start - before, start, partial, close - before, close, reopen - before, reopen))]
        refresh(record, NOW)
        self.assertEqual([r["id"] for r in record["funding"]], ["1", "2", "3", "6"])
        self.assertEqual(totals(record, TODAY)[0], Decimal(78))
        self.assertEqual(self.gateway.call_count, 2)
        self.assertEqual(self.gateway.call_args.kwargs["market"], "stock-perp")

    def test_recent_closed_position_rescanned_without_double_counting(self):
        record = book(fill(NOW - timedelta(days=9)), fill(NOW, side="Sell", reduce=True))
        first = event("earlier", NOW - timedelta(days=5), "0.11")
        self.data[SYMBOL] = [first, first]
        refresh(record, NOW)
        self.gateway.reset_mock()
        late = event("late", NOW - timedelta(hours=2), "-0.01")
        self.data[SYMBOL].extend([late, late])
        refresh(record, NOW + timedelta(days=1))
        self.assertEqual(self.gateway.call_count, 1)
        self.assertGreaterEqual(self.gateway.call_args.kwargs["startTime"], ms(NOW - timedelta(days=2)))
        self.assertEqual(totals(record, TODAY + timedelta(days=1))[0], Decimal("0.10"))
        refresh(record, NOW + timedelta(days=2))
        self.assertEqual(len(record["funding"]), 2)

    def test_equities_and_commodities_share_the_legacy_tradfi_ledger_only(self):
        symbols = ("ANTUSDT", "CLUSDT", "XAGUSDT", "XAUUSDT")
        record = book(*(fill(NOW - timedelta(hours=2), symbol=s) for s in symbols))
        record["market"] = "stock-perp"
        for symbol in symbols:
            self.data[symbol] = [event(symbol, NOW, "-0.007")]
        refresh(record, NOW)
        self.assertCountEqual([(c.kwargs["market"], c.kwargs["symbol"]) for c in self.gateway.call_args_list],
                              [("stock-perp", symbol) for symbol in symbols])
        expected = (Decimal("-0.028"),) * 3
        self.assertEqual(totals(record, TODAY), expected)
        self.assertEqual(totals(dict(record, market="tradfi-perp"), TODAY), expected)
        legacy = deepcopy(record)
        for row in legacy["funding"]:
            del row["market"]
        self.assertEqual(totals(legacy, TODAY), expected)
        refresh(legacy, NOW)
        self.assertEqual(legacy, record)
        for other in ("crypto-perp", "spot"):
            with self.subTest(market=other), self.assertRaises(ValueError):
                totals(dict(record, market=other), TODAY)
        before = deepcopy(record)
        self.data["CLUSDT"][0]["market"] = "crypto-perp"
        with self.assertRaises(ValueError):
            refresh(record, NOW)
        self.assertEqual(record, before)

    def test_conflicting_duplicate_bad_response_and_partial_failure_are_atomic(self):
        record = book(fill(NOW - timedelta(days=1)), fill(NOW, symbol="BTCUSDT"))
        self.data[SYMBOL] = [event("x", NOW, "0.1")]
        refresh(record, NOW)
        before = deepcopy(record)
        for bad in (event("x", NOW, "0.2"), event("y", NOW, "NaN"), event("", NOW, "0.1"),
                    event("z", NOW + timedelta(days=1), "1"), {"id": "bad"}):
            self.gateway.side_effect = [{"events": [bad]}]
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                refresh(record, NOW)
            self.assertEqual(record, before)
        self.gateway.side_effect = [{"events": [event("new", NOW, "-1")]}, ValueError("offline")]
        with self.assertRaises(ValueError):
            refresh(record, NOW + timedelta(minutes=1))
        self.assertEqual(record, before)

    def test_invalid_or_undated_fills_and_corrupt_cache_fail_closed(self):
        for order in (dict(fill(NOW), status="Pending"), dict(fill(NOW), fill_time_ms=None),
                      fill(NOW + timedelta(minutes=1)), fill(NOW, reduce=True)):
            with self.assertRaises(ValueError):
                refresh(book(order), NOW)
        self.gateway.assert_not_called()
        record = book(fill(NOW))
        refresh(record, NOW)
        record["funding"].append(dict(event("foreign", NOW, "15"), symbol="BTCUSDT"))
        with self.assertRaises(ValueError):
            totals(record, TODAY)
