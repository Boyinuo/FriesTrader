"""Offline tests for closed Bybit 1h samples and aligned 4h observations."""
from datetime import date, datetime, timedelta, timezone
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from scripts.market_data import (InsufficientHistory, MissingMarketData, intraday_windows,
                                 load_hourly, load_hourly_csv, load_recent_windows, public_get)


SYMBOL = "BTCUSDT"
DAY = "2024-02-29"
HOUR = 3_600_000
START = (date.fromisoformat(DAY) - date(1970, 1, 1)).days * 24 * HOUR
HEADER = "symbol,time_ms,open,high,low,close,volume,turnover\n"


def candle(i):
    return [str(START + i * HOUR), str(i + 10), str(i + 12), str(i + 9), str(i + 11), "2", "31.5"]


def page(*hours):
    return dict(symbol=SYMBOL, category="linear", list=[candle(i) for i in hours])


@patch("scripts.market_data.markets.instrument", return_value={})
@patch("scripts.market_data.public_get")
class HourlyRequestTests(unittest.TestCase):
    def test_rolling_hours_and_closed_four_hour_boundaries_share_one_request(self, get, instrument):
        for hour, minute in ((0, 0), (1, 15), (2, 45), (3, 59), (4, 0), (23, 59)):
            with self.subTest(hour=hour):
                get.reset_mock()
                now = datetime(2024, 3, 10, hour, minute, tzinfo=timezone.utc)
                start = hour - hour % 4
                end = 240 + hour
                get.return_value = page(*range(end - 1, start - 1, -1))
                four, one = load_recent_windows(SYMBOL, now, network="demo")
                get.assert_called_once_with("/v5/market/kline", dict(category="linear", symbol=SYMBOL,
                                            interval="60", start=START + start * HOUR,
                                            end=START + end * HOUR - 1, limit=240 + hour % 4),
                                            network="demo")
                self.assertEqual([b["time_ms"] for b in four],
                                 [START + (start + i * 4) * HOUR for i in range(60)])
                self.assertEqual([b["time_ms"] for b in one],
                                 [START + i * HOUR for i in range(end - 60, end)])
                self.assertEqual(four[-1]["close"], start + 239 + 11)
                self.assertEqual(one[-1]["close"], end - 1 + 11)

    def test_rolling_rejects_naive_times_gaps_and_unclosed_candles(self, get, instrument):
        now = datetime(2024, 2, 29, 7, 59, 59, tzinfo=timezone.utc)
        for when, count in ((now.replace(tzinfo=None), 1), (now, True), (now, 0),
                            (now.astimezone(timezone(timedelta(hours=8))), 1)):
            with self.assertRaises(ValueError):
                load_recent_windows(SYMBOL, when, count)
        instrument.assert_not_called()
        for bad in (page(7), page(6, 6), page(6, 4), page(5)):
            with self.assertRaises(ValueError):
                get.return_value = bad
                load_recent_windows(SYMBOL, now, 1)
        get.return_value = page(6, 5, 4, 3, 2, 1, 0)
        four, one = load_recent_windows(SYMBOL, now, 1)
        self.assertEqual((four[0]["time_ms"], one[0]["time_ms"]), (START, START + 6 * HOUR))

    def test_paginates_short_reverse_page_without_an_overlap(self, get, instrument):
        get.side_effect = [page(23, 22), page(*range(21, -1, -1))]
        result = load_hourly(SYMBOL, DAY, DAY, network="demo")
        self.assertEqual(len(result), 24)
        self.assertEqual(result[0], dict(time_ms=START, open=10, high=12, low=9,
                                         close=11, volume=2, turnover=31.5))
        self.assertEqual(result[-1]["time_ms"], START + 23 * HOUR)
        instrument.assert_called_once_with("linear", SYMBOL, network="demo")
        for request, n in zip(get.call_args_list, (24, 22)):
            self.assertEqual(request.args, ("/v5/market/kline", dict(symbol=SYMBOL, category="linear",
                             interval="60", start=START, end=START + n * HOUR - 1, limit=n)))
            self.assertEqual(request.kwargs, {"network": "demo"})

    def test_max_page_and_boundaries(self, get, instrument):
        get.side_effect = [page(*range(1007, 7, -1)), page(*range(7, -1, -1))]
        result = load_hourly(SYMBOL, DAY, "2024-04-10")
        self.assertEqual(len(result), 1008)
        self.assertEqual([r.args[1]["limit"] for r in get.call_args_list], [1000, 8])
        self.assertEqual(get.call_args_list[0].args[1]["start"], START + 8 * HOUR)
        self.assertEqual(get.call_args_list[1].args[1]["end"], START + 8 * HOUR - 1)

    def test_incomplete_wrong_product_and_invalid_values(self, get, instrument):
        for invalid in (page(), page(23, 23), page(23, 21), page(24), page(22),
                        dict(page(23), category="spot"), dict(page(23), symbol="ETHUSDT"),
                        dict(page(), list=None), dict(page(), list=[[]]),
                        dict(page(), list=[[str(START + 1), *candle(23)[1:]]]),
                        dict(page(), list=[[*candle(23)[:-1], "NaN"]])):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                get.return_value = invalid
                load_hourly(SYMBOL, DAY, DAY)

    def test_prelisting_and_future_dates_do_not_request_klines(self, get, instrument):
        today = datetime.now(timezone.utc).date().isoformat()
        for symbol, end in ((SYMBOL, today), ("btcusdt", DAY), (SYMBOL, "2024-02-28")):
            with self.assertRaises(ValueError):
                load_hourly(symbol, DAY, end)
        instrument.assert_not_called()
        instrument.return_value = dict(launchTime=str(START + 24 * HOUR))
        with self.assertRaises(InsufficientHistory):
            load_hourly(SYMBOL, DAY, DAY)
        get.assert_not_called()


class HourlyWindowTests(unittest.TestCase):
    @patch("scripts.market_data.urlopen")
    def test_exchange_must_confirm_close(self, request):
        end = START + 24 * HOUR - 1
        for stamp in (None, end, end - 1):
            raw = dict(retCode=0, time=stamp, result=page(23))
            request.return_value = io.BytesIO(json.dumps(raw).encode())
            with self.assertRaisesRegex(ValueError, "小时线收盘"):
                public_get("/v5/market/kline", {"interval": "60", "end": end})

    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "hourly.csv"
        self.rows = [",".join([SYMBOL, *candle(i)]) + "\n" for i in range(24)]

    def read(self, rows, header=HEADER):
        self.path.write_text(header + "".join(rows), encoding="utf-8-sig")
        return load_hourly_csv(self.path, [SYMBOL], DAY, DAY)[SYMBOL]

    @patch("scripts.market_data.urlopen", side_effect=AssertionError("Unexpected HTTP"))
    def test_csv_sort_filter_and_reject_bad_or_missing_data(self, _):
        extra = [self.rows[0].replace(SYMBOL, "ETHUSDT"), ",".join([SYMBOL, *candle(24)]) + "\n"]
        self.assertEqual(self.read(extra + self.rows[::-1]), self.read(self.rows))
        for rows in (self.rows[:-1], self.rows[1:], self.rows[:3] + self.rows[4:], self.rows * 2,
                     [self.rows[0].replace("31.5", "-1"), *self.rows[1:]],
                     [self.rows[0].replace(str(START), str(START + 1)), *self.rows[1:]]):
            with self.assertRaises(ValueError):
                self.read(rows)
        with self.assertRaises(ValueError):
            self.read(self.rows, HEADER.replace("time_ms", "date"))

    def test_no_lookahead_aligned_aggregation_and_short_history(self):
        bars = self.read(self.rows)
        # The first two future timestamps have no price fields at all.
        bars += [{"time_ms": START + i * HOUR} for i in (24, 25)]
        four, one = intraday_windows(bars, "2024-03-01", 2)
        self.assertEqual(one, bars[22:24])
        self.assertEqual(len(four), 2)
        self.assertEqual(four[1], dict(time_ms=START + 20 * HOUR, open=30, high=35, low=29,
                                       close=34, volume=8, turnover=126))
        self.assertEqual(intraday_windows(bars, DAY), ([], []))
        shortened = intraday_windows(bars[18:], "2024-03-01")
        self.assertEqual(shortened, (four[1:], bars[18:24]))

    def test_windows_reject_stale_or_incomplete_tail(self):
        bars = self.read(self.rows)
        for bad in (bars[:23], bars[:12] + bars[13:], bars[:23] + bars[22:]):
            with self.assertRaises(MissingMarketData):
                intraday_windows(bad, "2024-03-01")
        for count in (-1, 0, True, 1.5):
            with self.assertRaises(ValueError):
                intraday_windows(bars, "2024-03-01", count)


if __name__ == "__main__":
    unittest.main()
