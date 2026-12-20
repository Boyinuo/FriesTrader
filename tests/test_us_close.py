"""Offline coverage of the shared US close job and its stock-only decision boundary."""
from contextlib import ExitStack, redirect_stdout
from datetime import date, datetime, timedelta, timezone
from io import StringIO
import json
import os
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import call, patch

from scripts import us_close


DAY = date(2025, 3, 8)  # Saturday in Beijing, Friday's latest completed US session.
LINK = "https://news.example.com/market"
STOCK = dict(symbolType="stock", marketRegion="US", baseCoin="XYZSTOCK")


def report(day=DAY):
    sections = {f"s{i}": f"第 {i} 节正文。[来源]({LINK})" for i in range(16)}
    return dict(day=day.isoformat(), session="2025-03-07", market_risk="中", bias_scale=100,
                sections=sections, stocks=[dict(ticker="XYZ", risk="中高", bias=-63,
                                               source=LINK, reason="示例财报数据")])


class ReportTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(TemporaryDirectory()))
        self.folder = self.root / "us-close"
        self.cache = self.folder / f"{DAY}.json"
        self.markdown = self.folder / f"{DAY}.md"
        self.output = stack.enter_context(redirect_stdout(StringIO()))
        stack.enter_context(patch("friestrader.codex_cmd", return_value="fake-codex"))
        self.cli = stack.enter_context(patch("subprocess.run", side_effect=AssertionError("Unexpected CLI")))

    def test_isolated_web_research_schema_and_real_json_roundtrip(self):
        linear = self.root / "linear"
        linear.mkdir()
        rules = dict(universe=dict(symbols=["XYZSTOCKUSDT", "XYZUSDT", "unsafe-code!"]),
                     hidden="private-setting")
        (linear / "risk_rules.json").write_text(json.dumps(rules), encoding="utf-8-sig")
        (linear / "paper_account.json").write_text("private-position", encoding="utf-8")

        def fake(args, **kwargs):
            self.assertEqual(args[:2], ["fake-codex", "exec"])
            self.assertEqual(args[-1], "-")
            self.assertEqual(args[args.index("--sandbox") + 1], "read-only")
            for flag in ("--skip-git-repo-check", "--ephemeral", "--no-subagents",
                         "--ignore-user-config", "--strict-config", 'web_search="live"'):
                self.assertIn(flag, args)
            disabled = {b for a, b in zip(args, args[1:]) if a == "--disable"}
            self.assertTrue({"apps", "plugins", "hooks", "shell_tool"} <= disabled)
            self.assertFalse(any(k.upper().startswith("BYBIT_") for k in kwargs["env"]))
            self.assertEqual(kwargs["timeout"], us_close.TIMEOUT)
            schema = Path(args[args.index("--output-schema") + 1])
            self.assertEqual(schema.parent, Path(kwargs["cwd"]))
            self.assertNotEqual(schema.parent, self.root)
            spec = json.loads(schema.read_bytes())
            self.assertEqual(spec, us_close.SCHEMA)
            self.assertIn("bias_scale", spec["required"])
            self.assertEqual(spec["properties"]["bias_scale"], dict(type="integer", enum=[100]))
            self.assertEqual(spec["properties"]["stocks"]["items"]["properties"]["bias"],
                             dict(type="integer", minimum=-100, maximum=100))
            prompt = kwargs["input"].decode("utf-8")
            for text in (str(DAY), "08:00", '["XYZ"]', "SIVE", "暂无可靠数据", "市场宽度与参与度",
                         "bias_scale 固定为 100", "bias 为 -100 到 +100 的整数", "可核实证据独立判断",
                         "允许使用非整十的分值", "禁止先按十分制打分再放大"):
                self.assertIn(text, prompt)
            for text in ("unsafe-code", "private-setting", "private-position", "private-key"):
                self.assertNotIn(text, prompt)
            final = Path(args[args.index("--output-last-message") + 1])
            self.assertEqual(final.parent, schema.parent)
            final.write_text(json.dumps(report(), ensure_ascii=False), encoding="utf-8")
            return subprocess.CompletedProcess(args, 0, b"non-JSON progress")

        self.cli.side_effect = fake
        with patch.dict(os.environ, {"BYBIT_API_KEY": "private-key", "bybit_secret": "secret"}, clear=True):
            self.assertEqual(us_close.ensure(self.root, DAY), report())
        self.cli.assert_called_once()
        self.assertFalse(Path(self.cli.call_args.kwargs["cwd"]).exists())
        self.assertEqual(json.loads(self.cache.read_bytes()), report())
        text = self.markdown.read_text(encoding="utf-8")
        self.assertEqual(re.findall(r"^## ([0-9]+)\. ", text, re.M), [str(i) for i in range(16)])
        for expected in ("2025-03-07", "2025-03-08 08:00", "XYZ", "示例财报数据", LINK,
                         "倾向分范围为 −100 至 +100", "**XYZ** · -63 · 风险中高"):
            self.assertIn(expected, text)

    @patch("scripts.us_close._generate", side_effect=[report(), ValueError("offline")])
    def test_status_colors_do_not_leak_into_reports(self, generate):
        with patch.dict(os.environ, FORCE_COLOR="1", NO_COLOR=""):
            us_close.ensure(self.root, DAY)
            us_close.ensure(self.root, DAY)
            self.assertIsNone(us_close.for_trading(self.root, DAY + timedelta(days=1)))
        output = self.output.getvalue()
        for code, text in ((94, "正在生成美股收盘日报"), (92, "已保存美股收盘日报"),
                           (94, "已复用美股收盘日报"), (91, "美股日报不可用"), (93, "暂停美股新仓")):
            self.assertIn(f"\x1b[{code}m{text}\x1b[0m", output)
        self.assertEqual(json.loads(self.cache.read_bytes()), report())
        self.assertEqual(self.markdown.read_text(encoding="utf-8"), us_close.render(report()))
        self.assertNotIn("\x1b", us_close.render(report()))
        with patch.dict(os.environ, FORCE_COLOR="1", NO_COLOR="1"), redirect_stdout(StringIO()) as plain:
            us_close.ensure(self.root, DAY)
        self.assertEqual(plain.getvalue(), f"已复用美股收盘日报 | {self.markdown}\n")

    def test_session_and_payload_are_strictly_validated(self):
        good = report()
        self.assertEqual(us_close.validate(good, DAY), good)
        # Friday is also valid when the report is generated Monday morning in China.
        monday = DAY + timedelta(days=2)
        us_close.validate(report(monday), monday)
        parts = good["sections"]
        for patch_data in (dict(day="2025-03-07"), dict(session="2025-03-10"), dict(session="2025-03-06"),
                           dict(session="2025-03-01"), dict(session="2025-02-28"),
                           dict(session="20250307"), dict(market_risk="未知"),
                           dict(order="buy"), dict(sections={"s0": LINK}),
                           dict(sections=dict(parts, s9=" ")), dict(sections=dict(parts, s8="![image](x)")),
                           dict(sections=dict(parts, s8="<script>evil</script>")),
                           dict(sections={key: "无来源" for key in parts}),
                           dict(stocks=good["stocks"] * 2)):
            with self.subTest(fields=list(patch_data)), self.assertRaises(ValueError):
                us_close.validate(dict(good, **patch_data), DAY)
        for bad in (dict(ticker="bad name"), dict(bias=True), dict(bias=101), dict(bias=-101),
                    dict(bias=1.5), dict(risk="极高"), dict(source="file:///tmp/a"),
                    dict(source="https://key@example.com"), dict(reason="\x1b[31m"), dict(side="Buy")):
            with self.subTest(stock=bad), self.assertRaises(ValueError):
                us_close.validate(dict(good, stocks=[dict(good["stocks"][0], **bad)]), DAY)

    def test_native_bias_including_small_scores_reaches_screen_and_markdown_unchanged(self):
        data = report()
        for score in (-100, -11, -6, 0, 6, 37, 100):
            with self.subTest(score=score):
                data["stocks"][0]["bias"] = score
                checked = us_close.validate(data, DAY)
                self.assertEqual(us_close.screen(STOCK, checked)["bias"], score)
                self.assertIn(f"**XYZ** · {score:+d} ·", us_close.render(checked))
        for scale in (10, 100.0, True, None, "100"):
            with self.subTest(scale=scale), self.assertRaises(us_close.ReportError):
                us_close.validate(dict(data, bias_scale=scale), DAY)

    def test_generated_report_without_explicit_scale_is_rejected(self):
        data = report()
        del data["bias_scale"]
        data["stocks"][0]["bias"] = 6
        with self.assertRaises(us_close.ReportError):
            us_close.validate(data, DAY)
        with patch.object(us_close, "_generate", return_value=data) as generate:
            self.assertIsNone(us_close.for_trading(self.root, DAY))
            self.assertIsNone(us_close.for_trading(self.root, DAY))
            generate.assert_called_once_with(self.root, DAY)
        self.assertFalse(self.cache.exists())
        self.assertFalse(self.markdown.exists())

    @patch("scripts.us_close._generate")
    def test_old_scale_cache_requires_explicit_reassessment_and_is_never_rescaled(self, generate):
        self.folder.mkdir()
        old = report()
        del old["bias_scale"]
        old["stocks"][0]["bias"] = -6
        archived = json.dumps(old).encode()
        self.cache.write_bytes(archived)
        (self.folder / f"{DAY}.attempt").write_text("done", encoding="ascii")
        with self.assertRaisesRegex(us_close.ReportError, "旧版十分制日报.*report --retry 重新评估"):
            us_close.ensure(self.root, DAY)
        self.assertFalse(self.markdown.exists())
        self.markdown.write_bytes(b"old report")
        self.assertIsNone(us_close.for_trading(self.root, DAY))
        self.assertIn("旧版十分制日报", self.output.getvalue())
        self.assertEqual(self.output.getvalue().count("report --retry"), 1)
        self.assertEqual(self.cache.read_bytes(), archived)
        self.assertEqual(self.markdown.read_bytes(), b"old report")
        generate.assert_not_called()

        generate.return_value = report()
        self.assertEqual(us_close.ensure(self.root, DAY, retry=True), report())
        self.assertEqual(json.loads(self.cache.read_bytes()), report())
        self.assertEqual(self.markdown.read_text(encoding="utf-8"), us_close.render(report()))
        self.assertEqual(us_close.for_trading(self.root, DAY), report())
        self.assertEqual(us_close.ensure(self.root, DAY, retry=True), report())
        generate.assert_called_once_with(self.root, DAY)

    def test_screen_only_affects_verified_us_stocks(self):
        for item in (dict(symbolType=""), dict(symbolType="commodity"), dict(STOCK, marketRegion="HK")):
            self.assertIsNone(us_close.screen(item, report()))
            self.assertIsNone(us_close.screen(item, None))
        for item in (STOCK, dict(STOCK, underlyingTicker="XYZ", baseCoin="OTHER")):
            result = us_close.screen(item, report())
            self.assertEqual((result["ticker"], result["bias"], result["risk"]), ("XYZ", -63, "中高"))
            self.assertFalse(result["block"])
            self.assertTrue({"side", "qty", "leverage"}.isdisjoint(result))
        high = report()
        high["stocks"][0]["risk"] = "高"
        for data in (None, dict(report(), market_risk="高"), high, dict(report(), stocks=[])):
            self.assertTrue(us_close.screen(STOCK, data)["block"])

    @patch("scripts.us_close._generate")
    def test_shared_cache_regenerates_missing_markdown_without_cli_and_rolls_over(self, generate):
        generate.side_effect = lambda root, day: report(day)
        us_close.ensure(self.root, DAY)
        original = self.markdown.read_bytes()
        self.markdown.unlink()
        self.assertEqual(us_close.for_trading(self.root, DAY), report())
        self.assertEqual(self.markdown.read_bytes(), original)
        self.assertEqual(us_close.ensure(self.root, DAY, retry=True), report())
        tomorrow = DAY + timedelta(days=1)
        self.assertEqual(us_close.ensure(self.root, tomorrow), report(tomorrow))
        self.assertEqual(generate.call_args_list, [call(self.root, DAY), call(self.root, tomorrow)])

    @patch("scripts.us_close._generate")
    def test_invalid_cache_never_reaches_trading_and_requires_manual_retry(self, generate):
        generate.return_value = report()
        us_close.ensure(self.root, DAY)
        self.cache.write_text(json.dumps(dict(report(), day="2000-01-01")), encoding="utf-8")
        self.assertIsNone(us_close.for_trading(self.root, DAY))
        generate.assert_called_once()
        self.assertEqual(us_close.ensure(self.root, DAY, retry=True), report())
        self.assertEqual(json.loads(self.cache.read_bytes()), report())
        self.assertEqual(generate.call_count, 2)

    def test_failed_attempt_is_not_repeated_and_cli_output_is_not_leaked(self):
        self.cli.side_effect = [subprocess.CompletedProcess([], 1, b"private-error", b"private-error"),
                                subprocess.CompletedProcess([], 0, b"not-json"),
                                subprocess.TimeoutExpired("codex", us_close.TIMEOUT),
                                subprocess.CompletedProcess([], 0, json.dumps(report()).encode())]
        self.assertIsNone(us_close.for_trading(self.root, DAY))
        self.assertIsNone(us_close.for_trading(self.root, DAY))
        self.cli.assert_called_once()
        diagnostic = self.folder / f"{DAY}.error.txt"
        self.assertIn("代码 1", diagnostic.read_text(encoding="utf-8"))
        self.assertNotIn("private-error", diagnostic.read_text(encoding="utf-8"))
        self.assertIn("当日生成失败", self.output.getvalue())
        self.assertNotIn("private-error", self.output.getvalue())
        for error, expected in ((ValueError, "JSON 无法解析"), (subprocess.TimeoutExpired, "超时")):
            with self.assertRaises(error):
                us_close.ensure(self.root, DAY, retry=True)
            self.assertIn(expected, diagnostic.read_text(encoding="utf-8"))
            self.assertIsNone(us_close.for_trading(self.root, DAY))
            self.assertFalse(self.cache.exists())
            self.assertFalse(self.markdown.exists())
        self.assertEqual(us_close.ensure(self.root, DAY, retry=True), report())
        self.assertFalse(diagnostic.exists())
        self.assertEqual(self.cli.call_count, 4)

    def test_invalid_report_identifies_section_without_saving_raw_content(self):
        data = report()
        data["sections"]["s14"] = "<script>private-detail</script>"
        with patch.object(us_close, "_generate", return_value=data):
            self.assertIsNone(us_close.for_trading(self.root, DAY))
        text = (self.folder / f"{DAY}.error.txt").read_text(encoding="utf-8")
        self.assertIn("第 14 节", text)
        self.assertNotIn("private-detail", text + self.output.getvalue())

    def test_old_failed_marker_gives_explanation_without_an_automatic_retry(self):
        self.folder.mkdir()
        (self.folder / f"{DAY}.attempt").write_text("failed", encoding="ascii")
        self.assertIsNone(us_close.for_trading(self.root, DAY))
        self.assertIn("上次未记录具体原因", self.output.getvalue())
        self.cli.assert_not_called()

    @patch("scripts.us_close._generate")
    def test_concurrent_lookups_share_one_job_and_retry_cannot_steal_it(self, generate):
        entered, release = Event(), Event()

        def block(root, day):
            entered.set()
            self.assertTrue(release.wait(5))
            return report(day)

        generate.side_effect = block
        first = us_close.start(self.root, DAY)
        try:
            self.assertTrue(entered.wait(5))
            self.assertIs(first, us_close.start(self.root, DAY))
            for retry in (False, True):
                with self.assertRaises(ValueError):
                    us_close.ensure(self.root, DAY, retry=retry)
        finally:
            release.set()
            first.result(timeout=5)
        self.assertEqual(first.result(), report())
        generate.assert_called_once_with(self.root, DAY)

    @patch("scripts.us_close.time.sleep")
    def test_separate_process_joins_running_report_and_never_restarts_it(self, sleep):
        self.folder.mkdir()
        marker = self.folder / f"{DAY}.attempt"
        marker.write_text("running", encoding="ascii")

        def complete(_):
            self.cache.write_text(json.dumps(report()), encoding="utf-8")
            marker.write_text("done", encoding="ascii")

        sleep.side_effect = complete
        self.assertEqual(us_close.for_trading(self.root, DAY), report())
        self.cli.assert_not_called()
        self.assertTrue(self.markdown.exists())
        sleep.assert_called_once()

    @patch("scripts.us_close.time.sleep")
    @patch("scripts.us_close.for_trading")
    def test_daily_changes_batch_at_utc_midnight(self, trading, sleep):
        before = datetime(2025, 3, 8, 23, 59, 59, tzinfo=timezone.utc)
        midnight = before + timedelta(seconds=1)
        trading.side_effect = [None, KeyboardInterrupt()]
        with patch.object(us_close, "datetime", wraps=datetime) as clock:
            clock.now.side_effect = [before, before, midnight, midnight]
            with self.assertRaises(KeyboardInterrupt):
                us_close.run(self.root, daily=True)
        self.assertEqual(trading.call_args_list, [call(self.root, DAY), call(self.root, midnight.date())])
        sleep.assert_called_once_with(1)


if __name__ == "__main__":
    unittest.main()
