"""Deterministic examples for the enhanced linear strategy, no market requests."""
import unittest

from scripts.perp_strategy import (
    DAILY_HISTORY, INTRADAY_HISTORY, analyze, blended_score, signal, stop_fraction, target_notional,
    validate_factors, validate_filters,
)


def candle(price, volume=100):
    return dict(open=price, high=price, low=price, close=price, volume=volume)


def trend(step=0.5, count=DAILY_HISTORY):
    return [candle(100 + i * step) for i in range(count)]


class EnhancedStrategyTests(unittest.TestCase):
    def test_factor_overrides_are_independent_and_never_bypass_filters(self):
        settings = {"weights": {"volume": 0}}
        factors = validate_factors(settings)
        self.assertEqual(factors["weights"]["daily"], 25)
        factors["weights"]["volume"] = 99
        self.assertEqual(settings["weights"]["volume"], 0)
        self.assertEqual(validate_factors()["weights"]["volume"], 10)
        bars = trend()
        info = analyze(bars, bars, bars, factors=settings)
        self.assertEqual(info["score"], 100)
        self.assertEqual(info["features"]["points"]["volume"], 0)
        bars[-1]["volume"] = 1
        self.assertFalse(analyze(bars, bars, bars, factors=settings)["entry"])
        self.assertEqual(blended_score(60, 100, factors={"report_weight_pct": 25}), 70)
        self.assertEqual(blended_score(60, -100, factors={"report_weight_pct": 80}), 0)
        self.assertEqual(blended_score(0, 100, factors={"report_weight_pct": 80}), 0)
        self.assertEqual(stop_fraction(info, .07, factors={"min_stop_pct": .03}), .03)
        self.assertEqual(stop_fraction(info, .07, factors={"atr_stop_multiplier": 100}), .07)

    def test_invalid_factors_rejected_even_with_no_bars(self):
        zero = dict.fromkeys(validate_factors()["weights"], 0)
        for invalid in ([], {"bad": 1}, {"weights": None}, {"weights": {"extra": 1}}, {"weights": zero},
                        {"weights": {"adx": -1}}, {"weights": {"adx": 101}}, {"adx_full_score": 101},
                        {"min_stop_pct": 1.1}, {"report_weight_pct": -1}, {"report_weight_pct": 100}):
            with self.subTest(factors=invalid), self.assertRaisesRegex(ValueError, "factors"):
                analyze([], factors=invalid)
        for key in validate_factors():
            for value in (None, True, "1", float("nan"), float("inf"), 10**500, 0):
                if value == 0 and key in ("weights", "report_weight_pct"):
                    continue
                with self.subTest(key=key, value=value), self.assertRaisesRegex(ValueError, "factors"):
                    validate_factors({key: {"adx": value} if key == "weights" else value})

    def test_full_score_scales_are_distinct_from_entry_filters(self):
        weak = [candle(100 + i % 2) for i in range(60)]
        settings = dict(adx_full_score=3, volume_ratio_full_score=1, separation_atr_full_score=.09)
        info = analyze(weak, trend(), trend(), factors=settings)
        self.assertEqual(info["score"], 100)
        self.assertFalse(info["entry"])
        self.assertLess(info["adx"], validate_filters()["min_adx"])

    def test_blended_score_uses_native_hundred_point_inputs_without_creating_a_direction(self):
        for sign in (1, -1):
            with self.subTest(sign=sign):
                self.assertEqual(blended_score(sign * 100, 0), sign * 70)
                self.assertEqual(blended_score(sign * 100, sign * 100), sign * 100)
                self.assertEqual(blended_score(sign * 100, -sign * 100), sign * 40)
                self.assertEqual(blended_score(sign * 50, sign * 50), sign * 50)
                self.assertEqual(blended_score(sign * 73, sign * 23), sign * 58)
                self.assertEqual(blended_score(sign * 73, sign * 2), sign * 51.7)
                self.assertEqual(blended_score(sign * 25, -sign * 100), 0)
                self.assertEqual(blended_score(0, sign * 100), 0)

    def test_observations_each_wait_for_enough_completed_closes(self):
        up = trend()
        for name, needed in (("rsi14", 15), ("bb_upper", 20), ("bb_middle", 20), ("bb_lower", 20),
                             ("macd", 26), ("macd_signal", 34), ("macd_histogram", 34)):
            with self.subTest(name=name):
                self.assertIsNone(analyze(up[:needed-1])["features"][name])
                self.assertIsNotNone(analyze(up[:needed])["features"][name])
        self.assertEqual(analyze(up)["features"]["rsi14"], 100)
        self.assertEqual(analyze(trend(-0.5))["features"]["rsi14"], 0)
        self.assertEqual(analyze(trend(0))["features"]["rsi14"], 50)

    def test_wilder_rsi_bands_and_macd_line_signal_difference(self):
        up = trend()
        result = analyze(up[:15] + [candle(up[14]["close"] - 1.5)])
        self.assertAlmostEqual(result["features"]["rsi14"], 100 * 6.5 / 8)
        bands = analyze(up[:20])["features"]
        self.assertEqual(bands["bb_middle"], 104.75)
        self.assertAlmostEqual(bands["bb_lower"], 104.75 - 33.25**.5)
        self.assertAlmostEqual(bands["bb_upper"], 104.75 + 33.25**.5)
        # A linear price series has constant MACD 3.5. A single extra 2 USDT
        # move shifts the two averages by their respective smoothing factors.
        info = analyze(up[:34] + [candle(up[34]["close"] + 2)], up, up)
        delta = 2 * (2/13 - 2/27)
        features = info["features"]
        self.assertAlmostEqual(features["macd"], 3.5 + delta)
        self.assertAlmostEqual(features["macd_signal"], 3.5 + delta / 5)
        self.assertAlmostEqual(features["macd_histogram"], delta * 4 / 5)
        self.assertEqual(set(features["points"]), {"daily", "trend_4h", "momentum_1h", "adx", "volume", "separation"})

    def test_filter_overrides_gate_only_new_entries(self):
        up = trend()
        normal = analyze(up, up, up)
        self.assertTrue(normal["entry"])
        for filters in ({"max_atr_pct": normal["features"]["atr_pct"]}, {"min_volume_ratio": 1.01}):
            gated = analyze(up, up, up, filters=filters)
            self.assertFalse(gated["entry"])
            for key in ("direction", "score", "features", "atr", "adx"):
                self.assertEqual(gated[key], normal[key])
        weak = [candle(100 + i % 2) for i in range(60)]
        self.assertFalse(analyze(weak, up, up)["entry"])
        self.assertTrue(analyze(weak, up, up, filters={"min_adx": 0})["entry"])
        self.assertTrue(analyze(up, up, up, filters={"min_adx": 100, "min_volume_ratio": 1})["entry"])

    def test_validate_filter_names_types_ranges_and_independent_defaults(self):
        overrides = {"min_adx": 30}
        merged = validate_filters(overrides)
        self.assertEqual(merged, {"min_adx": 30, "min_volume_ratio": 0.8, "max_atr_pct": 0.08})
        merged["min_adx"] = 90
        self.assertEqual(overrides, {"min_adx": 30})
        self.assertEqual(validate_filters()["min_adx"], 20)
        for invalid in ([], True, "20", {"adx": 20}, {"min_adx": -1}, {"min_adx": 100.01},
                        {"min_volume_ratio": -1}, {"max_atr_pct": 0}, {"max_atr_pct": 1.1}):
            with self.subTest(filters=invalid), self.assertRaises(ValueError):
                analyze([], filters=invalid)
        for key in merged:
            for invalid in (True, None, "1", float("inf"), float("nan"), 10**500):
                with self.subTest(key=key, value=invalid), self.assertRaises(ValueError):
                    validate_filters({key: invalid})

    def test_confirmed_long_and_short_are_symmetric(self):
        for sign, direction in ((1, "long"), (-1, "short")):
            with self.subTest(direction=direction):
                daily = trend(sign * 0.5)
                daily[-1]["volume"] = 150
                intraday = trend(sign * 0.1, INTRADAY_HISTORY)
                result = analyze(daily, intraday, intraday)
                self.assertTrue(result["entry"])
                self.assertEqual(result["direction"], direction)
                self.assertAlmostEqual(result["atr"], 0.5)
                self.assertEqual(result["adx"], 100)
                self.assertEqual(result["score"], sign * 100)
                self.assertAlmostEqual(sum(result["features"]["points"].values()), sign * 100)
                self.assertEqual(result["features"]["volume_ratio"], 1.5)
                self.assertGreater(sign * result["features"]["momentum_1h"], 0)
                self.assertEqual(result["features"]["trend_4h"], direction)

    def test_wilder_smoothing_uses_previous_close_and_direction(self):
        # Every candle is a gap. Fourteen positive changes seed the indicators.
        bars = trend(count=28)
        result = analyze(bars + [candle(bars[-1]["close"] - 1.5)])
        self.assertAlmostEqual(result["atr"], (13 * 0.5 + 1.5) / 14)
        # After the reversal +DM and -DM average 6.5/14 and 1.5/14.
        self.assertAlmostEqual(result["adx"], (13 * 100 + 100 * 5 / 8) / 14)

    def test_intraday_must_confirm_but_cannot_flip_the_daily_direction(self):
        up, down = trend(), trend(-0.5)
        for four_hour, hourly in ((None, up), (up[:19], up), (down, up), (up, None),
                                  (up, up[:3]), (up, down), (up, trend(0)),
                                  (up, up[:-1] + [candle(float("nan"))])):
            result = analyze(up, four_hour, hourly)
            self.assertFalse(result["entry"])
            self.assertEqual(result["direction"], "long")
            self.assertIsNotNone(result["atr"])
        self.assertTrue(analyze(up, up[-20:], up[-4:])["entry"])

    def test_insufficient_history_and_non_trending_markets(self):
        up = trend()
        for n in (0, 19, 20, 27):
            result = analyze(up[:n], up, up)
            self.assertEqual(result["direction"], signal(up[:n]))
            self.assertFalse(result["entry"])
            self.assertIsNone(result["atr"])
        self.assertTrue(analyze(up[:28], up, up)["entry"])
        for bars in (trend(0), [candle(100 + i % 2) for i in range(60)]):
            result = analyze(bars, up, up)
            self.assertFalse(result["entry"])
            self.assertEqual(result["regime"], "横盘震荡")
        result = analyze(up[:-1] + [candle(up[-21]["close"])], up, up)
        self.assertEqual((result["direction"], result["score"], result["entry"]), ("flat", 0, False))

    def test_zero_atr_and_low_adx_have_distinct_reasons(self):
        flat = trend(0)
        for limit in (0, 20):
            info = analyze(flat, flat, flat, filters={"min_adx": limit})
            self.assertFalse(info["entry"])
            self.assertEqual(info["reason"], "日线 ATR 为 0")
        weak = [candle(100 + i % 2) for i in range(60)]
        info = analyze(weak, weak, weak, filters={"min_adx": 25})
        self.assertGreater(info["atr"], 0)
        self.assertEqual(info["reason"], f"日线 ADX {info['adx']:.1f} 低于 25")

    def test_missing_hourly_bars_and_disagreement_have_distinct_reasons(self):
        up, down = trend(), trend(-.5)
        for four, one, reason in ((None, up, "4 小时 K 线数据不完整"), (down, up, "4 小时趋势未确认"),
                                  (up, up[:3], "1 小时 K 线数据不完整"), (up, down, "1 小时近 3 根动量未确认")):
            with self.subTest(reason=reason):
                self.assertEqual(analyze(up, four, one)["reason"], reason)

    def test_extreme_volatility_and_low_or_missing_volume(self):
        up = trend()
        volatile = [dict(b, high=b["close"] + 10, low=b["close"] - 10) for b in up]
        result = analyze(volatile, up, up)
        self.assertEqual(result["regime"], "极端波动")
        self.assertFalse(result["entry"])
        for volume in (None, float("inf"), 0, 79.99):
            result = analyze(up[:-1] + [candle(130, volume)], up, up)
            self.assertFalse(result["entry"])
            self.assertEqual(result["direction"], "long")
            self.assertIn("成交量", result["reason"])
        self.assertTrue(analyze(up[:-1] + [candle(130, 80)], up, up)["entry"])
        self.assertFalse(analyze([dict(b, volume=0) for b in up], up, up)["entry"])

    def test_volume_data_errors_are_distinct_from_low_or_zero_volume(self):
        up = trend()
        for volume, reason in ((None, "成交量数据缺失"), (-1, "成交量数据无效"),
                               (float("nan"), "成交量数据无效"), (float("inf"), "成交量数据无效")):
            for index in (-1, -21):
                with self.subTest(volume=volume, index=index):
                    bars = trend()
                    bars[index]["volume"] = volume
                    info = analyze(bars, up, up, filters={"min_volume_ratio": 0})
                    self.assertFalse(info["entry"])
                    self.assertIsNone(info["features"]["volume_ratio"])
                    period = "最新日线" if index == -1 else "前 20 日中有 1 天"
                    self.assertEqual(info["reason"], period + reason)
        baseline_zero = [dict(b, volume=0) for b in up[:-1]] + [up[-1]]
        info = analyze(baseline_zero, up, up)
        self.assertEqual(info["reason"], "前 20 日成交量均为 0，请核查数据")
        self.assertIsNone(info["features"]["volume_ratio"])
        for volume, ratio in ((56, "0.56"), (79.99, "0.7999")):
            bars = up[:-1] + [candle(130, volume)]
            info = analyze(bars, up, up)
            self.assertEqual(info["reason"], f"成交量为前 20 日均量的 {ratio} 倍，低于 0.8 倍")
            self.assertNotIn("volume_issue", info)
            self.assertTrue(analyze(bars, up, up, filters={"min_volume_ratio": 0})["entry"])

    def test_one_positive_day_suffices_and_latest_zero_is_valid(self):
        up = trend()
        for index in (-21, -2):
            bars = [dict(b, volume=0) for b in up]
            bars[index]["volume"] = 100
            bars[-1]["volume"] = 5
            info = analyze(bars, up, up)
            self.assertEqual(info["features"]["volume_ratio"], 1)
            self.assertTrue(info["entry"])
            bars[-1]["volume"] = 0
            info = analyze(bars, up, up)
            self.assertEqual(info["features"]["volume_ratio"], 0)
            self.assertEqual(info["reason"], "最新日线成交量为 0，低于前 20 日均量的 0.8 倍")
            self.assertNotIn("volume_issue", info)
            self.assertTrue(analyze(bars, up, up, filters={"min_volume_ratio": 0})["entry"])

    def test_history_is_bounded_and_invalid_extras_do_not_suppress_daily_exits(self):
        bars = trend()
        self.assertEqual(analyze([candle(1000)] + bars, bars, bars), analyze(bars, bars, bars))
        closes_only = [{"close": b["close"]} for b in bars]
        result = analyze(closes_only, bars, bars)
        self.assertEqual(result["direction"], "long")
        self.assertFalse(result["entry"])
        self.assertIsNone(result["atr"])

    def test_stop_bounds_and_risk_size_are_independent_of_leverage(self):
        for atr, cap, expected in ((None, .07, .07), (.1, .07, .01), (2, .07, .04),
                                   (5, .07, .07), (.1, .005, .005)):
            self.assertEqual(stop_fraction(dict(atr=atr, close=100), cap), expected)
        # A 0.1% risk budget at a 5% stop limits 1000 USDT of equity to 20 USDT.
        for leverage in (1, 2, 3):
            self.assertEqual(target_notional(1000, leverage, .20, .05, .001), 20)
        self.assertEqual(target_notional(1000, 2, .20, .01, .01), 100)
        self.assertEqual(target_notional(1000, 2, .02, .01, .01), 40)
        self.assertEqual(target_notional(1000, 1, .20, .01, 0), 0)
        self.assertEqual(target_notional(-1, 1, .20, .01, .01), 0)
        for invalid in (None, 0, -1, True, float("nan"), float("inf")):
            with self.assertRaises(ValueError):
                stop_fraction({}, invalid)
            with self.assertRaises(ValueError):
                target_notional(1000, 1, .20, invalid, .01)
