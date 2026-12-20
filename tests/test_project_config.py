"""Offline coverage for the root configuration, including migration and secret isolation."""
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from datetime import date, datetime, timezone
from io import StringIO
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import friestrader as app
from scripts import auto_trade, project_config, us_close


class ProjectConfigTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.path = self.root / "config.json"
        self.state = self.root / ".friestrader"
        self.out = stack.enter_context(redirect_stdout(StringIO()))
        self.err = stack.enter_context(redirect_stderr(StringIO()))
        for key, value in (("STATE", self.state), ("ENV_FILE", self.root / ".env"),
                           ("TEST_OUTPUT", self.root / ".test")):
            stack.enter_context(patch.object(app, key, value))
        for name in ("subprocess.run", "scripts.market_data.urlopen", "scripts.live_ledger.gateway"):
            stack.enter_context(patch(name, side_effect=AssertionError(name)))

    def run_cli(self, *args):
        with patch.object(sys, "argv", ["friestrader.py", *args]):
            return app.main()

    def read(self):
        return json.loads(self.path.read_bytes())

    def write(self, cfg):
        self.path.write_text(json.dumps(cfg), encoding="utf-8-sig")

    def test_fresh_init_is_private_and_repeatable(self):
        self.assertEqual(self.run_cli("init"), 0)
        self.assertFalse(list(self.root.glob(".env*")))
        self.assertFalse(list(self.state.rglob("*.json")))
        self.assertTrue((self.state / "linear/history").is_dir())
        self.assertTrue((self.state / "config.required").is_file())
        cfg = self.read()
        for market in app.MARKETS:
            self.assertFalse(cfg[market]["auto"]["enabled"])
            self.assertEqual(cfg[market]["auto"]["network"], "demo")
        for network, groups in cfg["credentials"].items():
            self.assertEqual(set(groups), {"readonly", "trading"})
            for group in groups.values():
                self.assertEqual(group["BYBIT_NETWORK"], network)
                self.assertFalse(group["BYBIT_API_KEY"])
        cfg["spot"]["paper_account"]["cash_usdt"] = 34
        cfg["linear"]["risk_rules"]["strategy"]["filters"]["min_adx"] = 31
        self.write(cfg)
        original = self.path.read_bytes()
        self.assertEqual(self.run_cli("init"), 0)
        self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual(app.load_account()["cash_usdt"], 34)
        self.assertEqual(self.run_cli("config"), 0)
        self.assertEqual(self.run_cli("watchlist"), 0)

    def test_import_keeps_old_files_and_does_not_mix_profiles(self):
        app.init_legacy()
        for name, network, key in ((".env", "mainnet", "main-read"), (".env.demo", "demo", "demo-read"),
                                   (".env.trading.demo", "demo", "demo-trade"),
                                   (".env.trading", "mainnet", "main-trade")):
            (self.root / name).write_text(
                f'BYBIT_NETWORK={network}\nBYBIT_API_KEY="{key}"\nBYBIT_API_SECRET="hidden#{key}"\n',
                encoding="utf-8-sig")
        path = self.state / "linear/auto.json"
        path.write_text(json.dumps(dict(json.loads(path.read_bytes()), max_order_usdt=45, symbols=[])))
        saved = {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()}
        app.init()
        self.assertTrue(all(p.read_bytes() == data for p, data in saved.items()))
        cfg = self.read()
        self.assertEqual(cfg["credentials"]["demo"]["trading"]["BYBIT_API_KEY"], "demo-trade")
        self.assertEqual(cfg["credentials"]["mainnet"]["readonly"]["BYBIT_API_SECRET"], "hidden#main-read")
        self.assertEqual(cfg["linear"]["auto"]["symbols"], [])
        path.write_text("stale")
        (self.root / ".env").write_text("stale")
        app.init()
        self.assertEqual(auto_trade.settings(path.parent, "linear")["max_order_usdt"], 45)
        self.assertEqual(self.read(), cfg)
        self.assertNotIn("hidden#", self.out.getvalue() + self.err.getvalue())

    def test_no_fallback_on_loss_malformed_json_or_wrong_credentials(self):
        app.init_legacy()
        app.init()
        cfg = self.read()
        duplicate = json.dumps(cfg).replace('"version": 1', '"version": 2, "version": 1')
        for raw in (duplicate, '{"credentials":"hidden-secret" trailing', "null"):
            self.path.write_text(raw)
            self.assertEqual(self.run_cli("config"), 1)
            with self.assertRaises(ValueError):
                auto_trade.settings(self.state)
        cfg["credentials"]["demo"]["trading"].update(BYBIT_NETWORK="mainnet", BYBIT_API_KEY="hidden-secret")
        self.write(cfg)
        self.assertEqual(self.run_cli("config"), 1)
        self.path.unlink()
        self.assertEqual(self.run_cli("init"), 1)
        self.assertEqual(self.run_cli("watchlist"), 1)
        self.assertEqual(self.run_cli("backtest", "--demo"), 1)
        self.assertNotIn("hidden-secret", self.out.getvalue() + self.err.getvalue())

    def test_rejects_credentials_accidentally_pasted_into_research_settings(self):
        app.init()
        cfg = self.read()
        cfg["spot"]["risk_rules"]["BYBIT_API_SECRET"] = "hidden-secret"
        self.write(cfg)
        with self.assertRaisesRegex(ValueError, "credentials"):
            app.load_rules(self.state / "risk_rules.json")
        self.assertEqual(self.run_cli("backtest", "--demo"), 1)
        self.assertNotIn("hidden-secret", self.out.getvalue() + self.err.getvalue())

    def test_partial_install_keeps_custom_universe_and_old_testnet_original(self):
        app.init_legacy()
        path = self.state / "risk_rules.json"
        rules = json.loads(path.read_bytes())
        rules["universe"]["symbols"] = ["SOLUSDT"]
        path.write_text(json.dumps(rules))
        (self.state / "auto.json").unlink()
        old = self.state / "linear/auto.json"
        old.write_text(json.dumps(dict(json.loads(old.read_bytes()), enabled=True, network="testnet")))
        raw = old.read_bytes()
        app.init()
        cfg = self.read()
        self.assertEqual(cfg["spot"]["auto"]["symbols"], ["SOLUSDT"])
        self.assertFalse(cfg["spot"]["auto"]["enabled"])
        self.assertFalse(cfg["linear"]["auto"]["enabled"])
        self.assertEqual(cfg["linear"]["auto"]["network"], "demo")
        self.assertEqual(old.read_bytes(), raw)

    def test_strategy_and_permissions_are_rechecked_before_submission(self):
        app.init()
        cfg = self.read()
        cfg["spot"]["auto"].update(enabled=True, symbols=[])
        cfg["spot"]["risk_rules"]["universe"]["symbols"] = ["SOLUSDT"]
        self.write(cfg)
        rules = app.load_rules(self.state / "risk_rules.json")
        settings = auto_trade.settings(self.state)
        self.assertEqual(settings["symbols"], ["SOLUSDT"])
        args = self.state, settings, rules, app.load_rules, "demo", auto_trade.utcnow().date()
        auto_trade.check_active(*args)
        cfg["spot"]["auto"]["enabled"] = False
        self.write(cfg)
        with self.assertRaisesRegex(ValueError, "配置已变更"):
            auto_trade.check_active(*args)
        cfg["spot"]["auto"]["enabled"] = True
        cfg["spot"]["risk_rules"]["signal_thresholds"]["volume_spike_multiple"] = 4
        self.write(cfg)
        with self.assertRaisesRegex(ValueError, "配置已变更"):
            auto_trade.check_active(*args)

    def test_only_selected_fields_reach_prompts_and_backtest(self):
        app.init()
        cfg = self.read()
        cfg["credentials"]["demo"]["trading"].update(BYBIT_API_KEY="private-key", BYBIT_API_SECRET="hidden-secret")
        cfg["spot"]["risk_rules"]["universe"]["symbols"] = ["SOLUSDT"]
        cfg["spot"]["auto"]["symbols"] = []
        cfg["linear"]["risk_rules"]["universe"]["symbols"] = ["AMDSTOCKUSDT"]
        cfg["linear"]["auto"]["symbols"] = []
        cfg["linear"]["risk_rules"]["strategy"]["factors"]["weights"]["daily"] = 43
        cfg["backtest"].update(cash=1234, fee_bps=7, leverage=2)
        self.write(cfg)
        with patch.object(app, "codex_json") as ask:
            app.ask_codex("a", datetime.now(timezone.utc))
            prompt = ask.call_args.args[-1]
        self.assertIn("SOLUSDT", prompt)
        self.assertNotIn("AMDSTOCKUSDT", prompt)
        report = us_close._prompt(self.state, date(2026, 12, 20))
        self.assertIn('"AMD"', report)
        self.assertNotIn("SOLUSDT", report)
        self.assertEqual(self.run_cli("backtest", "--market", "linear", "--demo", "--cash", "850"), 0)
        summary, = app.TEST_OUTPUT.rglob("summary.json")
        stats = json.loads(summary.read_bytes())
        self.assertEqual(stats["initial_cash"], 850)
        params = stats["parameters"]
        self.assertEqual((params["fee_bps"], params["leverage"]), (7, 2))
        self.assertEqual(params["rules"]["strategy"]["factors"]["weights"]["daily"], 43)
        for output in (prompt, report, summary.read_text(encoding="utf8"), self.out.getvalue(), self.err.getvalue()):
            self.assertNotIn("hidden-secret", output)
            self.assertNotIn("private-key", output)
        self.assertEqual(project_config.backtest_defaults(self.state)["cash"], 1234)
