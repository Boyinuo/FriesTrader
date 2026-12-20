"""Offline checks for Bybit product identity, closed bars and funding pagination."""
from datetime import date, timedelta
from http.client import IncompleteRead
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import call, patch
from urllib.error import HTTPError

from scripts import markets
from scripts.market_data import InsufficientHistory, MissingMarketData, load_bars, load_funding, public_get


DAY = 86_400_000
START = date(2024, 1, 1)
MS = (START - date(1970, 1, 1)).days * DAY
ETH = "ETHUSDT"
ANT = "ANTUSDT"
SPOT = dict(symbol=ETH, baseCoin="ETH", quoteCoin="USDT", status="Trading")
CRYPTO = dict(SPOT, contractType="LinearPerpetual", settleCoin="USDT",
              symbolType="", marketRegion="", underlyingTicker="")
STOCK = dict(CRYPTO, symbol=ANT, baseCoin="ANT", symbolType="stock",
             marketRegion="US", underlyingTicker="ANT", launchTime="1783934824000")
COMMODITY = dict(CRYPTO, symbol="XAUUSDT", baseCoin="XAU", symbolType="commodity")


def result(*items, product="linear"):
    return {"category": product, "list": list(items)}


def event(ms, rate="-0.0001", symbol=ETH):
    return dict(symbol=symbol, fundingRateTimestamp=str(ms), fundingRate=rate)


class MarketChecks(unittest.TestCase):
    @patch("scripts.market_data.time.sleep")
    @patch("scripts.market_data.urlopen")
    def test_public_get_retries_transport_only_and_stops_after_three_attempts(self, get, sleep):
        get.side_effect = [TimeoutError(), IncompleteRead(b"partial"),
                           BytesIO(b'{"retCode":0,"result":{"ok":true}}')]
        self.assertEqual(public_get("/v5/market/time", {}, network="demo"), {"ok": True})
        self.assertEqual(get.call_count, 3)
        self.assertEqual(sleep.call_count, 2)
        for req in get.call_args_list:
            self.assertEqual(req.args[0].host, "api-demo.bybit.com")
            self.assertEqual(req.args[0].get_method(), "GET")
        get.reset_mock()
        get.side_effect = ConnectionResetError()
        with self.assertRaisesRegex(ValueError, "网络连接"):
            public_get("/v5/market/time", {})
        self.assertEqual(get.call_count, 3)

    @patch("scripts.market_data.time.sleep")
    @patch("scripts.market_data.urlopen")
    def test_http_and_payload_failures_are_not_retried(self, get, sleep):
        for error in (HTTPError("url", 429, "limited", {}, None), HTTPError("url", 503, "busy", {}, None),
                      BytesIO(b'{"retCode":10006}'), BytesIO(b"bad"), BytesIO(b'{"retCode":0,"result":null}')):
            with self.subTest(error=error), self.assertRaises(ValueError):
                get.reset_mock()
                get.side_effect = [error]
                public_get("/v5/market/time", {})
            get.assert_called_once()
            sleep.assert_not_called()

    @patch("scripts.market_data.public_get")
    def test_only_unavailable_last_price_is_skippable(self, get):
        tick = dict(symbol=ETH, lastPrice="", bid1Price="1", ask1Price="2")
        for response in (result(), result(tick), result(dict(tick, lastPrice="0.00")),
                         result(dict(tick, lastPrice=None, bid1Price="", ask1Price=""))):
            with self.subTest(response=response), self.assertRaises(MissingMarketData):
                get.side_effect = [result(CRYPTO), response]
                markets.quote("crypto-perp", ETH, allow_empty_book=True)
        for response in (result(product="spot"), result(dict(tick, symbol=ANT)),
                         result(dict(tick, bid1Price="3")), result(dict(tick, lastPrice="-1")),
                         result(dict(tick, lastPrice="nan")), result(dict(tick, lastPrice="broken"))):
            with self.subTest(response=response), self.assertRaises(ValueError) as err:
                get.side_effect = [result(CRYPTO), response]
                markets.quote("crypto-perp", ETH, allow_empty_book=True)
            self.assertIs(type(err.exception), ValueError)

    def test_supported_products(self):
        self.assertEqual(markets.MARKETS, ("spot", "linear"))
        self.assertEqual(markets.normalize_market("stock-perp"), "tradfi-perp")
        for market, item, product in (("spot", SPOT, "spot"), ("crypto-perp", CRYPTO, "linear"),
                                      ("tradfi-perp", STOCK, "linear"), ("stock-perp", STOCK, "linear"),
                                      ("tradfi-perp", COMMODITY, "linear"), ("stock-perp", COMMODITY, "linear")):
            with self.subTest(market=market):
                self.assertEqual(markets.category(market), product)
                self.assertEqual(markets.validate_symbol(market, item["symbol"]), item["symbol"])
                self.assertIs(markets.validate_instrument(market, item["symbol"], item), item)

    def test_tradfi_is_classified_by_exchange_metadata_not_a_symbol_list(self):
        for base in ("CL", "XAG", "XAU", "EXAMPLE"):
            item = dict(COMMODITY, baseCoin=base, symbol=base + "USDT")
            self.assertIs(markets.validate_instrument("tradfi-perp", item["symbol"], item), item)
        amd = dict(STOCK, symbol="AMDSTOCKUSDT", baseCoin="AMDSTOCK", underlyingTicker="AMD")
        self.assertIs(markets.validate_instrument("tradfi-perp", amd["symbol"], amd), amd)
        for kind in ("stock", "ETF", "forex", "", None):
            with self.subTest(kind=kind), self.assertRaises(ValueError):
                markets.validate_instrument("tradfi-perp", "XAUUSDT", dict(COMMODITY, symbolType=kind))

    def test_rejects_ambiguous_and_wrong_classifications(self):
        for market, item in (
            ("linear", SPOT), ("spot", CRYPTO), ("spot", dict(SPOT, optionsType="Call")),
            ("crypto-perp", SPOT), ("crypto-perp", STOCK), ("stock-perp", CRYPTO),
            ("crypto-perp", COMMODITY), ("spot", COMMODITY), ("tradfi-perp", SPOT),
            ("tradfi-perp", dict(COMMODITY, settleCoin="USDC")),
            ("tradfi-perp", dict(COMMODITY, contractType="LinearFutures")),
            ("stock-perp", dict(STOCK, marketRegion="HK")),
            ("crypto-perp", {k: v for k, v in CRYPTO.items() if k != "symbolType"}),
            ("crypto-perp", dict(CRYPTO, underlyingTicker="SPY")),
            ("crypto-perp", dict(CRYPTO, marketRegion="US")),
            ("crypto-perp", dict(CRYPTO, contractType="LinearFutures")),
            ("crypto-perp", dict(CRYPTO, settleCoin="USDC")),
            ("stock-perp", dict(STOCK, status="PreLaunch")),
            ("spot", dict(SPOT, quoteCoin="USDC")), ("spot", dict(SPOT, baseCoin="BTC")),
        ):
            with self.subTest(market=market, item=item), self.assertRaises(ValueError):
                markets.validate_instrument(market, item["symbol"], item)
        for kind in ("stock", "forex", "commodity", "ETF", "unknown", None):
            with self.subTest(kind=kind), self.assertRaises(ValueError):
                markets.validate_instrument("crypto-perp", ETH, dict(CRYPTO, symbolType=kind))

    @patch("scripts.market_data.public_get")
    def test_quote_returns_raw_items_and_uses_one_exact_symbol(self, get):
        tick = dict(symbol=ANT, lastPrice="25.3", bid1Price="25.2", ask1Price="25.4")
        get.side_effect = [result(STOCK), result(tick)]
        response = markets.quote("stock-perp", ANT, network="demo")
        self.assertEqual(response, dict(market="stock-perp", category="linear",
                                        symbol=ANT, instrument=STOCK, ticker=tick))
        params = {"category": "linear", "symbol": ANT}
        self.assertEqual(get.call_args_list, [
            call("/v5/market/instruments-info", params, network="demo"),
            call("/v5/market/tickers", params, network="demo"),
        ])

    @patch("scripts.market_data.public_get")
    def test_ticker_rejects_unknown_symbols_crossed_or_invalid_prices(self, get):
        get.return_value = result(STOCK)
        with self.assertRaises(ValueError):
            markets.ticker("crypto-perp", ANT)
        get.assert_called_once()
        good = dict(symbol=ETH, bid1Price="1", ask1Price="2", lastPrice="1")
        for response in (result(), result(good, good), result(good, product="spot"),
                         result(dict(good, symbol=ANT)), result(dict(good, ask1Price="0.5")),
                         result(dict(good, bid1Price="0")), result(dict(good, lastPrice="NaN"))):
            get.side_effect = [result(CRYPTO), response]
            with self.subTest(response=response), self.assertRaises(ValueError):
                markets.ticker("crypto-perp", ETH)


class HistoryChecks(unittest.TestCase):
    @patch("scripts.market_data.public_get")
    def test_only_empty_or_otherwise_valid_gapped_candles_are_skippable(self, get):
        def page(*days):
            rows = [[str(MS + n * DAY), "10", "12", "9", "11", "7", "75"] for n in days]
            return dict(result(*rows), symbol=ETH)

        args = ([ETH], "2024-01-01", "2024-01-03")
        for response, day in ((page(), "03"), (page(1, 0), "03"), (page(2, 0), "02")):
            with self.subTest(response=response), self.assertRaises(MissingMarketData) as error:
                get.side_effect = [result(CRYPTO), response]
                load_bars(*args, market="crypto-perp")
            self.assertEqual(str(error.exception), f"ETHUSDT 2024-01-{day} 缺少日线")
        broken = page(2, 0)
        broken["list"][1][3] = "13"
        for response in (dict(page(), symbol=ANT), dict(page(), category="spot"), dict(page(), list=None),
                         page(2, 2), page(2, 0, 1), page(1, -1), page(3), broken):
            with self.subTest(response=response), self.assertRaises(ValueError) as err:
                get.side_effect = [result(CRYPTO), response]
                load_bars(*args, market="crypto-perp")
            self.assertIs(type(err.exception), ValueError)

    @patch("scripts.market_data.public_get")
    def test_tradfi_quotes_bars_and_funding_are_market_checked(self, get):
        symbol = COMMODITY["symbol"]
        tick = dict(symbol=symbol, lastPrice="25.3", bid1Price="25.2", ask1Price="25.4")
        bar = [str(MS), "10", "12", "9", "11", "7", "75"]
        args = ([symbol], START.isoformat(), START.isoformat())
        get.side_effect = [result(COMMODITY), result(tick),
                           result(COMMODITY), dict(result(bar), symbol=symbol),
                           result(COMMODITY), result(event(MS, symbol=symbol)),
                           result(COMMODITY), result(event(MS, symbol=symbol))]
        self.assertEqual(markets.quote("tradfi-perp", symbol)["ticker"], tick)
        self.assertEqual(load_bars(*args, market="tradfi-perp")[symbol][0]["close"], 11)
        expected = {symbol: {START.isoformat(): [(MS, -0.0001)]}}
        self.assertEqual(load_funding(*args, market="tradfi-perp"), expected)
        self.assertEqual(load_funding(*args), expected)
        self.assertTrue(all(req.args[1]["category"] == "linear" for req in get.call_args_list))
        get.reset_mock(side_effect=True)
        get.return_value = result(COMMODITY)
        with self.assertRaises(ValueError):
            load_funding(*args, market="crypto-perp")
        with self.assertRaises(ValueError):
            load_funding(*args, market="spot")
        get.assert_called_once()

    @patch("scripts.market_data.public_get", side_effect=AssertionError("Unexpected network request"))
    def test_old_and_new_tradfi_csv_names_are_interchangeable(self, _):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "candles.csv"
            header = "market,symbol,date,open,high,low,close,volume,turnover\n"
            row = ",ANTUSDT,2026-09-01,10,12,9,11,1,10\n"
            args = ([ANT], "2026-09-01", "2026-09-01")
            for stored, requested in (("stock-perp", "tradfi-perp"), ("tradfi-perp", "stock-perp")):
                path.write_text(header + stored + row, encoding="utf-8")
                self.assertEqual(load_bars(*args, market=requested, csv_path=path)[ANT][0]["close"], 11)
            path.write_text(header + "stock-perp" + row + "tradfi-perp" + row, encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "日线重复"):
                load_bars(*args, market="tradfi-perp", csv_path=path)

    @patch("scripts.market_data.public_get")
    def test_validates_before_requesting_any_linear_bars(self, get):
        get.return_value = result(STOCK)
        with self.assertRaisesRegex(InsufficientHistory, "2026-07-13") as error:
            load_bars([ANT], "2026-07-01", "2026-07-14", market="stock-perp")
        self.assertEqual(error.exception.first_available, "2026-07-13")
        get.assert_called_once()
        with self.assertRaisesRegex(ValueError, "crypto-perp"):
            load_bars([ANT], "2026-07-13", "2026-07-14", market="crypto-perp")
        self.assertEqual(get.call_count, 2)

    @patch("scripts.market_data.public_get")
    def test_linear_daily_bars_include_weekends_and_require_the_right_market(self, get):
        # January 6 and 7, 2024 were Saturday and Sunday.
        bars = [[str(MS + n * DAY), "10", "12", "9", "11", "7", "75"] for n in (6, 5)]
        data = dict(result(*bars), symbol=ETH)
        get.side_effect = [result(CRYPTO), data, result(CRYPTO), dict(data, category="spot")]
        output = load_bars([ETH], "2024-01-06", "2024-01-07", market="crypto-perp", network="demo")
        self.assertEqual([x["date"] for x in output[ETH]], ["2024-01-06", "2024-01-07"])
        for req in get.call_args_list:
            self.assertEqual(req.args[1]["category"], "linear")
            self.assertEqual(req.kwargs["network"], "demo")
        with self.assertRaises(ValueError):
            load_bars([ETH], "2024-01-06", "2024-01-07", market="crypto-perp")

    @patch("scripts.market_data.public_get", side_effect=AssertionError("Unexpected network request"))
    def test_csv_separates_identically_named_markets_and_requires_perp_label(self, _):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "candles.csv"
            header = "symbol,date,open,high,low,close,volume,turnover\n"
            row = "ETHUSDT,2024-01-01,10,12,9,11,1,10\n"
            path.write_text(header + row, encoding="utf-8")
            args = ([ETH], START.isoformat(), START.isoformat())
            with self.assertRaisesRegex(ValueError, "market"):
                load_bars(*args, market="crypto-perp", csv_path=path)
            path.write_text("market," + header + "spot," + row + "crypto-perp," +
                            row.replace(",11,", ",12,"), encoding="utf-8")
            self.assertEqual(load_bars(*args, csv_path=path)[ETH][0]["close"], 11)
            self.assertEqual(load_bars(*args, csv_path=path, market="crypto-perp")[ETH][0]["close"], 12)
            with self.assertRaises(ValueError):
                load_bars(*args, csv_path=path, market="stock-perp")
            with self.assertRaises(InsufficientHistory) as error:
                load_bars([ETH], "2023-12-31", START.isoformat(), market="crypto-perp", csv_path=path)
            self.assertEqual(error.exception.first_available, START.isoformat())

    @patch("scripts.market_data.public_get")
    def test_funding_pages_include_utc_boundaries_and_ignore_identical_duplicates(self, get):
        last = START + timedelta(days=69)
        end_ms = MS + 70 * DAY - 1
        rows = [event(MS + i * (DAY // 3)) for i in range(210)]
        rows[0]["fundingRate"] = "0"
        latest = event(end_ms, "0.0003")
        first_page = [latest, *reversed(rows[11:])]
        get.side_effect = [result(CRYPTO), result(*first_page), result(*reversed(rows[:12]))]
        data = load_funding([ETH], START.isoformat(), last.isoformat(), network="demo")[ETH]
        events = [entry for day in data.values() for entry in day]
        self.assertEqual((len(data), len(events)), (70, 211))
        self.assertEqual(events, sorted(set(events)))
        self.assertEqual(events[0], (MS, 0.0))
        self.assertEqual(events[-1], (end_ms, 0.0003))
        for req, end in zip(get.call_args_list[1:], [end_ms, MS + 11 * (DAY // 3) - 1]):
            self.assertEqual(req, call("/v5/market/funding/history", dict(
                category="linear", symbol=ETH, startTime=MS, endTime=end, limit=200), network="demo"))

    @patch("scripts.market_data.public_get")
    def test_funding_rejects_wrong_product_and_bad_settlements(self, get):
        get.return_value = result(dict(CRYPTO, symbolType="ETF"))
        with self.assertRaises(ValueError):
            load_funding([ETH], START.isoformat(), START.isoformat())
        get.assert_called_once()
        for response in (result(), result(event(MS, symbol=ANT)), result(event(MS - 1)),
                         result(event(MS + DAY)), result(event(MS, "nan")), result(event(MS, True)),
                         result(event(MS), event(MS, "0.02")), result(event(MS), product="inverse")):
            with self.subTest(response=response), self.assertRaises(ValueError):
                get.side_effect = [result(CRYPTO), response]
                load_funding([ETH], START.isoformat(), START.isoformat())

    @patch("scripts.market_data.urlopen")
    def test_only_public_funding_history_path_is_enabled(self, request):
        request.return_value = BytesIO(b'{"retCode":0,"result":{"category":"linear","list":[]}}')
        public_get("/v5/market/funding/history", {"symbol": ETH})
        self.assertEqual(request.call_args.args[0].get_method(), "GET")
        for path in ("/v5/market/funding/other", "/v5/market/../order/create", "/v5/position/list"):
            with self.assertRaises(ValueError):
                public_get(path, {})
        request.assert_called_once()


if __name__ == "__main__":
    unittest.main()
