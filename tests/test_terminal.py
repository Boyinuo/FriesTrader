"""Human CLI output stays legible on TTYs and byte-compatible on pipes."""
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
import os
import re
import subprocess
import sys
import unittest
from unittest.mock import patch

import friestrader as app
from scripts import auto_trade, markets, terminal


SGR = re.compile(r"\x1b\[[0-9;]+m")


class Console(StringIO):
    def isatty(self):
        return True


class TerminalTests(unittest.TestCase):
    def test_destination_stream_and_overrides(self):
        with patch.dict(os.environ, {}, clear=True), patch.object(terminal, "_windows_vt", return_value=True), \
                redirect_stdout(StringIO()), redirect_stderr(Console()):
            self.assertFalse(terminal.colors_enabled())
            self.assertTrue(terminal.colors_enabled(sys.stderr))
            os.environ["TERM"] = "dumb"
            self.assertFalse(terminal.colors_enabled(sys.stderr))
            os.environ["FORCE_COLOR"] = "1"
            self.assertTrue(terminal.colors_enabled())
            os.environ["NO_COLOR"] = "1"
            self.assertFalse(terminal.colors_enabled(sys.stderr))
            os.environ["NO_COLOR"] = ""
            os.environ["FORCE_COLOR"] = "0"
            del os.environ["TERM"]
            self.assertFalse(terminal.colors_enabled(sys.stderr))

    def cli(self, *args, color=False):
        output, errors = StringIO(), StringIO()
        env = {"FORCE_COLOR": "1"} if color else {}
        with patch.dict(os.environ, env, clear=True), patch.object(sys, "argv", ["friestrader.py", *args]), \
                redirect_stdout(output), redirect_stderr(errors):
            try:
                status = app.main()
            except SystemExit as exc:
                status = exc.code
        return status, output.getvalue(), errors.getvalue()

    def test_watchlist_labels_include_counts_and_stop_before_symbols(self):
        pairs = ["BTCUSDT", "ETHUSDT"]
        cfg = dict(network="demo", enabled=False, symbols=pairs, inherit_symbols=True)
        with patch.object(app, "load_rules", return_value={"universe": {"symbols": pairs}}), \
                patch.object(auto_trade, "settings", return_value=cfg):
            status, output, errors = self.cli("watchlist", color=True)
            _, plain, _ = self.cli("watchlist")
        self.assertEqual((status, errors), (0, ""))
        self.assertNotIn("\x1b", plain)
        self.assertEqual(SGR.sub("", output), plain)
        lines = output.splitlines()
        self.assertEqual(len(lines), 6)
        for i, (market, code) in enumerate((("现货", 94), ("USDT 永续", 95))):
            self.assertTrue(lines[i*3].startswith(f"\x1b[{code}m{market}\x1b[0m | "))
            self.assertEqual(lines[i*3+1], "\x1b[96m自选（2）\x1b[0m BTCUSDT ETHUSDT")
            self.assertEqual(lines[i*3+2], "\x1b[93m自动交易白名单（2，全部自选）\x1b[0m BTCUSDT ETHUSDT")

    def test_quote_values_are_highlighted_without_modifying_the_response(self):
        args = ("quote", "--market", "linear", "--symbols", "ETHUSDT")
        ticker = dict(lastPrice="100.00", bid1Price="99.99", ask1Price="100.01",
                      markPrice="100", indexPrice="100", fundingRate="-0.002")
        item = dict(symbolType="", lotSizeFilter={"qtyStep": "0.01", "minNotionalValue": "5"})
        with patch.object(markets, "quote", return_value=dict(ticker=ticker, instrument=item)):
            status, output, _ = self.cli(*args, color=True)
            _, plain, _ = self.cli(*args)
        self.assertEqual(status, 0)
        self.assertEqual(SGR.sub("", output), plain)
        self.assertIn("\x1b[96m最新价\x1b[0m \x1b[1;96m100.00\x1b[0m | ", output)
        self.assertIn("\x1b[93m资金费率\x1b[0m \x1b[1;93m-0.002\x1b[0m | ", output)
        self.assertIn("\x1b[1;92m99.99\x1b[0m", output)
        self.assertIn("\x1b[1;91m100.01\x1b[0m", output)
        self.assertIn("\x1b[1;95m0.01\x1b[0m", output)
        self.assertIn("\x1b[1;93m5 USDT\x1b[0m", output)
        self.assertEqual(ticker["lastPrice"], "100.00")

    def test_quote_translates_asset_classes_and_missing_prices(self):
        for kind, label in (("", "加密货币"), ("stock", "美股"), ("commodity", "商品")):
            data = dict(ticker=dict(lastPrice="1.0000", bid1Price="", ask1Price="", fundingRate="0"),
                        instrument=dict(symbolType=kind, lotSizeFilter=dict(qtyStep="0.01", minNotionalValue="5")))
            with self.subTest(kind=kind), patch.object(markets, "quote", return_value=data):
                status, output, errors = self.cli("quote", "--network", "demo", "--market", "linear", "--symbols", "TESTUSDT")
                self.assertEqual((status, errors), (0, ""))
                self.assertIn("Demo 模拟盘 | USDT 永续 | TESTUSDT | 最新价 1.0000 | 买一 — | 卖一 —", output)
                self.assertIn(label + " | 标记价 — | 指数价 — | 资金费率 0 | 数量步长 0.01 | 最低金额 5 USDT", output)

    def test_argument_diagnostics_preserve_cli_option_names(self):
        for args, expected in (
            (("quote",), "缺少必填参数 --symbols"),
            (("auto", "--market", "bad"), "--market 不接受 'bad'"),
            (("auto", "--submit", "demo", "--sync", "demo"), "--sync 不能与 --submit 同用"),
            (("auto", "--daily", "--continuous"), "--continuous 不能与 --daily 同用"),
            (("auto", "--submit", "testnet"), "--submit 不接受 'testnet'"),
            (("auto", "--sync", "testnet"), "--sync 不接受 'testnet'"),
            (("auto", "--market", "linear", "--sync-leverage", "mainnet"), "--sync-leverage 不接受 'mainnet'"),
            (("auto", "--submit", "demo", "--sync-leverage", "demo"), "--sync-leverage 不能与 --submit 同用"),
            (("auto", "--submit", "demo", "--check-positions", "demo"), "--check-positions 不能与 --submit 同用"),
            (("balance", "--network", "testnet"), "--network 不接受 'testnet'"),
            (("quote", "--symbols", "ETHUSDT", "--testnet"), "无法识别的参数 --testnet"),
            (("backtest", "--cash", "bad"), "--cash 需要数字"),
            (("paper", "--market"), "--market 参数值缺失"),
            (("watchlist", "--unknown"), "无法识别的参数 --unknown"),
        ):
            with self.subTest(args=args):
                status, output, err = self.cli(*args)
                self.assertEqual((status, output), (2, ""))
                self.assertIn("参数错误  " + expected, err)
                self.assertNotRegex(err, "usage:|error:|invalid choice|unrecognized arguments")

    def test_quote_defaults_to_demo_and_never_silently_switches_network(self):
        item = dict(instrument={}, ticker=dict(lastPrice="2", ask1Price="2", bid1Price="1"))
        for flags, network in (([], "demo"), (["--network", "mainnet"], "mainnet")):
            with patch.object(markets, "quote", return_value=item) as request:
                status, output, errors = self.cli("quote", "--symbols", "ETHUSDT", *flags)
                self.assertEqual((status, errors), (0, ""))
                request.assert_called_once_with("spot", "ETHUSDT", network=network, allow_empty_book=True)
                self.assertTrue(output.startswith("Demo 模拟盘" if network == "demo" else "主网"))

    def test_gateway_and_local_errors_keep_codes_and_hide_private_arguments(self):
        for exc, expected in (
            (ValueError("Bybit retCode 110007"), "Bybit 错误码 110007"),
            (ValueError("Insufficient available margin"), "可用保证金不足"),
            (ValueError("Rounded notional is below minOrderAmt"), "取整后低于最低下单金额"),
            (ValueError("price must be a positive finite decimal"), "price 必须为有限正数"),
            (subprocess.TimeoutExpired(["command", "private-value"], 20), "外部程序超时（20 秒）"),
            (json.JSONDecodeError("invalid", "private-value", 1), "JSON 格式错误（第 1 行，第 2 列）"),
        ):
            with self.subTest(expected=expected), patch.object(app, "show_watchlist", side_effect=exc):
                status, output, err = self.cli("watchlist")
                self.assertEqual((status, output, err), (1, "", f"运行错误 {expected}\n"))

    def test_signed_amounts_and_missing_values(self):
        with patch.dict(os.environ, {"FORCE_COLOR": "1"}, clear=True):
            for value, expected in (("0.001", "1;92"), ("-0.001", "1;91"), ("-0.00", "90"), (None, "90")):
                text = f"{value} USDT" if value is not None else "—"
                self.assertEqual(terminal.signed_value(text, value), f"\x1b[{expected}m{text}\x1b[0m")
            self.assertEqual(terminal.highlight("N/A", "ask"), "\x1b[90mN/A\x1b[0m")
            os.environ["NO_COLOR"] = "1"
            self.assertEqual(terminal.highlight("0.000100", "quantity"), "0.000100")
            self.assertEqual(terminal.signed_value("-2.3%", -0.023), "-2.3%")

    def test_help_and_errors_are_colored_after_wrapping(self):
        for args, expected in ((("--help",), 0), (("auto", "--help"), 0), (("watchlist", "--unknown"), 2)):
            with self.subTest(args=args):
                status, output, errors = self.cli(*args, color=True)
                _, plain, plain_errors = self.cli(*args)
                self.assertEqual(status, expected)
                self.assertIn("\x1b[95m用法\x1b[0m", output + errors)
                self.assertEqual(SGR.sub("", output), plain)
                self.assertEqual(SGR.sub("", errors), plain_errors)
                if expected:
                    self.assertIn("\x1b[91m", errors)
        with patch.object(app, "show_watchlist", side_effect=ValueError("配置无效")):
            status, output, errors = self.cli("watchlist", color=True)
        self.assertEqual((status, output), (1, ""))
        self.assertEqual(errors, "\x1b[91m运行错误\x1b[0m 配置无效\n")


if __name__ == "__main__":
    unittest.main()
