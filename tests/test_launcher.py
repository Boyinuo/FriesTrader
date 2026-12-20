"""Exercise the launcher with synthetic records and no external processes."""
from contextlib import ExitStack, redirect_stdout
from copy import deepcopy
from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import friestrader as app


TIMES = {phase: datetime(2026, 7, 9, 0, minute, tzinfo=timezone.utc)
         for phase, minute in (("a", 5), ("b", 15))}


def read_rows(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


class CodexDiscoveryTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.home = Path(stack.enter_context(tempfile.TemporaryDirectory())) / "Test User"
        self.local = self.home / "Local App Data"
        stack.enter_context(patch.object(Path, "home", return_value=self.home))
        stack.enter_context(patch.object(app.sys, "platform", "win32"))
        stack.enter_context(patch.dict(os.environ, {"LOCALAPPDATA": str(self.local)}, clear=True))
        self.which = stack.enter_context(patch.object(app.shutil, "which", return_value=None))

    def executable(self, path, mtime):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch(mode=0o700)
        os.utime(path, (mtime, mtime))
        return str(path)

    def test_newest_bundled_binary_when_path_is_empty(self):
        desktop = self.executable(self.local / "OpenAI/Codex/bin/a1b2/codex.exe", 1000000000)
        self.assertEqual(app.codex_cmd(), desktop)
        extensions = self.home / ".vscode/extensions"
        self.executable(extensions / "openai.chatgpt-1-win32-x64/bin/windows-x86_64/codex.exe", 1000000010)
        latest = self.executable(extensions / "openai.chatgpt-2-win32-x64/bin/windows-x86_64/codex.exe",
                                 1000000020)
        self.executable(extensions / "unrelated-3-win32-x64/bin/windows-x86_64/codex.exe", 1000000030)
        self.assertEqual(app.codex_cmd(), latest)
        with patch.object(app, "node_cmd", return_value="node"):
            for phase in ("a", "b"):
                self.assertEqual(app.codex_args(phase)[0], latest)

    def test_override_then_path_before_bundled_cli(self):
        self.which.return_value = str(self.home / "on-path/codex.exe")
        with patch.object(app, "bundled_windows_codex") as bundled:
            self.assertEqual(app.codex_cmd(), self.which.return_value)
            override = self.executable(self.home / "Custom CLI/codex.exe", 1000000000)
            os.environ["FRIESTRADER_CODEX_EXE"] = override
            self.assertEqual(app.codex_cmd(), override)
            os.environ["FRIESTRADER_CODEX_EXE"] = "relative/codex.exe"
            with self.assertRaisesRegex(ValueError, "绝对路径"):
                app.codex_cmd()
            bundled.assert_not_called()

    def test_no_installation_reports_override(self):
        with self.assertRaisesRegex(ValueError, "FRIESTRADER_CODEX_EXE"):
            app.codex_cmd()


class LauncherTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.state = Path(stack.enter_context(tempfile.TemporaryDirectory())) / "state"
        stack.enter_context(patch.object(app, "STATE", self.state))
        stack.enter_context(patch.object(app, "ENV_FILE", self.state.parent / ".env"))
        stack.enter_context(patch.object(app.us_close, "for_trading", return_value=None))
        stack.enter_context(redirect_stdout(io.StringIO()))
        self.process = stack.enter_context(patch.object(app.subprocess, "run",
                                                        side_effect=AssertionError("Unexpected CLI call")))
        app.init_legacy()
        self.rules = self.state / "risk_rules.json"
        self.account = self.state / "paper_account.json"
        cfg = app.load_rules(self.rules)
        cfg["universe"]["symbols"] = ["BTCUSDT"]
        self.rules.write_text(json.dumps(cfg), encoding="utf-8")
        rows = read_rows(app.TEMPLATES / "trade_log_template.jsonl")
        self.data = {"a": {"records": rows[:7]},
                     "b": {"records": rows[7:], "recap": "# 2026-07-09\nDry run."}}

    def run_mock(self, phase, data):
        with patch.object(app, "datetime") as clock, patch.object(app, "ask_codex", return_value=data):
            clock.now.return_value = TIMES[phase]
            app.run_phase(phase)

    def test_init_preserves_private_inputs(self):
        self.assertEqual(app.ENV_FILE.read_bytes(), (app.TEMPLATES / ".env.example").read_bytes())
        self.assertEqual(self.account.read_bytes(), (app.TEMPLATES / "paper_account.json").read_bytes())
        self.assertEqual((self.state / "auto.json").read_bytes(), (app.TEMPLATES / "auto.example.json").read_bytes())
        app.ENV_FILE.write_text("BYBIT_API_KEY=keep-me\n", encoding="utf-8")
        self.account.write_text(json.dumps(dict(app.load_account(), cash_usdt=123)), encoding="utf-8")
        demo = app.ENV_FILE.with_name(".env.demo")
        trading = app.ENV_FILE.with_name(".env.trading.demo")
        for path in (demo, trading):
            self.assertEqual(path.read_bytes(), (app.TEMPLATES / (path.name + ".example")).read_bytes())
            self.assertIn(b"BYBIT_NETWORK=demo", path.read_bytes())
            path.write_text("BYBIT_API_KEY=keep-" + path.name, encoding="utf-8")
        self.assertFalse(app.ENV_FILE.with_name(".env.trading").exists())
        inputs = (self.rules, self.account, app.ENV_FILE, demo, trading)
        before = [p.read_bytes() for p in inputs]
        app.init_legacy()
        self.assertEqual(before, [p.read_bytes() for p in inputs])

    def test_bad_rules_block_launch(self):
        base = app.load_rules(self.rules)
        for section, key, value in (("execution", "mode", "live"), ("execution", "category", "linear"),
                                    ("universe", "symbols", ["BTCUSD"]), ("universe", "symbols", ["btcUSDT"])):
            with self.subTest(value=value), patch.object(app, "ask_codex") as ask:
                cfg = deepcopy(base)
                cfg[section][key] = value
                self.rules.write_text(json.dumps(cfg), encoding="utf-8")
                with self.assertRaises(ValueError):
                    app.run_phase("b")
                ask.assert_not_called()

    def test_template_and_rejected_preview(self):
        for phase in ("a", "b"):
            app.validate(phase, self.data[phase], TIMES[phase])
        self.data["b"]["records"][2].update(would_execute=False, reason="Below minimum amount")
        app.validate("b", self.data["b"], TIMES["b"])

    def test_reject_incomplete_or_unsafe_records(self):
        for phase, index, fields in (
            ("a", 1, {"current_price": 0}), ("a", 1, {"timestamp": "11:11:11"}),
            ("b", 0, {"entries_halted": True}), ("b", 0, {"entries_halted": None}),
            ("b", 1, {"passed": False}), ("b", 1, {"dollar_amount": 59}),
            ("b", 2, {"symbol": "ETHUSDT"}), ("b", 2, {"proposal_date": "2026-07-08"}),
            ("b", 2, {"mode": "live"}), ("b", 2, {"placed": True}), ("b", 2, {"order_id": "x"}),
            ("b", 2, {"notional_usdt": "59.99"}), ("b", 2, {"would_execute": False}),
            ("b", 3, {"orders_reviewed": 0}), ("b", 3, {"orders_placed": 1}),
        ):
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                data = deepcopy(self.data[phase])
                data["records"][index].update(fields)
                app.validate(phase, data, TIMES[phase])
        for phase, index in (("a", -1), ("b", 0), ("b", 1), ("b", 2), ("b", -1)):
            with self.subTest(phase=phase, removed=index), self.assertRaises(ValueError):
                data = deepcopy(self.data[phase])
                del data["records"][index]
                if index == 2:
                    data["records"][-1]["orders_reviewed"] = 0
                app.validate(phase, data, TIMES[phase])

    def test_lock_rejects_overlap_and_releases_on_failure(self):
        lock = self.state / "running.lock"
        with self.assertRaises(RuntimeError), app.run_lock():
            with self.assertRaises(ValueError), app.run_lock():
                self.fail("Acquired a second lock")
            self.assertTrue(lock.exists())
            raise RuntimeError("run failed")
        self.assertFalse(lock.exists())

    def test_missing_thesis_or_repeat_buy_does_not_append(self):
        with self.assertRaisesRegex(ValueError, "对应的看多提案"):
            self.run_mock("b", self.data["b"])
        self.run_mock("a", self.data["a"])
        self.run_mock("b", self.data["b"])
        log = self.state / "trade_log.jsonl"
        before = log.read_bytes()
        with self.assertRaisesRegex(ValueError, "该提案已处理"):
            self.run_mock("b", self.data["b"])
        self.assertEqual(log.read_bytes(), before)

    def test_sell_cannot_create_or_exceed_a_holding(self):
        paper = app.load_account()
        sale = dict(self.data["b"]["records"][2], action="sell", proposal_date=None)
        with self.assertRaisesRegex(ValueError, "无持仓可卖"):
            app.check_snapshot([sale], paper)
        paper["positions"] = {"BTCUSDT": {"quantity": 0.001}}
        app.check_snapshot([sale], paper)
        with self.assertRaisesRegex(ValueError, "超过模拟持仓"):
            app.check_snapshot([sale, sale], paper)

    def test_snapshots_append_and_failed_runs_preserve_state(self):
        account = self.account.read_bytes()
        self.run_mock("a", self.data["a"])
        pending = self.state / "pending_proposals.jsonl"
        history, = (self.state / "history").glob("*.jsonl")
        self.assertEqual(read_rows(pending), self.data["a"]["records"])
        self.assertEqual(pending.read_bytes(), history.read_bytes())
        log = self.state / "trade_log.jsonl"
        log.write_text('{"stage":"previous"}\n', encoding="utf-8")
        self.run_mock("b", self.data["b"])
        self.assertEqual(read_rows(log), [{"stage": "previous"}] + self.data["b"]["records"])
        recap = (self.state / "trade_log_recent.md").read_text(encoding="utf-8")
        self.assertEqual(recap.strip(), self.data["b"]["recap"])
        self.assertEqual(self.account.read_bytes(), account)

        def snapshot():
            return {p: p.read_bytes() for p in self.state.rglob("*") if p.is_file()}

        before = snapshot()
        for phase in ("a", "b"):
            data = deepcopy(self.data[phase])
            del data["records"][0]
            with self.assertRaises(ValueError):
                self.run_mock(phase, data)
            self.assertEqual(snapshot(), before)

    def test_codex_read_only_public_tools_and_env(self):
        self.process.side_effect = None
        self.process.return_value.returncode = 0
        self.process.return_value.stdout = b'{"records":[]}'
        env = {"BYBIT_API_KEY": "dummy", "bybit_secret": "dummy", "PATH": "keep"}
        with patch.dict(os.environ, env, clear=True), patch.object(app, "node_cmd", return_value="node"), \
                patch.object(app, "codex_cmd", return_value="codex"):
            for phase in ("a", "b"):
                app.ask_codex(phase, TIMES[phase])
                args, kwargs = self.process.call_args
                cmd = args[0]
                self.assertEqual(cmd[cmd.index("--sandbox") + 1], "read-only")
                self.assertIn("--ignore-user-config", cmd)
                self.assertIn('web_search="live"' if phase == "a" else 'web_search="disabled"', cmd)
                config = next(x for x in cmd if x.startswith("mcp_servers="))
                self.assertIn(json.dumps([str(app.MCP_ENTRY), "--public"], ensure_ascii=False), config)
                self.assertNotIn("getWalletBalance", config)
                self.assertNotIn("dummy", config)
                self.assertNotIn("dummy", kwargs["input"].decode())
                tools, _ = json.JSONDecoder().raw_decode(config.split("enabled_tools=", 1)[1])
                self.assertCountEqual(tools, ["getServerTime", "getInstrumentsInfo", "getTickers",
                                              "getMarketKline", "getOrderbook"])
                self.assertEqual(kwargs["cwd"], self.state)
                self.assertEqual(kwargs["env"], {"PATH": "keep"})

    def test_demo_balance_does_not_require_the_mainnet_mcp_package(self):
        with patch.object(app.shutil, "which", return_value="node"), \
                patch.object(app, "MCP", self.state / "absent.mjs"), \
                patch.object(app.sys, "argv", ["friestrader.py", "balance"]), \
                patch.object(app.subprocess, "call", return_value=0) as call:
            self.assertEqual(app.main(), 0)
            self.assertEqual(call.call_args.args[0], ["node", str(app.MCP_ENTRY), "--balance", "demo"])
            with self.assertRaisesRegex(ValueError, "安装 Bybit MCP"):
                app.node_cmd()

    def test_balance_not_sent_to_codex_or_paper_account(self):
        with patch.object(app.sys, "argv", ["friestrader.py", "balance"]), \
                patch.object(app, "node_cmd", return_value="node"), \
                patch.object(app, "load_account", side_effect=AssertionError("Read paper account")), \
                patch.object(app, "codex_cmd", side_effect=AssertionError("Started Codex")), \
                patch.dict(os.environ, {"PATH": "keep", "BYBIT_API_KEY": "dummy"}, clear=True), \
                patch.object(app.subprocess, "call", return_value=1) as call:
            self.assertEqual(app.main(), 1)
            env = {"PATH": "keep", "NODE_USE_ENV_PROXY": "1"}
            call.assert_called_once_with(["node", str(app.MCP_ENTRY), "--balance", "demo"], env=env)
            for network in ("mainnet", "demo"):
                call.reset_mock()
                app.sys.argv = ["friestrader.py", "balance", "--network", network]
                self.assertEqual(app.main(), 1)
                call.assert_called_once_with(["node", str(app.MCP_ENTRY), "--balance", network], env=env)
