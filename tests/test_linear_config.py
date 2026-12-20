"""One-time migration of local settings, with no requests or order submissions."""
from contextlib import ExitStack, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import friestrader as app
from scripts import auto_trade


def write(path, data):
    path.write_text(json.dumps(data), encoding="utf-8")


class LinearConfigTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        folder = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.root = folder / "state"
        self.target = self.root / "linear"
        stack.enter_context(patch.object(app, "STATE", self.root))
        stack.enter_context(patch.object(app, "ENV_FILE", folder / ".env"))
        stack.enter_context(patch("scripts.market_data.urlopen", side_effect=AssertionError("Unexpected network")))
        stack.enter_context(patch("subprocess.run", side_effect=AssertionError("Unexpected subprocess")))
        stack.enter_context(redirect_stdout(StringIO()))
        self.template = json.loads((app.TEMPLATES / "paper_account.json").read_bytes())

    def legacy(self, name, symbols, *, cash=1000, **kwargs):
        folder = self.root / name
        folder.mkdir(parents=True)
        rules, auto = app.perp_defaults(name)
        rules["universe"]["symbols"] = symbols
        auto.update(enabled=True, symbols=[])
        auto.update(kwargs)
        write(folder / "risk_rules.json", rules)
        write(folder / "auto.json", auto)
        write(folder / "paper_account.json", dict(self.template, cash_usdt=cash))
        return folder

    def test_once_preserves_originals_and_does_not_double_cash_or_enable_orders(self):
        old = self.legacy("crypto-perp", ["ETHUSDT", "BTCUSDT"], network="testnet")
        self.legacy("stock-perp", ["ANTUSDT", "XAUUSDT", "BTCUSDT"])
        (old / "auto-testnet.json").write_bytes(b"old ledger")
        originals = {p: p.read_bytes() for p in self.root.rglob("*.json")}
        app.init_legacy()
        cfg = auto_trade.settings(self.target, "linear")
        self.assertEqual(cfg["symbols"], ["ETHUSDT", "BTCUSDT", "ANTUSDT", "XAUUSDT"])
        self.assertTrue(cfg["inherit_symbols"])
        self.assertFalse(cfg["enabled"])
        self.assertEqual(cfg["network"], "demo")
        self.assertEqual(cfg["allocation_usdt"], 1000)
        self.assertEqual(app.load_account("linear"), self.template)
        self.assertFalse((self.target / "auto-testnet.json").exists())
        self.assertTrue(all(p.read_bytes() == content for p, content in originals.items()))
        path = self.target / "risk_rules.json"
        rules = app.load_rules(path, "linear")
        rules["universe"]["symbols"].append("SOLUSDT")
        write(path, rules)
        (old / "risk_rules.json").write_text("stale file", encoding="utf-8")
        app.init_legacy()
        self.assertEqual(auto_trade.settings(self.target, "linear")["symbols"], rules["universe"]["symbols"])

    def test_explicit_permissions_and_tighter_limits_survive(self):
        old = self.legacy("crypto-perp", ["ETHUSDT", "BTCUSDT"], cash=880, network="mainnet", max_order_usdt=25)
        other = self.legacy("stock-perp", ["ANTUSDT", "XAUUSDT"], max_daily_usdt=125)
        auto = json.loads((other / "auto.json").read_bytes())
        write(other / "auto.json", dict(auto, symbols=["ANTUSDT"]))
        rules = app.load_rules(old / "risk_rules.json", "crypto-perp")
        rules["position_sizing"].update(min_cash_buffer_pct=.25, max_concurrent_positions=2)
        write(old / "risk_rules.json", rules)
        app.init_legacy()
        cfg = auto_trade.settings(self.target, "linear")
        self.assertEqual(cfg["symbols"], ["ETHUSDT", "BTCUSDT", "ANTUSDT"])
        self.assertFalse(cfg["inherit_symbols"] or cfg["enabled"])
        self.assertEqual((cfg["network"], cfg["max_order_usdt"], cfg["max_daily_usdt"]), ("demo", 25, 125))
        self.assertEqual(app.load_account("linear")["cash_usdt"], 880)
        migrated = app.load_rules(self.target / "risk_rules.json", "linear")
        self.assertEqual(migrated["position_sizing"], rules["position_sizing"])
        self.assertIn("XAUUSDT", migrated["universe"]["symbols"])

    def test_init_migrates_only_old_network_and_never_reuses_old_ledger(self):
        app.init_legacy()
        for folder in (self.root, self.target):
            path = folder / "auto.json"
            cfg = json.loads(path.read_bytes())
            self.assertEqual((cfg["network"], cfg["enabled"]), ("demo", False))
            cfg.update(network="testnet", enabled=True, max_order_usdt=9.125, symbols=[])
            write(path, cfg)
            (folder / "auto-testnet.json").write_bytes(b"old ledger")
            with self.assertRaisesRegex(ValueError, "init"):
                auto_trade.settings(folder, "linear" if folder == self.target else "spot")
        app.init_legacy()
        for folder in (self.root, self.target):
            cfg = json.loads((folder / "auto.json").read_bytes())
            self.assertEqual((cfg["network"], cfg["enabled"], cfg["symbols"], cfg["max_order_usdt"]),
                             ("demo", False, [], 9.125))
            self.assertEqual((folder / "auto-testnet.json").read_bytes(), b"old ledger")
            self.assertFalse((folder / "auto-demo.json").exists())

    def test_init_keeps_existing_mainnet_and_demo_files_byte_identical(self):
        app.init_legacy()
        saved = {}
        for folder, network in ((self.root, "mainnet"), (self.target, "demo")):
            path = folder / "auto.json"
            write(path, dict(json.loads(path.read_bytes()), network=network, enabled=True))
            (folder / f"auto-{network}.json").write_bytes(b"original")
            for file in folder.glob("auto*.json"):
                saved[file] = file.read_bytes()
        app.init_legacy()
        self.assertEqual(saved, {file: file.read_bytes() for file in saved})

    def test_conflicting_simulations_do_not_silently_drop_or_add_balances(self):
        self.legacy("crypto-perp", ["ETHUSDT"], cash=950)
        self.legacy("stock-perp", ["ANTUSDT"], cash=800)
        with self.assertRaisesRegex(ValueError, "paper_account"):
            app.init_legacy()
        self.assertEqual(list(self.target.glob("*.json")), [])
        write(self.target / "paper_account.json", dict(self.template, cash_usdt=750))
        app.init_legacy()
        self.assertEqual(app.load_account("linear")["cash_usdt"], 750)
        self.assertEqual(auto_trade.settings(self.target, "linear")["symbols"], ["ETHUSDT", "ANTUSDT"])

    def test_malformed_old_allowlist_never_expands_permissions(self):
        old = self.legacy("crypto-perp", ["ETHUSDT"])
        auto = json.loads((old / "auto.json").read_bytes())
        for invalid in (None, "ETHUSDT", ["BTCUSDT"]):
            with self.subTest(symbols=invalid):
                write(old / "auto.json", dict(auto, symbols=invalid))
                with self.assertRaises(ValueError):
                    app.init_legacy()
                self.assertFalse((self.target / "auto.json").exists())
