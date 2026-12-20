"""Terminal styling must preserve trade text, numeric fields and stored data."""
from contextlib import redirect_stdout
from copy import deepcopy
from decimal import Decimal
from io import StringIO
import os
import re
import unittest
from unittest.mock import patch

from scripts import auto_trade, live_ledger, perp_trade, terminal, us_close


ANSI = re.compile(r"\x1b\[[0-9;]*m")


def capture(fn, *args, color=True):
    out = StringIO()
    env = {"FORCE_COLOR": "1"} if color else {}
    with patch.dict(os.environ, env, clear=True), redirect_stdout(out):
        fn(*args)
    return out.getvalue()


class TradeOutputTests(unittest.TestCase):
    def test_market_sections_sort_by_absolute_unrounded_score_without_reordering_orders(self):
        data = {}
        for symbol, kind, score in (
            ("AAPLUSDT", "stock", 68), ("SOLUSDT", "", 0), ("XAUUSDT", "commodity", -81),
            ("XRPUSDT", "", -45), ("ANTUSDT", "stock", 68), ("BTCUSDT", "", 45),
            ("METAUSDT", "stock", -69), ("ETHUSDT", "", -72),
        ):
            item = dict(symbolType=kind, marketRegion="US" if kind == "stock" else "", baseCoin=symbol[:-4])
            analysis = dict(regime="横盘震荡", score=score, adx=18, entry=False, reason="等待确认")
            data[symbol] = dict(instrument=item, mark=Decimal("100.00"), analysis=analysis,
                                direction="long" if score > 0 else "short" if score < 0 else "flat")
        report = dict(day="2026-12-20", session="2026-12-18", market_risk="中", bias_scale=100,
                      stocks=[dict(ticker=t, risk="低", bias=43 if t == "ANT" else 0)
                              for t in ("AAPL", "ANT", "META")])
        perp_trade.apply_research(data, report, {"stop_loss": {"hard_stop_pct": .07}})
        self.assertEqual((data["METAUSDT"]["score"], data["AAPLUSDT"]["score"]), (-48, 48))
        rows = [dict(symbol=s, side="Sell", qty="1", price="100", reduceOnly=True)
                for s in ("AAPLUSDT", "BTCUSDT")]
        notes = dict.fromkeys(data, "hold")
        notes.update({row["symbol"]: "trend_exit" for row in rows})
        args = data, rows, notes
        original = deepcopy(args)
        colored = capture(perp_trade.show, *args)
        plain = capture(perp_trade.show, *args, color=False)
        self.assertEqual(ANSI.sub("", colored), plain)
        self.assertEqual(args, original)
        self.assertEqual(list(data), list(original[0]))
        lines = plain.splitlines()
        sequence = [line.split(" · ")[0] if "个合约" in line else line.split()[0]
                    for line in lines if "个合约" in line or "| 信号" in line]
        self.assertEqual(sequence, ["加密永续", "ETHUSDT", "BTCUSDT", "XRPUSDT", "SOLUSDT",
                                    "美股及商品永续", "ANTUSDT", "XAUUSDT", "METAUSDT", "AAPLUSDT"])
        self.assertEqual(plain.count(" · 4 个合约"), 2)
        self.assertEqual([line.split()[0] for line in lines[-2:]], ["AAPLUSDT", "BTCUSDT"])
        self.assertNotIn("美股日报", plain)
        stocks = [line.split()[0] for i, line in enumerate(lines)
                  if "| 信号" in line and "事件风险" in lines[i + 2]]
        self.assertEqual(stocks, ["ANTUSDT", "METAUSDT", "AAPLUSDT"])
        self.assertEqual({line.split()[0] for line in lines if "止损" in line},
                         {symbol for symbol in data if notes[symbol] == "hold"})
        bars = [line for line in lines if "个合约" in line or line.startswith("─")]
        self.assertEqual(len(bars), 8)
        self.assertEqual(len({terminal.display_width(line) for line in bars}), 1)

    def test_only_present_markets_get_headings_and_missing_metadata_is_not_crypto(self):
        data = {"XAUUSDT": dict(direction="flat", mark=Decimal("3150"), instrument={"symbolType": "commodity"}),
                "XYZUSDT": dict(direction="flat", mark=Decimal("100"), instrument={})}
        output = capture(perp_trade.show, data, [], dict.fromkeys(data, "flat"), color=False)
        self.assertNotIn("加密永续", output)
        self.assertIn("美股及商品永续 · 1 个合约", output)
        self.assertLess(output.index("XAUUSDT"), output.index("未分类"))
        self.assertLess(output.index("未分类"), output.index("XYZUSDT"))

    def test_enhanced_signal_and_stock_research_color_only_the_display(self):
        for regime, score, direction, code in (("上涨趋势", 65, "long", 92),
                                               ("下跌趋势", -65, "short", 91)):
            with self.subTest(regime=regime):
                bias = 78 if score > 0 else -78
                analysis = dict(regime=regime, score=score, adx=25.34, entry=True, reason="已确认")
                screen = dict(ticker="NVDA", bias=bias, risk="中高", block="")
                combined = 69 if score > 0 else -69
                snap = dict(direction=direction, mark=Decimal("120.00"), score=combined,
                            analysis=analysis, stop=.0325, screen=screen)
                args = ({"NVDAUSDT": snap}, [], {"NVDAUSDT": "trend"})
                original = deepcopy(args)
                output = capture(perp_trade.show, *args)
                self.assertIn(f"\x1b[{code}m{regime}\x1b[0m", output)
                for number in (score, combined, bias):
                    self.assertIn(f"\x1b[1;{code}m{number:+d}\x1b[0m", output)
                self.assertIn("\x1b[1;96m25.3\x1b[0m", output)
                self.assertIn("\x1b[94m止损\x1b[0m \x1b[1;91m3.25%\x1b[0m", output)
                self.assertIn("\x1b[38;5;208m中高\x1b[0m", output)
                plain = capture(perp_trade.show, *args, color=False)
                self.assertEqual(ANSI.sub("", output), plain)
                self.assertNotIn("美股日报", plain)
                primary, explanation, scores, _ = plain.splitlines()
                self.assertIn("NVDAUSDT", primary)
                self.assertTrue(primary.endswith("顺势开仓 | 止损 3.25%"))
                self.assertEqual(" ".join(explanation.split()), f"{regime} | 已确认")
                self.assertEqual(" ".join(scores.split()),
                                 f"综合 {combined:+d} | 技术 {score:+d} | 倾向 {bias:+d} | 事件风险 中高 | ADX 25.3")
                self.assertEqual(original, args)

    def test_stop_percent_follows_action_even_when_entry_signal_is_ready(self):
        analysis = dict(regime="上涨趋势", score=65, adx=25, entry=True, reason="已确认")
        snap = dict(direction="long", mark=Decimal("120.00"), score=46, stop=.037, analysis=analysis)
        for note in ("flat", "position or cash limit", "trend_exit", "liquidation_buffer",
                     "stop_loss", "exit cycle", "loss limit", "funding sync failed"):
            with self.subTest(note=note):
                output = capture(perp_trade.show, {"ETHUSDT": snap}, [], {"ETHUSDT": note}, color=False)
                self.assertNotIn("%", output)
                self.assertIn(perp_trade.note_text(note), output.splitlines()[0])

    def test_hold_and_open_stops_align_and_follow_configured_limit(self):
        data = {"ETHUSDT": dict(direction="long", mark=Decimal("120.00"), stop=.037),
                "BTCUSDT": dict(direction="short", mark=Decimal("45000.0"), stop=.15),
                "SOLUSDT": dict(direction="long", mark=Decimal("90"))}
        notes = dict(ETHUSDT="hold", BTCUSDT="trend", SOLUSDT="hold")
        rules = {"stop_loss": {"hard_stop_pct": .12}}
        output = capture(lambda: perp_trade.show(data, [], notes, rules=rules), color=False)
        lines = output.splitlines()
        self.assertTrue(lines[0].endswith("继续持仓 | 止损  3.70%"))
        self.assertTrue(lines[2].endswith("顺势开仓 | 止损 12.00%"))
        self.assertTrue(lines[4].endswith("继续持仓 | 止损 12.00%"))
        self.assertEqual(len({terminal.display_width(line) for line in lines if "止损" in line}), 1)

    def test_columns_follow_terminal_cells_across_symbols_prices_and_reports(self):
        self.assertEqual(terminal.display_width("  \x1b[94m止损\x1b[0m 3.70%"), 12)
        data, notes = {}, {}
        for symbol, ticker, mark, score, adx, stop in (
            ("AAPLUSDT", "AAPL", "339.50", -54, 9.1, .037),
            ("AMDSTOCKUSDT", "AMD", "0.004510", 100, 100, .12),
            ("BTCUSDT", None, "46543.00", 0, None, .07),
        ):
            reason = f"{symbol}行情待确认"
            analysis = dict(regime="横盘震荡", score=score, adx=adx, entry=False, reason=reason)
            snap = dict(direction="short" if score < 0 else "long" if score else "flat",
                        mark=Decimal(mark), score=score, stop=stop, analysis=analysis)
            if ticker:
                snap["screen"] = dict(ticker=ticker, risk="中高" if score > 0 else "中", bias=2, block="")
            data[symbol], notes[symbol] = snap, reason
        args = (data, [], notes)
        plain = capture(perp_trade.show, *args, color=False)
        colored = capture(perp_trade.show, *args)
        self.assertEqual(ANSI.sub("", colored), plain)
        lines = plain.splitlines()[:-1]
        self.assertEqual(len(lines), 11)
        self.assertEqual([i for i, line in enumerate(lines) if line.startswith("─")], [3, 7])
        divider = "─" * terminal.display_width(lines[2])
        self.assertEqual(lines[3], divider)
        self.assertEqual(lines[7], divider)
        self.assertEqual(colored.count(f"\x1b[90m{divider}\x1b[0m"), 2)
        for note in notes.values():
            self.assertEqual(plain.count(note), 1)
        self.assertIn("0.004510", plain)
        self.assertIn("339.50", plain)
        self.assertIn("46543.00", plain)

        def positions(marker):
            return {terminal.display_width(line.split(marker, 1)[0]) for line in lines if marker in line}

        for marker in ("|", "综合", "暂不开仓"):
            self.assertEqual(len(positions(marker)), 1, marker)
        self.assertNotIn("止损", plain)
        self.assertIn("事件风险 中 ", lines[2])
        self.assertIn("事件风险 中高 ", lines[6])
        for marker in ("事件风险", "综合", "ADX"):
            self.assertEqual(terminal.display_width(lines[2].split(marker)[0]),
                             terminal.display_width(lines[6].split(marker)[0]))
        self.assertEqual(" ".join(lines[9].split()), "横盘震荡 | BTCUSDT行情待确认")
        self.assertEqual(" ".join(lines[10].split()), "综合 +0 | 技术 +0 | ADX —")
        self.assertEqual(len(positions("信号") | positions("技术")), 1)
        self.assertEqual(len(positions("标记价") | positions("倾向")), 1)
        self.assertEqual(len({terminal.display_width(line.split(".")[0]) for line in lines if "标记价" in line}), 1)

    def test_no_entry_is_always_plain_while_reasons_keep_their_colors(self):
        reason = "日线 ADX 19.6 低于 20"
        block = "日报提示个股高风险"
        pending = "日报生成中，暂缓新开仓"
        data = {
            "INTCUSDT": dict(direction="flat", mark=Decimal("58.32")),
            "METAUSDT": dict(direction="long", mark=Decimal("714.53"), score=58, stop=.0626,
                             analysis=dict(regime="横盘震荡", score=73, adx=19.6, entry=False, reason=reason),
                             screen=dict(ticker="META", bias=23, risk="中", block="")),
            "NVDAUSDT": dict(direction="long", mark=Decimal("120.00"),
                             screen=dict(ticker="NVDA", risk="高", block=block)),
            "AAPLUSDT": dict(direction="short", mark=Decimal("339.49"),
                             screen=dict(ticker="AAPL", pending=True, block=pending)),
        }
        notes = dict(INTCUSDT="flat", METAUSDT=reason, NVDAUSDT=block, AAPLUSDT=pending)
        colored = capture(perp_trade.show, data, [], notes)
        self.assertEqual(colored.count(" | 暂不开仓\n"), 4)
        self.assertIn("\x1b[93m标记价\x1b[0m", colored)
        self.assertIn("\x1b[93m横盘震荡\x1b[0m", colored)
        self.assertIn("\x1b[94mADX\x1b[0m", colored)
        self.assertNotIn("止损", colored)
        self.assertIn(f" | {reason}\n", colored)
        self.assertIn("\x1b[91m高\x1b[0m\n", colored)
        self.assertNotIn(block, colored)
        self.assertIn(f"\x1b[94m{pending}\x1b[0m", colored)
        plain = capture(perp_trade.show, data, [], notes, color=False)
        self.assertEqual(ANSI.sub("", colored), plain)
        self.assertEqual([i for i, line in enumerate(plain.splitlines()) if line.startswith("─")], [1, 5, 8])

    def test_report_risk_color_without_rank_and_unavailable_coverage(self):
        instrument = dict(symbolType="stock", marketRegion="US", baseCoin="AMDSTOCK")
        for risk, color in (("低", "92"), ("中", "93"), ("中高", "38;5;208"), ("高", "91")):
            report = dict(day="2026-12-20", session="2026-12-18", market_risk="中", bias_scale=100,
                          stocks=[dict(ticker="AMD", risk=risk, bias=6)])
            screen = us_close.screen(instrument, report)
            snap = dict(direction="long", mark=Decimal("510.64"), screen=screen)
            args = ({"AMDSTOCKUSDT": snap}, [], {"AMDSTOCKUSDT": screen["block"] or "hold"})
            with self.subTest(risk=risk):
                output = capture(perp_trade.show, *args)
                self.assertIn(f"\x1b[{color}m{risk}\x1b[0m", output)
                self.assertNotIn("/4)", output)
                self.assertEqual(ANSI.sub("", output), capture(perp_trade.show, *args, color=False))
                if risk == "高":
                    self.assertNotIn("+6", output)
                    self.assertNotIn("日报提示个股高风险", output)
                    self.assertIn("事件风险 高\n", ANSI.sub("", output))
                    self.assertEqual(screen["block"], "日报提示个股高风险")
                else:
                    self.assertIn("+6", output)

        report["market_risk"] = "高"
        for screen in (us_close.screen(instrument, None, pending=True), us_close.screen(instrument, None),
                       us_close.screen(instrument, report)):
            snap = dict(direction="long", mark=Decimal(20), screen=screen)
            args = ({"AMDSTOCKUSDT": snap}, [], {"AMDSTOCKUSDT": screen["block"]})
            output = capture(perp_trade.show, *args)
            self.assertNotIn("/4)", output)
            self.assertRegex(ANSI.sub("", output), r"事件风险 +—")
            self.assertIn(f"\x1b[{94 if screen.get('pending') else 91}m{screen['block']}\x1b[0m", output)

    def test_three_stock_lines_fit_in_80_columns_and_wrap_between_fields_when_narrow(self):
        reason = "成交量为前 20 日均量的 0.56 倍，低于 0.8 倍"
        snap = dict(direction="short", mark=Decimal("339.50"), score=-100, stop=.037,
                    analysis=dict(regime="下跌趋势", score=-100, adx=100, entry=False, reason=reason),
                    screen=dict(ticker="AMD", bias=-100, risk="中高", block=""))
        for cols in (80, 52):
            with self.subTest(cols=cols), patch.dict(os.environ, {"NO_COLOR": "1", "FORCE_COLOR": "1"}), \
                    redirect_stdout(StringIO()) as out, patch.object(out, "isatty", return_value=True), \
                    patch("shutil.get_terminal_size", return_value=os.terminal_size((cols, 24))):
                perp_trade.show({"AMDSTOCKUSDT": snap}, [], {"AMDSTOCKUSDT": "hold"})
                text = out.getvalue()
                self.assertNotIn("\x1b", text)
                self.assertTrue(all(terminal.display_width(line) <= cols for line in text.splitlines()))
                self.assertIn("综合 -100", text)
                self.assertIn("技术 -100", text)
                self.assertIn("ADX 100.0", text)
                self.assertIn("倾向 -100", text)
                if cols == 80:
                    self.assertEqual(len(text.splitlines()), 4)
                    first, second, third, _ = text.splitlines()
                    self.assertTrue(first.endswith("继续持仓 | 止损 3.70%"))
                    self.assertEqual(" ".join(second.split()), "下跌趋势 | " + reason)
                    self.assertTrue(third.lstrip().startswith("综合 -100"))
                else:
                    self.assertIn("继续持仓\n    止损 3.70%", text)
                    self.assertIn("下跌趋势\n    " + reason, text)

    def test_separator_leaves_room_at_right_edge_in_a_narrow_terminal(self):
        data = {symbol: dict(direction="flat", mark=Decimal("123.40")) for symbol in ("INTCUSDT", "METAUSDT")}
        out = StringIO()
        with patch.dict(os.environ, {"NO_COLOR": "1"}), redirect_stdout(out), \
                patch.object(out, "isatty", return_value=True), \
                patch("shutil.get_terminal_size", return_value=os.terminal_size((36, 24))):
            perp_trade.show(data, [], dict.fromkeys(data, "flat"))
        self.assertEqual([s for s in out.getvalue().splitlines() if s.startswith("─")], ["─" * 35])

    def test_volume_gap_appears_once_even_when_adx_is_low(self):
        for weak in (False, True):
            with self.subTest(weak=weak):
                prices = [100 + (i % 2 if weak else i) for i in range(60)]
                bars = [dict(close=p, high=p, low=p, volume=100) for p in prices]
                del bars[-2]["volume"]
                info = perp_trade.analyze(bars, bars, bars)
                snap = dict(direction=info["direction"], mark=Decimal(150), analysis=info, score=info["score"])
                args = ({"BTCUSDT": snap}, [], {"BTCUSDT": info["reason"]})
                output = capture(perp_trade.show, *args, color=False)
                self.assertEqual(output.count("成交量数据缺失"), 1)
                primary, reason, scores, _ = output.splitlines()
                self.assertTrue(primary.endswith("暂不开仓"))
                self.assertTrue(reason.endswith(" | 前 20 日中有 1 天成交量数据缺失"))
                self.assertEqual("日线 ADX" in reason, weak)
                self.assertTrue(scores.lstrip().startswith("综合 "))

    def test_missing_data_and_blocked_stock_are_distinguishable(self):
        reason, block = "小时线不可用，暂停开仓", "日报提示个股高风险"
        snap = dict(direction="flat", mark=Decimal(20), score=0, stop=.07,
                    analysis=dict(regime="数据不足", score=0, adx=None, entry=False, reason=reason),
                    screen=dict(ticker="NVDA", block=block))
        args = ({"NVDAUSDT": snap}, [], {"NVDAUSDT": block})
        output = capture(perp_trade.show, *args)
        self.assertEqual(output.count("\x1b[90m+0\x1b[0m"), 2)
        self.assertIn("\x1b[90m—\x1b[0m", output)
        self.assertIn(f" | {reason} | ", output)
        self.assertIn(f"\x1b[91m{block}\x1b[0m", output)
        self.assertEqual(ANSI.sub("", output), capture(perp_trade.show, *args, color=False))

    def test_cycle_header_leaves_date_leverage_and_spacing_intact(self):
        for args, expected in (
            (("demo", "2026-10-31", False, "spot"),
             "[Demo 模拟盘] 2026-10-31 UTC | 公开预览 | 现货 限价 IOC\n"),
            (("mainnet", "2026-10-31", True, "linear", 2),
             "[主网] 2026-10-31 UTC | 提交订单 | USDT 永续 2倍 限价 IOC\n"),
        ):
            with self.subTest(market=args[3]):
                output = capture(auto_trade.show_cycle_header, *args)
                self.assertIn("\x1b[", output)
                self.assertIn(" 2026-10-31 UTC | ", output)
                if args[3] != "spot":
                    self.assertIn("\x1b[1;94m2倍\x1b[0m 限价 IOC", output)
                self.assertEqual(ANSI.sub("", output), expected)
                self.assertEqual(capture(auto_trade.show_cycle_header, *args, color=False), expected)

    def test_signals_and_actions_highlight_preformatted_values(self):
        data = {"ETHUSDT": {"direction": "long", "mark": Decimal("25.00")}}
        rows = [dict(symbol="ETHUSDT", qty="0.25", price="25.00", side="Buy", reduceOnly=False)]
        notes = {"ETHUSDT": "trend"}
        expected = ("ETHUSDT | 信号 看多 | 标记价 25.00 | 顺势开仓\n"
                    "  ETHUSDT 开多 0.25 @ 25.00 | 6.2500 USDT\n")
        output = capture(perp_trade.show, data, rows, notes)
        self.assertEqual(ANSI.sub("", output), expected)
        self.assertIn(" \x1b[1;95m0.25\x1b[0m @ \x1b[1;96m25.00\x1b[0m | \x1b[1;93m6.2500 USDT\x1b[0m\n", output)
        self.assertIn(" \x1b[1;96m25.00\x1b[0m | 顺势开仓\n", output)
        for token in ("ETHUSDT", "信号", "看多", "标记价", "开多"):
            self.assertRegex(output, rf"\x1b\[[0-9;]+m{token}\x1b\[0m")
        self.assertEqual(capture(perp_trade.show, data, rows, notes, color=False), expected)

    def test_side_and_reduce_only_distinguish_open_and_close_without_editing_orders(self):
        for side, reduce_only, text in (("Buy", False, "开多"), ("Sell", False, "开空"),
                                        ("Buy", True, "平空"), ("Sell", True, "平多")):
            with self.subTest(text=text):
                row = dict(symbol="BTCUSDT", qty="0.001", price="47123.60", side=side, reduceOnly=reduce_only)
                previous = row.copy()
                output = capture(perp_trade.show, {}, [row], {})
                self.assertEqual(ANSI.sub("", output), f"  BTCUSDT {text} 0.001 @ 47123.60 | 47.12360 USDT\n")
                self.assertEqual(row, previous)

    def test_order_batch_aligns_actions_and_amounts_without_rounding(self):
        orders = [dict(symbol="AMDSTOCKUSDT", qty="1.20", price="510.64", side="Buy", reduceOnly=False),
                  dict(symbol="BTCUSDT", qty="0.002", price="46543.00", side="Sell", reduceOnly=True)]
        original = deepcopy(orders)
        plain = capture(perp_trade.show, {}, orders, {}, color=False)
        self.assertEqual(plain, ANSI.sub("", capture(perp_trade.show, {}, orders, {})))
        first, second = plain.splitlines()
        self.assertEqual(first.index("开多"), second.index("平多"))
        for marker in ("@", "|", "USDT"):
            self.assertEqual(first.rindex(marker), second.rindex(marker))
        self.assertIn("612.7680 USDT", first)
        self.assertIn("93.08600 USDT", second)
        self.assertEqual(orders, original)

    def test_missing_quotes_keep_machine_notes_and_skip_symbol_once(self):
        data = {"AAPLUSDT": {"direction": "flat", "mark": Decimal("330.68")}}
        original = "No two-sided order book. Cannot submit an IOC."
        notes = {"AAPLUSDT": original}
        output = capture(perp_trade.show, data, [], notes)
        self.assertEqual(ANSI.sub("", output), "AAPLUSDT | 信号 观望 | 标记价 330.68 | 买卖盘不全，跳过\n"
                         "没有符合条件的订单。\n")
        self.assertEqual(notes, {"AAPLUSDT": original})
        error = perp_trade.InsufficientHistory("AMZNUSDT 2026-12-18 缺少日线")
        output = capture(auto_trade.show_skipped, "跳过未持仓合约", "AMZNUSDT", error)
        self.assertEqual(ANSI.sub("", output), "跳过未持仓合约 AMZNUSDT | 2026-12-18 缺少日线\n")

    def test_spot_order_values_keep_trailing_zeros_and_fixed_notional(self):
        row = {"qty": "0.00000020", "price": "0.1000"}
        value = Decimal("2.0000E-8")
        with patch.dict(os.environ, {"FORCE_COLOR": "1"}, clear=True):
            output = auto_trade.order_values(row, value)
        self.assertEqual(output, "\x1b[1;95m0.00000020\x1b[0m @ \x1b[1;96m0.1000\x1b[0m "
                                 "| \x1b[1;93m0.000000020000 USDT\x1b[0m")
        with patch.dict(os.environ, {"NO_COLOR": "1", "FORCE_COLOR": "1"}, clear=True):
            self.assertEqual(auto_trade.order_values(row, value), ANSI.sub("", output))
        self.assertEqual(row, {"qty": "0.00000020", "price": "0.1000"})

    @patch.object(live_ledger, "gateway", side_effect=AssertionError("No private requests"))
    @patch.object(live_ledger, "save")
    @patch.object(live_ledger, "settle")
    def test_settlement_color_never_enters_ledger(self, settle, save, gateway):
        for status, text, role in (("Filled", "已成交", 92), ("Rejected", "已拒绝", 91), ("Cancelled", "已撤单", 93),
                                   ("PartiallyFilledCanceled", "部分成交，余单已撤", 93), ("Deactivated", "已失效", 93)):
            with self.subTest(status=status):
                row = dict(symbol="ETHUSDT", status="Pending", orderLinkId="local-id")
                filled = "0.5" if status in ("Filled", "PartiallyFilledCanceled") else "0"
                settle.side_effect = lambda _book, order: order.update(status=status, filled=filled)
                book = {"network": "demo", "orders": [row]}
                output = capture(live_ledger.sync, None, book)
                self.assertEqual(ANSI.sub("", output), f"ETHUSDT {text} | 成交数量 {filled} | local-id\n")
                self.assertIn(f"\x1b[{role}m{text}\x1b[0m", output)
                self.assertIn(f"\x1b[1;95m{filled}\x1b[0m | local-id\n", output)
                self.assertEqual(row, dict(symbol="ETHUSDT", status=status, orderLinkId="local-id", filled=filled))
                save.assert_called_with(None, book)
        gateway.assert_not_called()


if __name__ == "__main__":
    unittest.main()
