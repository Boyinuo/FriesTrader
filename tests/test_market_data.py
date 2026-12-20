"""Offline coverage for both sources of historical and live daily indicators."""
from datetime import date, datetime, timedelta, timezone
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from scripts.market_data import MarketUnavailable, load_bars, public_get


HEADER = "symbol,date,open,high,low,close,volume,turnover\n"
SYMBOL = "BTCUSDT"
START, END = "2024-02-28", "2024-03-01"
KLINE = "/v5/market/kline"
DAY = 86_400_000
MS = (date.fromisoformat(START) - date(1970, 1, 1)).days * DAY


def candle(day):
    return [str(MS + day * DAY), "10", "12", "9", "11", "5", "56.5"]


def page(*days):
    return {"category": "spot", "symbol": SYMBOL, "list": [candle(day) for day in days]}


class CsvTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "bars.csv"

    def test_csv_sorts_filters_and_includes_leap_day_without_network(self):
        rows = [f"{symbol},{day},10,12,9,11,5,56.5\n"
                for day in (END, START, "2024-02-29", "2024-03-02")
                for symbol in ("ETHUSDT", SYMBOL, "ADAUSDT")]
        self.path.write_text(HEADER + "".join(rows), encoding="utf-8-sig")
        with patch("scripts.market_data.public_get", side_effect=AssertionError("unwanted network")):
            result = load_bars([SYMBOL, "ETHUSDT"], START, END, csv_path=self.path)
        self.assertEqual(set(result), {SYMBOL, "ETHUSDT"})
        self.assertEqual(result[SYMBOL], result["ETHUSDT"])
        self.assertEqual([bar["date"] for bar in result[SYMBOL]], [START, "2024-02-29", END])
        self.assertEqual(result[SYMBOL][0], {"date": START, "open": 10, "high": 12, "low": 9,
                                             "close": 11, "volume": 5, "turnover": 56.5})

    def test_csv_bad_shape_dates_symbols_and_values(self):
        row = f"{SYMBOL},{START},10,12,9,11,5,56.5\n"
        for data in ("", HEADER + row + row, HEADER + row.replace(START, "2024-02-30"),
                     HEADER + row.replace(SYMBOL, "btcusdt"), HEADER + row.replace("56.5", "inf"),
                     HEADER + row.replace(",5,", ",-1,"), HEADER + row.replace(",11,", ",NaN,"),
                     HEADER + row.replace(",9,", ",0,"), HEADER + row.replace(",12,", ",10,"),
                     HEADER + row.replace(",9,", ",11,"), HEADER + row.replace("56.5", "3,9"),
                     HEADER + row.replace(",56.5", ""), HEADER.replace("open", "high") + row):
            with self.subTest(data=data), self.assertRaises(ValueError):
                self.path.write_text(data, encoding="utf-8")
                load_bars([SYMBOL], START, START, csv_path=self.path)

    def test_gap_names_first_missing_day(self):
        self.path.write_text(HEADER + f"{SYMBOL},{START},10,12,9,11,5,56.5\n"
                             + f"{SYMBOL},{END},10,12,9,11,5,56.5\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "BTCUSDT 2024-02-29"):
            load_bars([SYMBOL], START, END, csv_path=self.path)


class BybitTests(unittest.TestCase):
    @patch("scripts.market_data.public_get")
    def test_daily_errors_name_the_missing_or_invalid_field(self, get):
        for index, value, issue in ((5, "", "成交量数据缺失"), (5, None, "成交量数据缺失"),
                                    (5, "-1", "成交量数据无效"), (6, "NaN", "成交额数据无效"),
                                    (4, " ", "收盘价数据缺失"), (1, "0", "开盘价数据无效")):
            with self.subTest(index=index, value=value):
                get.return_value = page(0)
                get.return_value["list"][0][index] = value
                with self.assertRaisesRegex(ValueError, f"{SYMBOL} {START} 日线{issue}"):
                    load_bars([SYMBOL], START, START)
        get.return_value = page(0)
        get.return_value["list"][0][5:] = ["0", "0"]
        self.assertEqual(load_bars([SYMBOL], START, START)[SYMBOL][0]["volume"], 0)

    @patch("scripts.market_data.urlopen")
    def test_public_default_is_mainnet_and_network_never_coerces_booleans_or_old_testnet(self, request):
        request.return_value = io.BytesIO(b'{"retCode":0,"result":{}}')
        public_get("/v5/market/time", {})
        self.assertEqual(request.call_args.args[0].host, "api.bybit.com")
        request.reset_mock()
        for network in ("testnet", "DEMO", "mainnet ", "", True, False, None, [], "https://example.com"):
            with self.subTest(network=network), self.assertRaisesRegex(ValueError, "网络"):
                public_get("/v5/market/time", {}, network=network)
        with self.assertRaises(TypeError):
            public_get("/v5/market/time", {}, testnet=True)
        request.assert_not_called()

    @patch("scripts.market_data.public_get")
    def test_invalid_range_and_symbols_blocked_before_network(self, get):
        today = datetime.now(timezone.utc).date().isoformat()
        for symbols, start, end in (([], START, END), ([SYMBOL, SYMBOL], START, END),
                                    (["ETHUSD"], START, END), ([SYMBOL], "20240228", END),
                                    ([SYMBOL], END, START), ([SYMBOL], START, today)):
            with self.subTest(symbols=symbols, start=start, end=end), self.assertRaises(ValueError):
                load_bars(symbols, start, end)
        get.assert_not_called()

    @patch("scripts.market_data.public_get")
    def test_short_reverse_page_resumes_at_previous_midnight(self, get):
        get.side_effect = [page(2, 1), page(0)]
        bars = load_bars([SYMBOL], START, END, network="demo")
        self.assertEqual([b["date"] for b in bars[SYMBOL]], [START, "2024-02-29", END])
        self.assertEqual(bars[SYMBOL][0]["turnover"], 56.5)
        for request, count in zip(get.call_args_list, (3, 1)):
            self.assertEqual(request.args, (KLINE, {"category": "spot", "symbol": SYMBOL,
                             "interval": "D", "start": MS, "end": MS + count * DAY - 1, "limit": count}))
            self.assertEqual(request.kwargs, {"network": "demo"})

    @patch("scripts.market_data.public_get")
    def test_page_size_and_closed_dates_across_years(self, get):
        first = (date.fromisoformat(START) - timedelta(days=1000)).isoformat()
        get.side_effect = [page(*range(0, -1000, -1)), page(-1000)]
        bars = load_bars([SYMBOL], first, START)[SYMBOL]
        self.assertEqual(len(bars), 1001)
        self.assertEqual((bars[0]["date"], bars[-1]["date"]), (first, START))
        self.assertEqual([c.args[1]["limit"] for c in get.call_args_list], [1000, 1])

    @patch("scripts.market_data.public_get")
    def test_malformed_or_incomplete_market_data_fails(self, get):
        for data in (page(), page(2, 2, 0), page(2, 0), page(3, 2, 1), page(2, 1, 0, -1),
                     {**page(2), "symbol": "ETHUSDT"}, {**page(2), "category": "linear"},
                     {**page(2), "list": None}, {**page(2), "list": [[str(MS + 2 * DAY)]]},
                     {**page(2), "list": [[*candle(2)[:-1], False]]}):
            with self.subTest(data=data), self.assertRaises(ValueError):
                get.return_value = data
                load_bars([SYMBOL], START, END)

    @patch("scripts.market_data.urlopen")
    def test_public_get_hosts_and_request_format(self, request):
        for network, host in (("mainnet", "api.bybit.com"), ("demo", "api-demo.bybit.com")):
            request.return_value = io.BytesIO(b'{"retCode":0,"result":{"key":"ok"}}')
            self.assertEqual(public_get("/v5/market/time", {}, network=network), {"key": "ok"})
            req = request.call_args.args[0]
            self.assertEqual((req.host, req.type, req.get_method()), (host, "https", "GET"))
            self.assertIsNone(req.data)
        with self.assertRaises(ValueError):
            public_get("/v5/order/create", {})
        self.assertEqual(request.call_count, 2)

    @patch("scripts.market_data.urlopen")
    def test_http_envelope_errors_and_server_clock(self, request):
        args = {"interval": "D", "end": MS + DAY - 1}
        for data in (None, {"retCode": False}, {"retCode": 10006}, {"retCode": 0, "result": None},
                     {"retCode": 0, "result": {}, "time": MS + DAY - 1}):
            request.return_value = io.BytesIO(json.dumps(data).encode())
            with self.subTest(data=data), self.assertRaises(ValueError):
                public_get(KLINE, args)
        request.return_value = io.BytesIO(b"bad json")
        with self.assertRaisesRegex(ValueError, "JSON 无效"):
            public_get(KLINE, args)
        for error in (TimeoutError(), HTTPError("url", 503, "raw response", {}, None),
                      HTTPError("url", 403, "raw response", {}, None)):
            request.side_effect = error
            with self.assertRaises(ValueError) as caught:
                public_get(KLINE, args)
            self.assertNotIn("raw response", str(caught.exception))
            self.assertEqual(isinstance(caught.exception, MarketUnavailable), getattr(error, "code", None) != 403)


if __name__ == "__main__":
    unittest.main()
