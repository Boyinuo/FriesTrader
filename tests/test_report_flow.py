"""One isolated batch for the paper, public preview and both private execution paths."""
from concurrent.futures import Future
from contextlib import ExitStack, redirect_stdout
from datetime import datetime, timedelta, timezone
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import friestrader as app
from scripts import auto_trade, live_ledger, markets, perp_trade, us_close


class DailyIntegrationTests(unittest.TestCase):
    def test_slow_report_releases_lock_and_rechecks_stop_before_market_access(self):
        with TemporaryDirectory() as tmp, ExitStack() as stack:
            root = Path(tmp) / "state"
            output = stack.enter_context(redirect_stdout(io.StringIO()))
            stack.enter_context(patch.object(app, "STATE", root))
            stack.enter_context(patch.object(app, "init_credentials"))
            stack.enter_context(patch("subprocess.run", side_effect=AssertionError("CLI")))
            stack.enter_context(patch("scripts.market_data.urlopen", side_effect=AssertionError("network")))
            stack.enter_context(patch.object(live_ledger, "gateway", side_effect=AssertionError("gateway")))
            app.init_legacy()

            class DelayedReport(Future):
                def result(inner, timeout=None):
                    self.assertFalse((root / "running.lock").exists())
                    (root / "AUTO_STOP").touch()
                    inner.set_result(None)
                    return super().result(timeout)

            job = DelayedReport()
            stack.enter_context(patch.object(us_close, "start", return_value=job))
            stack.enter_context(patch("sys.argv", ["friestrader.py", "auto", "--market", "linear"]))
            self.assertEqual(app.main(), 0)
            self.assertTrue(job.done())
            self.assertIn("AUTO_STOP", output.getvalue())

    def test_stock_screen_reused_across_commands_and_both_networks(self):
        now = datetime(2026, 12, 20, 1, 15, tzinfo=timezone.utc)
        symbol = "NVDAUSDT"
        result = dict(day="2026-12-20", session="2026-12-18", market_risk="中", bias_scale=100,
                      sections={f"s{i}": "虚构测试数据 [来源](https://example.com/close)" for i in range(16)},
                      stocks=[dict(ticker="NVDA", risk="高", bias=74, reason="测试",
                                   source="https://example.com/event")])
        bars = [dict(close=100-i, high=101-i, low=99-i, volume=100,
                     date=(now.date()-timedelta(days=i+1)).isoformat()) for i in reversed(range(60))]
        tick = dict(markPrice="100", indexPrice="100", fundingRate="0", bid1Price="99.99", ask1Price="100")
        item = dict(symbolType="stock", marketRegion="US", baseCoin="NVDA")
        output = io.StringIO()
        with ExitStack() as stack:
            root = Path(stack.enter_context(TemporaryDirectory())) / "state"
            stack.enter_context(redirect_stdout(output))
            stack.enter_context(patch.object(app, "STATE", root))
            stack.enter_context(patch.object(app, "init_credentials"))
            for module in (app, us_close):
                clock = stack.enter_context(patch.object(module, "datetime", wraps=datetime))
                clock.now.return_value = now
            stack.enter_context(patch.object(auto_trade, "utcnow", return_value=now))
            for guard in ("subprocess.run", "scripts.market_data.urlopen", "scripts.live_ledger.gateway",
                          "scripts.live_ledger.submit"):
                stack.enter_context(patch(guard, side_effect=AssertionError(guard)))
            generate = stack.enter_context(patch.object(us_close, "_generate", return_value=result))
            stack.enter_context(patch.object(perp_trade, "load_bars", return_value={symbol: bars}))
            hours = stack.enter_context(patch.object(perp_trade, "load_recent_windows", return_value=(bars, bars)))
            stack.enter_context(patch.object(markets, "quote", return_value=dict(instrument=item, ticker=tick)))
            stack.enter_context(patch.object(perp_trade, "check_position", return_value=None))
            stack.enter_context(patch.object(live_ledger, "load_book", side_effect=lambda *a, **k:
                                dict(allocation="1000", market="linear", orders=[], last_cycle=None, keyId=None)))
            stack.enter_context(patch.object(live_ledger, "save"))
            stack.enter_context(patch.object(live_ledger, "sync"))
            app.init_legacy()
            state = root / "linear"
            path = state / "risk_rules.json"
            rules = json.loads(path.read_bytes())
            rules["universe"]["symbols"] = [symbol]
            path.write_text(json.dumps(rules), encoding="utf-8")
            cfg = json.loads((state / "auto.json").read_bytes())

            def invoke(*argv):
                with patch("sys.argv", ["friestrader.py", *argv]):
                    self.assertEqual(app.main(), 0)

            invoke("paper")
            invoke("report")
            self.assertTrue((root / "us-close" / "2026-12-20.md").is_file())
            for network in ("demo", "mainnet"):
                cfg.update(network=network, symbols=[symbol], enabled=True)
                (state / "auto.json").write_text(json.dumps(cfg), encoding="utf-8")
                invoke("auto", "--market", "linear")
                invoke("auto", "--market", "linear", "--submit", network)
            generate.assert_called_once_with(root, now.date())
            self.assertEqual(hours.call_count, 5)
            self.assertTrue(all(c.args[1] == now for c in hours.call_args_list))
            lines = output.getvalue().splitlines()
            starts = [i for i, line in enumerate(lines) if line.startswith("NVDAUSDT") and "| 信号" in line]
            self.assertEqual(len(starts), 5)
            for i in starts:
                self.assertNotIn("止损", lines[i])
                self.assertIn(" | ", lines[i + 1])
                self.assertTrue(lines[i + 2].lstrip().startswith("综合 "))
                self.assertIn("| 倾向 — | 事件风险 高 | ADX", " ".join(lines[i + 2].split()))
            self.assertNotIn("美股日报 NVDA", output.getvalue())
            self.assertNotIn("日报提示个股高风险", output.getvalue())
            self.assertEqual(output.getvalue().count("没有符合条件的订单"), 5)
