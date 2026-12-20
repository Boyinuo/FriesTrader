"""Exercise balance and probe against an isolated, synthetic MCP server over stdio."""
import json
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest

import friestrader as app


NODE = shutil.which("node")
WALLET = ("getWalletBalance", {"accountType": "UNIFIED"})
USDT = ("getWalletBalance", {"accountType": "UNIFIED", "coin": "USDT"})
QUOTA = ("getSpotBorrowQuota", {"category": "spot", "symbol": "BTCUSDT", "side": "Buy"})
FUND = ("userAssetInfoQuery", {"accountType": "FUND"})
TICKER = ("getTickers", {"category": "spot", "symbol": "BTCUSDT"})

SERVER = r"""
import { appendFileSync, readFileSync } from 'node:fs';
import { Server } from '@modelcontextprotocol/sdk/server/index.js';
import { StdioServerTransport } from '@modelcontextprotocol/sdk/server/stdio.js';
import { CallToolRequestSchema, ListToolsRequestSchema } from '@modelcontextprotocol/sdk/types.js';

const root = new URL('../../', import.meta.url);
const scenario = readFileSync(new URL('scenario', root), 'utf8');
if (process.env.BYBIT_TESTNET !== 'false' || process.env.BYBIT_NETWORK) process.exit(5);
if (scenario === 'probe-warning') {
  console.error('trading-mcp started — 5 tool(s) registered, auth: none');
  console.error('[trading-mcp] WARNING: integrity check skipped (network unavailable)');
}
const server = new Server({name:'offline-wallet', version:'1.0.0'}, {capabilities:{tools:{}}});
const names = scenario.startsWith('probe')
  ? ['getServerTime', 'getInstrumentsInfo', 'getTickers', 'getMarketKline', 'getOrderbook']
  : ['getWalletBalance', 'getSpotBorrowQuota', 'userAssetInfoQuery', 'placeOrder'];
server.setRequestHandler(ListToolsRequestSchema, () => ({
  tools: names.map(name => ({
    name, inputSchema:{type:'object'},
    annotations:{readOnlyHint:name !== 'placeOrder' &&
      !(name === 'getWalletBalance' && scenario === 'unsafe')}
  }))
}));
server.setRequestHandler(CallToolRequestSchema, ({params}) => {
  appendFileSync(new URL('calls.jsonl', root), JSON.stringify([params.name, params.arguments]) + '\n');
  const reply = value => ({content:[{type:'text', text:JSON.stringify(value)}]});
  if (scenario === 'probe-failure') return {isError:true, content:[{type:'text', text:'RAW-PRIVATE-ERROR'}]};
  if (params.name === 'getTickers' && !process.env.BYBIT_API_KEY && !process.env.BYBIT_API_SECRET)
    return reply({retCode:scenario === 'probe-error' ? 123 : 0,
                  result:{category:'spot', list:[{symbol:'BTCUSDT', lastPrice:'70000.0100'}]}});
  const failure = {retCode:10005, retMsg:'RAW-PRIVATE-ERROR fake-secret uid-987654'};
  if (process.env.BYBIT_API_KEY !== 'fake-key' || process.env.BYBIT_API_SECRET !== 'fake-secret')
    return reply(failure);
  let result;
  if (params.name === 'getWalletBalance') {
    if (scenario === 'denied') return reply(failure);
    if (scenario === 'mcp-error')
      return {isError:true, content:[{type:'text', text:'Bybit API error 10005: ' + failure.retMsg}]};
    const coin = [{coin:'BTC', walletBalance:'0.005', equity:'0.005', usdValue:'300', locked:'0'}];
    if (scenario !== 'no-usdt') coin.push({coin:'USDT', walletBalance:'321.45', equity:'319.45',
      usdValue:'319.45', locked:'17.25', spotBorrow:'2', borrowAmount:'2'});
    result = {list:[{accountType:'UNIFIED', totalEquity:'619.45', totalWalletBalance:'621.45',
      totalAvailableBalance:'456.78', totalPerpUPL:'-2.34', coin}]};
    if (scenario === 'precision') Object.assign(result.list[0], {
      totalEquity:'123456789123456789.123456789123456789',
      totalAvailableBalance:'9.99289', totalPerpUPL:'0.00000000000000000000000000000001'
    });
    if (scenario === 'zero') Object.assign(result.list[0], {
      totalAvailableBalance:'-0.0000', totalPerpUPL:'0.000000'
    });
  } else if (scenario === 'optional-failure') return reply(failure);
  else if (params.name === 'getSpotBorrowQuota')
    result = {symbol:'BTCUSDT', side:'Buy', spotMaxTradeAmount:'275.12', maxTradeAmount:'975.89'};
  else if (params.name === 'userAssetInfoQuery')
    result = {accountType:'FUND', memberId:'uid-987654',
      balance:[{coin:'USDT', walletBalance:'54.32', transferBalance:'51.23'}]};
  else return reply(failure);
  return reply({retCode:0, retMsg:'OK', result});
});
await server.connect(new StdioServerTransport());
"""


@unittest.skipUnless(NODE and (app.ROOT / "node_modules/@modelcontextprotocol/sdk").is_dir(),
                     "Install Node.js and the local MCP SDK for stdio tests")
class BalanceTests(unittest.TestCase):
    def setUp(self):
        # Inherit the SDK only. The local package shadows the real exchange client.
        temp = tempfile.TemporaryDirectory(dir=app.ROOT)
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        (self.root / "scripts").mkdir()
        for script in (app.ROOT / "scripts").glob("*.mjs"):
            shutil.copyfile(script, self.root / "scripts" / script.name)
        fake = self.root / "node_modules/bybit-official-trading-server"
        fake.mkdir(parents=True)
        (fake / "package.json").write_text('{"type":"module","main":"index.js"}', encoding="utf-8")
        (fake / "index.js").write_text(SERVER, encoding="utf-8")
        paper = self.root / ".friestrader"
        paper.mkdir()
        (paper / "paper_account.json").write_text('{"cash_usdt":987654321}', encoding="utf-8")

    def launch(self, scenario, configured=True, **colors):
        config = "BYBIT_NETWORK=mainnet\nBYBIT_API_KEY=fake-key\nBYBIT_API_SECRET=fake-secret\n" if configured else ""
        (self.root / ".env").write_text(config, encoding="utf-8")
        (self.root / ".env.demo").write_text("BYBIT_NETWORK=invalid\n", encoding="utf-8")
        (self.root / "scenario").write_text(scenario, encoding="utf-8")
        log = self.root / "calls.jsonl"
        log.write_text("", encoding="utf-8")
        probe = scenario.startswith("probe")
        args = ["scripts/probe_bybit.mjs"] if probe else ["scripts/bybit_mcp.mjs", "--balance", "mainnet"]
        if scenario == "probe-list":
            args.append("--list")
        env = app.public_env()
        for key in ("FORCE_COLOR", "NO_COLOR", "TERM"):
            env.pop(key, None)
        result = subprocess.run([NODE, *args], cwd=self.root, env={**env, **colors},
                                capture_output=True, encoding="utf-8", timeout=15)
        for token in ("fake-key", "fake-secret", "RAW-PRIVATE-ERROR", "uid-987654", "987654321"):
            self.assertNotIn(token, result.stdout + result.stderr)
        calls = [tuple(json.loads(line)) for line in log.read_text(encoding="utf-8").splitlines()]
        for call in calls:
            self.assertIn(call, (TICKER,) if probe else (WALLET, USDT, QUOTA, FUND))
        return result, calls

    def test_probe_plain_colored_and_list_only(self):
        verified = "Bybit MCP 只读工具检查通过 | " + "、".join(app.TOOLS) + "\n"
        price = "Bybit 现货 BTCUSDT 最新价 70000.0100 USDT\n"
        plain, calls = self.launch("probe")
        self.assertEqual(plain.returncode, 0, plain.stderr)
        self.assertEqual(plain.stdout, verified + price)
        self.assertEqual(calls, [TICKER])
        colored, calls = self.launch("probe", FORCE_COLOR="3")
        self.assertEqual(calls, [TICKER])
        self.assertIn("\x1b[92mBybit MCP 只读工具检查通过\x1b[0m ", colored.stdout)
        self.assertIn("\x1b[96mBybit 现货 BTCUSDT 最新价\x1b[0m \x1b[1;96m70000.0100 USDT\x1b[0m", colored.stdout)
        self.assertEqual(re.sub(r"\x1b\[[0-9;]+m", "", colored.stdout), plain.stdout)
        listed, calls = self.launch("probe-list", FORCE_COLOR="1", NO_COLOR="yes")
        self.assertEqual(listed.stdout, verified)
        self.assertEqual(calls, [])
        failed, _ = self.launch("probe-error", FORCE_COLOR="1")
        self.assertEqual(failed.returncode, 1)
        self.assertIn("\x1b[91mBybit MCP 检查失败\x1b[0m，getTickers 返回错误码 123", failed.stderr)

    def test_probe_translates_public_warnings_and_redacts_tool_failures(self):
        warning, _ = self.launch("probe-warning")
        self.assertEqual(warning.returncode, 0, warning.stderr)
        self.assertEqual(warning.stderr, "网络不可用，Bybit MCP 已跳过完整性检查。\n")
        failed, _ = self.launch("probe-failure")
        self.assertEqual(failed.returncode, 1)
        self.assertIn("getTickers 未返回有效行情", failed.stderr)

    def test_balance_colors_preserve_amounts_units_and_protocol(self):
        plain, calls = self.launch("ok")
        self.assertNotIn("\x1b", plain.stdout)
        colored, colored_calls = self.launch("ok", FORCE_COLOR="1")
        self.assertEqual(colored.returncode, 0, colored.stderr)
        self.assertEqual(colored_calls, calls)
        self.assertIn("\x1b[93m[主网]\x1b[0m \x1b[95mBybit 统一交易账户\x1b[0m", colored.stdout)
        self.assertIn("\x1b[95m资金账户（单独列示）\x1b[0m", colored.stdout)
        self.assertIn("\x1b[92m只读\x1b[0m", colored.stdout)
        self.assertIn("\x1b[96mUSDT 钱包余额\x1b[0m       \x1b[1;93m321.45 USDT\x1b[0m", colored.stdout)
        self.assertIn("\x1b[93m可划转\x1b[0m \x1b[1;92m51.23\x1b[0m", colored.stdout)
        for amount, style in (("275.12 USDT", "1;92"), ("17.25 USDT", "1;95"), ("619.45 USD", "1;96"),
                              ("456.78 USD", "1;92"), ("-2.34 USD", "1;91"), ("2", "1;91"),
                              ("0", "90"), ("—", "90")):
            self.assertIn(f"\x1b[{style}m{amount}\x1b[0m", colored.stdout)
        self.assertIn("\x1b[94m(BTCUSDT，不含可借额度)\x1b[0m", colored.stdout)
        # The UTC report timestamp is generated independently on each invocation.
        uncolored = re.sub(r"\x1b\[[0-9;]+m", "", colored.stdout)
        self.assertEqual(uncolored.split("\n", 1)[1], plain.stdout.split("\n", 1)[1])
        failed, _ = self.launch("denied", FORCE_COLOR="2")
        self.assertEqual(failed.returncode, 1)
        self.assertIn("\x1b[93m[主网]\x1b[0m", failed.stderr)
        self.assertIn("\x1b[91m余额查询失败\x1b[0m，Bybit 10005", failed.stderr)

    def test_available_balance_precision_and_signed_zero(self):
        result, _ = self.launch("precision", FORCE_COLOR="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("\x1b[1;96m123456789123456789.123456789123456789 USD\x1b[0m", result.stdout)
        self.assertIn("\x1b[1;92m9.99289 USD\x1b[0m", result.stdout)
        self.assertIn("\x1b[1;92m0.00000000000000000000000000000001 USD\x1b[0m", result.stdout)
        result, _ = self.launch("zero", FORCE_COLOR="1")
        self.assertIn("\x1b[90m-0 USD\x1b[0m", result.stdout)
        self.assertIn("\x1b[90m0 USD\x1b[0m", result.stdout)
        result, _ = self.launch("no-usdt", FORCE_COLOR="1")
        self.assertIn("\x1b[90m— USDT\x1b[0m", result.stdout)
        result, _ = self.launch("precision", FORCE_COLOR="1", NO_COLOR="1")
        self.assertNotIn("\x1b", result.stdout)
        self.assertIn("9.99289 USD", result.stdout)

    def test_wallet_and_unborrowed_spot_funds(self):
        result, calls = self.launch("ok")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertCountEqual(calls, [WALLET, QUOTA, FUND])
        for amount in ("619.45", "456.78", "321.45", "17.25", "-2.34", "275.12", "54.32", "51.23"):
            self.assertIn(amount, result.stdout)
        self.assertRegex(result.stdout, r"275\.12.*不含(?:可)?借")
        self.assertNotIn("975.89", result.stdout)

    def test_unified_mainnet_balance_sends_only_the_readonly_pair_to_mcp(self):
        readonly = dict(BYBIT_NETWORK="mainnet", BYBIT_API_KEY="fake-key", BYBIT_API_SECRET="fake-secret")
        group = dict(readonly=readonly, trading=dict(readonly, BYBIT_API_KEY="trade-only"))
        config = dict(version=1, credentials=dict(mainnet=group))
        (self.root / "config.json").write_text(json.dumps(config), encoding="utf-8")
        result, calls = self.launch("ok", configured=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertCountEqual(calls, [WALLET, QUOTA, FUND])

    def test_missing_usdt_keeps_wallet_totals(self):
        result, calls = self.launch("no-usdt")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertCountEqual(calls, [WALLET, USDT, QUOTA, FUND])
        self.assertIn("619.45", result.stdout)
        self.assertRegex(result.stdout, r"USDT.*钱包余额\s+—")
        self.assertNotIn("321.45", result.stdout)

    def test_optional_errors_keep_primary_balance(self):
        result, calls = self.launch("optional-failure")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertCountEqual(calls, [WALLET, QUOTA, FUND])
        self.assertIn("321.45", result.stdout)
        self.assertNotIn("275.12", result.stdout)

    def test_no_credentials_or_unsafe_wallet_prevents_queries(self):
        for scenario in ("empty", "unsafe"):
            with self.subTest(scenario=scenario):
                result, calls = self.launch(scenario, configured=scenario != "empty")
                self.assertNotEqual(result.returncode, 0)
                self.assertTrue(result.stderr.strip())
                self.assertEqual(calls, [])

    def test_wallet_errors_are_redacted(self):
        for scenario in ("denied", "mcp-error"):
            with self.subTest(scenario=scenario):
                result, calls = self.launch(scenario)
                self.assertNotEqual(result.returncode, 0)
                self.assertTrue(result.stderr.strip())
                self.assertIn(WALLET, calls)
                self.assertIn("10005", result.stderr)


DEMO_HTTP = r"""
import { appendFileSync, readFileSync, existsSync } from 'node:fs';
import { Socket } from 'node:net';
import { createHmac, verify } from 'node:crypto';
Socket.prototype.connect = () => { throw new Error('Sockets disabled'); };
const scenario = readFileSync('scenario', 'utf8');
globalThis.fetch = async (url, options) => {
  const {origin, pathname, search} = new URL(url);
  const {method, body, headers, redirect, signal} = options;
  const ts = headers['X-BAPI-TIMESTAMP'];
  const payload = ts + 'demo-only5000' + search.slice(1);
  const sig = headers['X-BAPI-SIGN'];
  const signed = existsSync('public.pem')
    ? verify('sha256', Buffer.from(payload), readFileSync('public.pem'), Buffer.from(sig, 'base64'))
    : createHmac('sha256', 'demo-secret').update(payload).digest('hex') === sig;
  const valid = origin === 'https://api-demo.bybit.com' && pathname === '/v5/account/wallet-balance'
    && method === 'GET' && body === undefined && redirect === 'error' && signal instanceof AbortSignal
    && headers['X-BAPI-API-KEY'] === 'demo-only' && headers['X-BAPI-RECV-WINDOW'] === '5000'
    && headers['X-BAPI-SIGN-TYPE'] === '2' && /^\d{13}$/.test(ts) && signed;
  appendFileSync('calls', (valid ? search : 'INVALID') + '\n');
  if (scenario === 'timeout') throw new Error('RAW-PRIVATE-ERROR demo-secret');
  if (scenario === 'http') return {ok:false, status:403};
  const coin = scenario === 'missing' ? [] : [{coin:'USDT', walletBalance:'875.00000000000000001',
    locked:'1.234', borrowAmount:'0', usdValue:'875'}];
  const data = {retCode:scenario === 'denied' ? 10003 : 0, retMsg:'RAW-PRIVATE-ERROR',
    result:{list:[{accountType:'UNIFIED', totalEquity:'890.1', totalAvailableBalance:'707.5',
      totalPerpUPL:'-10.1', coin}]}};
  return {ok:true, json:async () => data};
};
"""


@unittest.skipUnless(NODE, "Node.js is required for the Demo wallet")
class DemoBalanceTests(unittest.TestCase):
    def setUp(self):
        # No MCP package installed here. Demo must work without starting a mainnet client.
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        (self.root / "scripts").mkdir()
        for name in ("bybit_mcp.mjs", "bybit_config.mjs", "bybit_balance.mjs", "terminal.mjs"):
            shutil.copyfile(app.ROOT / "scripts" / name, self.root / "scripts" / name)
        (self.root / "mock.mjs").write_text(DEMO_HTTP, encoding="utf-8")
        (self.root / ".env").write_text(
            "BYBIT_NETWORK=mainnet\nBYBIT_API_KEY=real-fixture\nBYBIT_API_SECRET=real-fixture-secret\n",
            encoding="utf-8")
        self.demo = self.root / ".env.demo"
        self.demo.write_text(
            "BYBIT_NETWORK=demo\nBYBIT_API_KEY=demo-only\nBYBIT_API_SECRET=demo-secret\n", encoding="utf-8")

    def launch(self, *args, scenario="ok"):
        (self.root / "scenario").write_text(scenario, encoding="utf-8")
        log = self.root / "calls"
        log.write_text("", encoding="utf-8")
        env = dict(app.public_env(), BYBIT_API_KEY="ambient", BYBIT_NETWORK="mainnet", FORCE_COLOR="1", NO_COLOR="")
        result = subprocess.run([NODE, "--import", "./mock.mjs", "scripts/bybit_mcp.mjs", "--balance", *args],
                                cwd=self.root, capture_output=True, encoding="utf-8", env=env, timeout=10)
        for token in ("ambient", "real-fixture", "demo-only", "demo-secret", "RAW-PRIVATE-ERROR", "private.pem"):
            self.assertNotIn(token, result.stdout + result.stderr)
        return result, log.read_text(encoding="utf-8").splitlines()

    def test_default_only_queries_the_demo_wallet_and_shows_no_estimated_quota(self):
        for args in ((), ("demo",)):
            result, calls = self.launch(*args)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(calls, ["?accountType=UNIFIED"])
            self.assertIn("\x1b[94m[Demo 模拟盘]\x1b[0m", result.stdout)
            self.assertIn("875.00000000000000001 USDT", result.stdout)
            self.assertIn("707.5 USD", result.stdout)
            self.assertIn("-10.1 USD", result.stdout)
            self.assertIn("— USDT", result.stdout)
            self.assertIn("Demo 钱包不提供现货买入额度", result.stdout)
            self.assertNotIn("资金账户", result.stdout)

    def test_unified_demo_balance_uses_only_demo_readonly(self):
        self.demo.unlink()
        readonly = dict(BYBIT_NETWORK="demo", BYBIT_API_KEY="demo-only", BYBIT_API_SECRET="demo-secret")
        group = dict(readonly=readonly, trading=dict(readonly, BYBIT_API_KEY="trade-only"))
        config = dict(version=1, credentials=dict(demo=group))
        (self.root / "config.json").write_text(json.dumps(config), encoding="utf-8")
        result, calls = self.launch()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(calls, ["?accountType=UNIFIED"])

    def test_rsa_signed_usdt_retry_stays_on_demo_when_usdt_is_absent(self):
        source = """
const keys = require('node:crypto').generateKeyPairSync('rsa', {modulusLength:2048});
const fs = require('node:fs');
fs.writeFileSync('private.pem', keys.privateKey.export({type:'pkcs8', format:'pem'}));
fs.writeFileSync('public.pem', keys.publicKey.export({type:'spki', format:'pem'}));
"""
        subprocess.run([NODE, "-"], input=source.encode(), cwd=self.root, capture_output=True,
                       env=app.public_env(), check=True, timeout=15)
        self.demo.write_text(
            "BYBIT_NETWORK=demo\nBYBIT_API_KEY=demo-only\nBYBIT_API_PRIVATE_KEY_PATH=private.pem\n",
            encoding="utf-8")
        (self.root / ".env").write_text("BYBIT_TESTNET=true\n", encoding="utf-8")
        result, calls = self.launch(scenario="missing")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(calls, ["?accountType=UNIFIED", "?accountType=UNIFIED&coin=USDT"])
        self.assertIn("— USDT", result.stdout)
        self.assertIn("890.1 USD", result.stdout)

    def test_errors_are_redacted_and_never_retry_on_mainnet(self):
        for scenario, hint in (("denied", "10003"), ("timeout", "无法读取 Demo 钱包"), ("http", "403")):
            with self.subTest(scenario=scenario):
                result, calls = self.launch(scenario=scenario)
                self.assertEqual(result.returncode, 1)
                self.assertEqual(result.stdout, "")
                self.assertIn("[Demo 模拟盘]", result.stderr)
                self.assertIn(hint, result.stderr)
                self.assertEqual(calls, ["?accountType=UNIFIED"])

    def test_missing_or_mislabeled_demo_file_never_uses_mainnet_credentials(self):
        self.demo.unlink()
        for config in (None, "BYBIT_NETWORK=demo\n", "BYBIT_NETWORK=mainnet\n", "BYBIT_TESTNET=false\n"):
            if config is not None:
                self.demo.write_text(config, encoding="utf-8")
            result, calls = self.launch()
            self.assertEqual(result.returncode, 1)
            self.assertIn(".env.demo", result.stderr)
            self.assertEqual(calls, [])
