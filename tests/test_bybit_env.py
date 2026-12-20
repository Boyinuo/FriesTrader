"""Offline tests with a temporary project and a stand-in for the Bybit server."""
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

import friestrader as app


@unittest.skipUnless(shutil.which("node"), "Node.js is required for the MCP launcher")
class BybitEnvironmentTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.entry = root / "scripts" / app.MCP_ENTRY.name
        self.entry.parent.mkdir()
        shutil.copyfile(app.MCP_ENTRY, self.entry)
        for name in ("terminal.mjs", "bybit_config.mjs"):
            shutil.copyfile(app.MCP_ENTRY.with_name(name), self.entry.with_name(name))
        self.unified = root / "config.json"
        self.config = root / ".env"
        self.demo = root / ".env.demo"
        self.private = root / "key fixtures" / "private-sample.pem"
        self.private.parent.mkdir()
        self.cwd = root / ".friestrader"
        self.cwd.mkdir()
        (self.cwd / ".env").write_text("BYBIT_TESTNET=bad\n", encoding="utf-8")
        package = root / "node_modules" / "bybit-official-trading-server"
        package.mkdir(parents=True)
        (package / "index.js").write_text("""
const path = require('node:path');
const env = process.env;
if (env.FOREIGN_SETTING || env.BYBIT_TESTNET !== 'false' || env.BYBIT_NETWORK) process.exit(2);
const expected = path.resolve(__dirname, '../..', 'key fixtures', 'private-sample.pem');
const privatePath = env.BYBIT_API_PRIVATE_KEY_PATH;
if (privatePath && privatePath !== expected) process.exit(4);
if (process.argv.slice(2).length && process.argv[2] !== '--public'
    && !(process.argv[2] === '--balance-server' && process.argv[3] === 'mainnet')) process.exit(5);
if (env.BYBIT_API_KEY === 'fake-key' && privatePath && !env.BYBIT_API_SECRET) {
  console.log('rsa-configured');
} else if (!privatePath && !env.BYBIT_API_KEY && !env.BYBIT_API_SECRET && env.BYBIT_TESTNET !== 'true') {
  console.log('public');
} else if (!privatePath && env.BYBIT_API_KEY === 'fake-key' && env.BYBIT_API_SECRET === 'fake#secret=' &&
           env.BYBIT_TESTNET === 'false') {
  console.log('configured');
} else {
  process.exit(3);
}
""", encoding="utf-8")

    def launch(self, *args, **colors):
        env = dict(app.public_env(), BYBIT_API_KEY="ambient", BYBIT_API_SECRET="ambient",
                   BYBIT_API_PRIVATE_KEY_PATH="ambient", BYBIT_TESTNET="true", BYBIT_NETWORK="demo")
        for key in ("FOREIGN_SETTING", "FORCE_COLOR", "NO_COLOR", "TERM"):
            env.pop(key, None)
        env.update(colors)
        result = subprocess.run(["node", str(self.entry), *args], cwd=self.cwd, env=env,
                                capture_output=True, encoding="utf-8", timeout=10)
        output = result.stdout + result.stderr + " ".join(result.args)
        hidden = ["fake-key", "fake#secret=", "ambient", self.private.name, "-----BEGIN "]
        if self.private.is_file():
            hidden.extend(line for line in self.private.read_text(encoding="ascii").splitlines()
                          if len(line) >= 32)
        self.assertFalse(any(value in output for value in hidden), "Credential or private path leaked")
        return result

    def test_check_colors_are_opt_in_for_pipes_and_do_not_modify_server_output(self):
        plain = ("Bybit 只读账户 | [Demo 模拟盘] | 未配置只读凭据，请填写 .env.demo\n"
                 "Bybit 只读账户 | [主网] | 未配置只读凭据，请填写 .env\n")
        self.assertEqual(self.launch("--check").stdout, plain)
        self.assertEqual(self.launch("--check", FORCE_COLOR="0").stdout, plain)
        self.assertEqual(self.launch("--check", FORCE_COLOR="2", NO_COLOR="1").stdout, plain)
        self.assertEqual(self.launch("--check", FORCE_COLOR="1", NO_COLOR="").stdout,
                         "\x1b[96mBybit 只读账户\x1b[0m | \x1b[94m[Demo 模拟盘]\x1b[0m | "
                         "\x1b[93m未配置只读凭据，请填写 .env.demo\x1b[0m\n"
                         "\x1b[96mBybit 只读账户\x1b[0m | \x1b[93m[主网]\x1b[0m | "
                         "\x1b[93m未配置只读凭据，请填写 .env\x1b[0m\n")
        self.assertEqual(self.launch("--public", FORCE_COLOR="1").stdout, "public\n")
        self.config.write_text("BYBIT_TESTNET=bad\n", encoding="utf-8")
        self.assertEqual(self.launch("--check", FORCE_COLOR="3").stderr,
                         "\x1b[93m[主网]\x1b[0m \x1b[91m.env 仅用于主网，请设置 BYBIT_NETWORK=mainnet 并移除 BYBIT_TESTNET。\x1b[0m\n")
        self.assertNotIn("\x1b", self.launch("--public", FORCE_COLOR="1").stderr)

    def test_color_auto_detection_uses_the_destination_stream(self):
        source = """
import {color, errorLabel} from './scripts/terminal.mjs';
import assert from 'node:assert/strict';
for (const key of ['NO_COLOR', 'FORCE_COLOR', 'TERM']) delete process.env[key];
Object.defineProperty(process.stdout, 'isTTY', {value:false});
Object.defineProperty(process.stderr, 'isTTY', {value:true});
assert.equal(color('name'), 'name');
assert.equal(errorLabel('error'), '\\x1b[91merror\\x1b[0m');
process.env.TERM = 'dumb';
assert.equal(errorLabel('error'), 'error');
process.env.FORCE_COLOR = '2';
assert.equal(color('name'), '\\x1b[96mname\\x1b[0m');
process.env.NO_COLOR = '0';
assert.equal(errorLabel('error'), 'error');
delete process.env.TERM;
delete process.env.NO_COLOR;
process.env.FORCE_COLOR = '0';
assert.equal(errorLabel('error'), 'error');
"""
        subprocess.run(["node", "--input-type=module", "-"], input=source, cwd=self.entry.parent.parent,
                       env=app.public_env(), text=True, capture_output=True, check=True, timeout=10)

    def generate_private_key(self, kind="rsa", bits=2048, encoding="pkcs8"):
        # Only ephemeral test keys. Neither PEM data nor its path goes into argv.
        source = """
const { generateKeyPairSync } = require('node:crypto');
const options = {privateKeyEncoding: {type: '%s', format: 'pem'}};
if ('%s' === 'rsa') options.modulusLength = %d;
process.stdout.write(generateKeyPairSync('%s', options).privateKey);
""" % (encoding, kind, bits, kind)
        result = subprocess.run(["node", "-"], input=source.encode("ascii"), cwd=self.cwd,
                                env=app.public_env(), capture_output=True, check=True, timeout=20)
        self.private.write_bytes(result.stdout)

    def configure_rsa(self, key="fake-key", secret="", absolute=False):
        path = self.private if absolute else self.private.relative_to(self.config.parent)
        self.config.write_text(f'BYBIT_API_KEY={key}\nBYBIT_API_SECRET="{secret}"\n'
                               f'BYBIT_API_PRIVATE_KEY_PATH="{path}"\n', encoding="utf-8")

    def assert_rsa_rejected(self):
        for args in (("--check",), ("--balance-server", "mainnet")):
            with self.subTest(args=args):
                result = self.launch(*args)
                self.assertEqual(result.returncode, 1)
                self.assertNotIn("已配置 RSA", result.stdout)
                self.assertTrue(result.stderr.strip())

    def test_private_key_only_keeps_public_data_available(self):
        self.generate_private_key()
        self.configure_rsa(key="")
        check = self.launch("--check")
        self.assertEqual(check.returncode, 0)
        self.assertIn("RSA 私钥已就绪，待填写 BYBIT_API_KEY", check.stdout)
        self.assertEqual(self.launch().stdout.strip(), "public")

    def test_public_research_server_does_not_receive_credentials(self):
        self.generate_private_key()
        self.configure_rsa()
        self.assertEqual(self.launch("--public").stdout.strip(), "public")
        self.config.write_text("BYBIT_API_KEY=fake-key\nBYBIT_API_SECRET=secret\n", encoding="utf-8")
        self.assertEqual(self.launch("--public").stdout.strip(), "public")

    def test_unified_readonly_settings_are_scoped_and_support_rsa_and_hmac(self):
        self.config.write_text("BYBIT_TESTNET=bad\n", encoding="utf-8")
        self.demo.write_text("BYBIT_NETWORK=wrong\n", encoding="utf-8")
        main = dict(BYBIT_NETWORK="mainnet", BYBIT_API_KEY="fake-key", BYBIT_API_SECRET="fake#secret=")
        demo = dict(BYBIT_NETWORK="demo", BYBIT_API_KEY="", BYBIT_API_SECRET="")
        data = dict(version=1, credentials=dict(
            mainnet=dict(readonly=main, trading=dict(main, BYBIT_API_KEY="trade-only")),
            demo=dict(readonly=demo)), backtest={"text": 'C:\\local\\test "quoted": example'})
        self.unified.write_text(json.dumps(data), encoding="utf-8-sig")
        check = self.launch("--check")
        self.assertEqual(check.returncode, 0, check.stderr)
        self.assertIn("请填写 config.json credentials.demo.readonly", check.stdout)
        self.assertIn("已配置 HMAC", check.stdout)
        self.assertEqual(self.launch("--balance-server", "mainnet").stdout.strip(), "configured")
        self.assertEqual(self.launch("--public").stdout.strip(), "public")
        self.generate_private_key()
        main.pop("BYBIT_API_SECRET")
        main["BYBIT_API_PRIVATE_KEY_PATH"] = str(self.private.relative_to(self.unified.parent))
        self.unified.write_text(json.dumps(data), encoding="utf-8")
        self.assertEqual(self.launch("--balance-server", "mainnet").stdout.strip(), "rsa-configured")
        main["BYBIT_API_SECRET"] = "fake#secret="
        self.unified.write_text(json.dumps(data), encoding="utf-8")
        self.assert_rsa_rejected()

    def test_bad_or_missing_required_config_blocks_legacy_but_public_still_works(self):
        self.config.write_text('BYBIT_API_KEY=fake-key\nBYBIT_API_SECRET="fake#secret="\n', encoding="utf-8")
        self.assertEqual(self.launch("--balance-server", "mainnet").stdout.strip(), "configured")
        main = dict(BYBIT_NETWORK="mainnet", BYBIT_API_KEY="fake-key", BYBIT_API_SECRET="fake#secret=")

        def document(group):
            return json.dumps(dict(version=1, credentials=dict(mainnet=dict(readonly=group))))

        def blocked():
            result = self.launch("--balance-server", "mainnet")
            self.assertEqual(result.returncode, 1)
            self.assertIn("config.json", result.stderr)
            self.assertNotIn(".env", result.stderr)

        for raw in ('{"fake-key":', document(main).replace('"version": 1', '"version": true'),
                    document(main).replace('"BYBIT_API_KEY"', r'"BYBIT_API_\u004bEY":"", "BYBIT_API_KEY"'),
                    document(None), document({}), document(dict(main, BYBIT_API_KEY=["fake-key"])),
                    document(dict(main, BYBIT_API_PRIVATE_KEY_PATH="\t", BYBIT_API_SECRET="")),
                    document(dict(main, BYBIT_NETWORK="demo")), document(dict(main, BYBIT_TESTNET=False))):
            self.unified.write_text(raw, encoding="utf-8")
            blocked()
        self.unified.write_bytes(b'{"fake-key": "\xff"}')
        blocked()
        self.assertEqual(self.launch("--public").stdout.strip(), "public")
        self.unified.unlink()
        self.unified.mkdir()
        blocked()
        self.unified.rmdir()
        (self.cwd / "config.required").touch()
        blocked()
        self.assertEqual(self.launch("--public").stdout.strip(), "public")

    def test_rsa_key_and_resolved_private_path(self):
        self.generate_private_key()
        for absolute in (False, True):
            with self.subTest(absolute=absolute):
                self.configure_rsa(absolute=absolute)
                check = self.launch("--check")
                self.assertEqual(check.returncode, 0)
                self.assertIn("已配置 RSA（仅检查本地配置）", check.stdout)
                self.assertEqual(self.launch("--balance-server", "mainnet").stdout.strip(), "rsa-configured")

    def test_rsa_and_hmac_are_mutually_exclusive(self):
        self.generate_private_key()
        for key in ("", "fake-key"):
            with self.subTest(has_key=bool(key)):
                self.configure_rsa(key=key, secret="fake#secret=")
                self.assert_rsa_rejected()

    def test_traditional_openssl_rsa_pem(self):
        self.generate_private_key(encoding="pkcs1")
        self.configure_rsa()
        self.assertEqual(self.launch("--balance-server", "mainnet").stdout.strip(), "rsa-configured")

    def test_invalid_private_keys_stop_before_import(self):
        self.configure_rsa()
        self.assert_rsa_rejected()  # Missing file
        self.private.write_text("not a PEM key", encoding="ascii")
        self.assert_rsa_rejected()
        for case in ({"bits": 1024}, {"kind": "ed25519"}):
            with self.subTest(case=case):
                self.generate_private_key(**case)
                self.assert_rsa_rejected()
        self.configure_rsa(key="")
        self.assert_rsa_rejected()  # A path alone still requires a supported private key.

    def test_missing_or_empty_credentials_ignore_inherited_values(self):
        self.assertEqual(self.launch().stdout.strip(), "public")
        shutil.copyfile(app.TEMPLATES / ".env.example", self.config)
        self.assertEqual(self.launch().stdout.strip(), "public")
        self.assertIn("未配置只读凭据", self.launch("--check").stdout)

    def test_scoped_pair_and_sanitized_check(self):
        self.config.write_text('BYBIT_API_KEY=fake-key\nBYBIT_API_SECRET="fake#secret="\n'
                               'BYBIT_NETWORK=mainnet # mainnet only\nFOREIGN_SETTING=ignored\n',
                               encoding="utf-8-sig")
        result = self.launch("--check")
        self.assertEqual(result.returncode, 0)
        self.assertIn("[主网]", result.stdout)
        self.assertIn("请填写 .env.demo", result.stdout)
        self.assertIn("已配置 HMAC", result.stdout)
        forced = self.launch("--check", FORCE_COLOR="2")
        self.assertIn("\x1b[93m[主网]\x1b[0m", forced.stdout)
        self.assertIn("\x1b[92m已配置 HMAC（仅检查本地配置）\x1b[0m", forced.stdout)
        self.assertEqual(self.launch("--balance-server", "mainnet").stdout.strip(), "configured")
        self.assertEqual(self.launch().stdout.strip(), "public")

    def test_network_files_are_isolated_and_checked_independently(self):
        pair = 'BYBIT_API_KEY=fake-key\nBYBIT_API_SECRET="fake#secret="\n'
        self.demo.write_text('BYBIT_NETWORK=demo\n' + pair, encoding="utf-8")
        for mainnet in ("", "BYBIT_TESTNET=false\n", "BYBIT_NETWORK=mainnet\n"):
            self.config.write_text(mainnet + pair, encoding="utf-8")
            checked = self.launch("--check")
            self.assertEqual(checked.returncode, 0, checked.stderr)
            self.assertEqual(checked.stdout.count("已配置 HMAC"), 2)
            self.assertEqual(self.launch("--balance-server", "mainnet").stdout.strip(), "configured")
        for bad in ("BYBIT_TESTNET=true", "BYBIT_NETWORK=demo", "BYBIT_NETWORK=testnet",
                    "BYBIT_NETWORK=mainnet\nBYBIT_TESTNET=true"):
            self.config.write_text(pair + bad, encoding="utf-8")
            checked = self.launch("--check")
            self.assertEqual(checked.returncode, 1)
            self.assertIn("[主网]", checked.stderr)
            self.assertIn("[Demo 模拟盘] | 已配置 HMAC", checked.stdout)
            self.assertEqual(self.launch("--balance-server", "mainnet").returncode, 1)
            self.assertEqual(self.launch("--public").stdout.strip(), "public")
        self.config.write_text(pair, encoding="utf-8")
        for bad in ("", "BYBIT_NETWORK=mainnet", "BYBIT_TESTNET=false", "BYBIT_NETWORK=testnet",
                    "BYBIT_NETWORK=demo\nBYBIT_TESTNET=true"):
            self.demo.write_text(pair + bad, encoding="utf-8")
            checked = self.launch("--check")
            self.assertEqual(checked.returncode, 1)
            self.assertIn("[Demo 模拟盘]", checked.stderr)
            self.assertIn("[主网] | 已配置 HMAC", checked.stdout)
            self.assertEqual(self.launch("--balance-server", "mainnet").stdout.strip(), "configured")

    def test_mcp_never_serves_demo_or_falls_back_to_mainnet(self):
        self.config.write_text('BYBIT_API_KEY=fake-key\nBYBIT_API_SECRET="fake#secret="\n', encoding="utf-8")
        for args in (("--balance-server",), ("--balance-server", "demo"), ("--balance-server", "testnet"),
                     ("--public", "mainnet"), ("--balance", "testnet"), ("--balance", "constructor"),
                     ("--balance", "mainnet", "demo"), ("--balance", "DEMO"), ("--balance", "")):
            with self.subTest(args=args):
                result = self.launch(*args)
                self.assertEqual(result.returncode, 1)
                self.assertEqual(result.stdout, "")
                self.assertIn("参数", result.stderr)
        self.assertIn(".env.demo", self.launch("--balance").stderr)

    def test_invalid_settings_stop_before_import_without_echoing_values(self):
        for text in ("BYBIT_API_KEY=fake-key", "BYBIT_API_SECRET='fake#secret='",
                     "BYBIT_TESTNET=fake-key", "BYBIT_TESTNET=true\nBYBIT_TESTNET=false",
                     "BYBIT_API_KEY fake-key"):
            with self.subTest(text=text):
                self.config.write_text(text, encoding="utf-8")
                result = self.launch("--balance-server", "mainnet")
                self.assertEqual(result.returncode, 1)
                self.assertEqual(result.stdout, "")
                self.assertIn(".env", result.stderr)
