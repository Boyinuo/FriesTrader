"""Terminal styling must preserve trade text, numeric fields and stored data."""
from contextlib import redirect_stdout
from decimal import Decimal
from io import StringIO
import os
import re
import unittest
from unittest.mock import patch

from scripts import auto_trade, live_ledger, perp_trade


ANSI = re.compile(r"\x1b\[[0-9;]*m")


def capture(fn, *args, color=True):
    out = StringIO()
    env = {"FORCE_COLOR": "1"} if color else {}
    with patch.dict(os.environ, env, clear=True), redirect_stdout(out):
        fn(*args)
    return out.getvalue()


class TradeOutputTests(unittest.TestCase):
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
