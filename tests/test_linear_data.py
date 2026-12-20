"""Public quotes and offline replays for one mixed USDT perpetual portfolio."""
from contextlib import redirect_stdout
import csv
from datetime import date, timedelta
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import friestrader
from scripts import backtest, markets
from scripts.market_data import InsufficientHistory, load_bars, load_funding
from scripts.perp_strategy import WARMUP


DAY = date(2025, 1, 20)
STAMP = str((DAY - date(1970, 1, 1)).days * 86_400_000)
KINDS = {"BTCUSDT": ("", ""), "ANTUSDT": ("stock", "US"), "XAUUSDT": ("commodity", "")}


def instrument(symbol):
    kind, region = KINDS[symbol]
    return dict(symbol=symbol, baseCoin=symbol[:-4], quoteCoin="USDT", status="Trading",
                contractType="LinearPerpetual", settleCoin="USDT", symbolType=kind, marketRegion=region)


class LinearDataTests(unittest.TestCase):
    def test_quote_candles_and_funding_accept_all_supported_classes(self):
        def public(path, params, *, network):
            self.assertEqual(params["category"], "linear")
            self.assertEqual(network, "demo")
            symbol = params["symbol"]
            row = {
                "/v5/market/instruments-info": instrument(symbol),
                "/v5/market/tickers": dict(symbol=symbol, lastPrice="11", bid1Price="10", ask1Price="12"),
                "/v5/market/kline": [STAMP, "10", "12", "9", "11", "5", "50"],
                "/v5/market/funding/history": dict(symbol=symbol, fundingRateTimestamp=STAMP, fundingRate="0.001"),
            }[path]
            return dict(category="linear", symbol=symbol, list=[row])

        with patch("scripts.market_data.public_get", side_effect=public):
            args = (list(KINDS), DAY.isoformat(), DAY.isoformat())
            bars = load_bars(*args, market="linear", network="demo")
            funding = load_funding(*args, market="linear", network="demo")
            for symbol in KINDS:
                quote = markets.quote("linear", symbol, network="demo")
                self.assertEqual(quote["instrument"], instrument(symbol))
                self.assertEqual(bars[symbol][0]["close"], 11)
                self.assertEqual(funding[symbol][DAY.isoformat()], [(int(STAMP), .001)])

    def test_rejects_unsupported_classes_and_nonperpetuals(self):
        item = instrument("BTCUSDT")
        missing = {k: v for k, v in item.items() if k != "symbolType"}
        for bad in (missing, dict(item, category="spot"), dict(item, settleCoin="USDC"),
                    dict(item, symbolType="stock", marketRegion="HK"), dict(item, symbolType="ETF"),
                    dict(item, symbolType="forex"), dict(item, underlyingTicker="BTC"),
                    dict(item, marketRegion="US"), dict(item, contractType="LinearFutures"),
                    dict(item, isPreListing=True), dict(item, symbolType=None)):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                markets.validate_instrument("linear", item["symbol"], bad)

    def test_short_public_history_is_retried_only_for_the_new_listing(self):
        start, first = DAY - timedelta(days=WARMUP), DAY - timedelta(days=3)
        attempts = []

        def fetch(symbol, since, last, network, market):
            attempts.append((symbol, since))
            if symbol == "ANTUSDT" and since < first:
                raise InsufficientHistory("New listing", first_available=first.isoformat())
            return [dict(date=since.isoformat())]

        with patch("scripts.market_data._from_bybit", side_effect=fetch):
            args = (["BTCUSDT", "ANTUSDT"], start.isoformat(), DAY.isoformat())
            load_bars(*args, market="linear", required_from=DAY.isoformat())
            self.assertEqual(attempts, [("BTCUSDT", start), ("ANTUSDT", start), ("ANTUSDT", first)])
            with self.assertRaises(InsufficientHistory):
                load_bars(*args, market="linear", required_from=(first - timedelta(days=1)).isoformat())
            with self.assertRaises(InsufficientHistory):
                load_bars(*args, market="linear")

    def test_csv_never_splices_two_old_classes_for_a_reused_symbol(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "reused.csv"
            path.write_text("market,symbol,date,open,high,low,close,volume,turnover\n"
                            "crypto-perp,ANTUSDT,2025-01-19,1,1,1,1,1,1\n"
                            "stock-perp,ANTUSDT,2025-01-20,2,2,2,2,1,2\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "合约类别冲突"):
                load_bars(["ANTUSDT"], "2025-01-19", "2025-01-20", csv_path=path, market="linear")

    @patch("scripts.market_data.urlopen", side_effect=AssertionError("Unexpected HTTP"))
    def test_legacy_exports_replay_as_one_portfolio_and_export_linear(self, _):
        with TemporaryDirectory() as tmp, redirect_stdout(StringIO()):
            source = Path(tmp) / "old.csv"
            with source.open("w", encoding="utf-8", newline="") as stream:
                writer = csv.writer(stream)
                writer.writerow("market symbol date open high low close volume turnover".split())
                for symbol, label in zip(KINDS, ("crypto-perp", "stock-perp", "tradfi-perp")):
                    for i in range(-3 if symbol == "ANTUSDT" else -WARMUP, 1):
                        writer.writerow([label, symbol, DAY + timedelta(days=i), *([100 + i] * 4), 1, 100 + i])
                writer.writerow(["spot", "BTCUSDT", DAY, 1, 1, 1, 1, 1, 1])
            args = friestrader.command_parser().parse_args([
                "backtest", "--market", "linear", "--csv", str(source), "--cash", "1000",
                "--start", DAY.isoformat(), "--end", DAY.isoformat(), "--symbols", *KINDS,
            ])
            rules = friestrader.perp_defaults("linear")[0]
            rules["position_sizing"]["max_concurrent_positions"] = 1
            report = backtest.run(args, rules, Path(tmp))
            summary = json.loads((report / "summary.json").read_text(encoding="utf-8"))
            self.assertEqual(summary["initial_cash"], 1000)
            self.assertEqual(summary["trade_count"], 1)
            self.assertEqual(list(summary["positions"]), ["BTCUSDT"])
            self.assertEqual(summary["parameters"]["warmup_days_by_symbol"],
                             {"BTCUSDT": WARMUP, "ANTUSDT": 3, "XAUUSDT": WARMUP})
            self.assertEqual(summary["parameters"]["symbols"], list(KINDS))
            self.assertEqual(summary["market"], "linear")
            self.assertIn("USDT 永续", (report / "report.html").read_text(encoding="utf-8"))
            args.csv = report / "candles.csv"
            with args.csv.open(encoding="utf-8-sig", newline="") as stream:
                self.assertEqual({row["market"] for row in csv.DictReader(stream)}, {"linear"})
            replay = backtest.run(args, rules, Path(tmp))
            for name in ("equity.csv", "trades.csv", "candles.csv"):
                self.assertEqual((report / name).read_bytes(), (replay / name).read_bytes())
            with source.open("a", encoding="utf-8", newline="") as stream:
                csv.writer(stream).writerow(["linear", "BTCUSDT", DAY, 1, 1, 1, 1, 1, 1])
            with self.assertRaisesRegex(ValueError, "日线重复"):
                load_bars(["BTCUSDT"], DAY.isoformat(), DAY.isoformat(), csv_path=source, market="linear")
