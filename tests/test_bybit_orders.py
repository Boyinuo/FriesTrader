"""Exercise the private gateway in a temporary directory with sockets disabled."""
from contextlib import redirect_stdout
from datetime import date
from decimal import Decimal
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from scripts import live_ledger as ledger


NODE = shutil.which("node")
GATEWAY = Path(__file__).resolve().parents[1] / "scripts" / "bybit_orders.mjs"
CONFIG = 'BYBIT_NETWORK=mainnet\nBYBIT_API_KEY=demo-key\nBYBIT_API_SECRET="demo#secret"\n'
KEY_ID = hashlib.sha256(b"mainnet:demo-key").hexdigest()
DEMO_CONFIG = 'BYBIT_NETWORK=demo\nBYBIT_API_KEY=sim-key\nBYBIT_API_SECRET="sim#secret"\n'
DEMO_ID = hashlib.sha256(b"demo:sim-key").hexdigest()
DAY = "2025-01-06"


def link_id(key, symbol="BTCUSDT"):
    return "ft-" + hashlib.sha256(f"{key}|{DAY}|{symbol}".encode()).hexdigest()[:32]


LINK = link_id(KEY_ID)
IDENTITY = {"op": "identity", "network": "mainnet"}
QUOTA = dict(IDENTITY, op="quota", symbol="BTCUSDT", side="Buy", keyId=KEY_ID)
STATUS = dict(QUOTA, op="status", orderLinkId=LINK)
CREATE = dict(STATUS, op="create", price="70000.01", qty="0.00009235", confirm="SUBMIT_MAINNET")
ACK = {"orderLinkId": LINK, "orderId": "123456789"}
DEMO_QUOTA = dict(QUOTA, network="demo", keyId=DEMO_ID)
DEMO_CREATE = dict(CREATE, network="demo", keyId=DEMO_ID, orderLinkId=link_id(DEMO_ID), confirm="SUBMIT_DEMO")
DEMO_ACK = dict(ACK, orderLinkId=DEMO_CREATE["orderLinkId"])
FILL = dict(ACK, symbol="BTCUSDT", side="Buy", orderType="Limit", isLeverage="0", timeInForce="IOC",
            orderStatus="Filled", qty=CREATE["qty"], price=CREATE["price"], cumExecQty=CREATE["qty"],
            cumExecValue="6.46450092", cumFeeDetail={"BTC": "0.00000009"})
EMPTY = {"category": "spot", "list": []}

# The stand-in checks signatures against the exact bytes received and only records
# the route, method, payload and validity. No actual key or signature is logged.
MOCK = r"""
import { Socket } from 'node:net';
import { appendFileSync, readFileSync, existsSync, writeFileSync } from 'node:fs';
import { createHmac, verify } from 'node:crypto';
Socket.prototype.connect = () => { throw new Error('No network'); };
globalThis.Date = class extends Date {
  static now() { return Date.parse('2025-01-06T12:00:00Z'); }
  constructor() { super(Date.now()); }
};
const responses = JSON.parse(readFileSync('responses.json', 'utf8'));
globalThis.fetch = async (url, options) => {
  const {method, body, headers, redirect, signal} = options;
  const uri = new URL(url);
  const demo = uri.origin === 'https://api-demo.bybit.com';
  const key = demo ? 'sim-key' : 'demo-key';
  const text = headers['X-BAPI-TIMESTAMP'] + key + '5000' + (body ?? uri.search.slice(1));
  const sig = headers['X-BAPI-SIGN'];
  const verified = existsSync('public.pem')
    ? verify('sha256', Buffer.from(text), readFileSync('public.pem'), Buffer.from(sig,'base64'))
    : sig === createHmac('sha256', demo ? 'sim#secret' : 'demo#secret').update(text).digest('hex');
  const valid = verified && headers['X-BAPI-API-KEY'] === key
    && headers['X-BAPI-RECV-WINDOW'] === '5000' && redirect === 'error' && signal instanceof AbortSignal;
  appendFileSync('calls.jsonl', JSON.stringify({
    method, origin:uri.origin, path:uri.pathname, valid,
    params:body ? JSON.parse(body) : Object.fromEntries(uri.searchParams),
  }) + '\n');
  const next = responses.shift();
  if (next?.stop) writeFileSync('.friestrader/AUTO_STOP', '');
  if (next?.replaceConfig) writeFileSync('config.json', JSON.stringify(next.replaceConfig));
  if (!next || next.networkError) throw new Error('RAW-PRIVATE-ERROR timeout demo#secret');
  return {ok: !next.httpError, json: async () => next};
};
"""


def ok(result):
    return {"retCode": 0, "result": result}


def demo_wallet(available="100", **overrides):
    coin = dict(coin="USDT", walletBalance="100", equity="100", usdValue="100",
                locked="1.2", totalOrderIM="2.5", totalPositionIM="4", bonus="0.5",
                borrowAmount="0.00", spotBorrow="0", accruedInterest="0")
    coin.update(overrides)
    return ok({"list": [dict(accountType="UNIFIED", totalAvailableBalance=available, coin=[coin])]})


@unittest.skipUnless(NODE, "Node is needed for the signed spot gateway tests")
class GatewayTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        (self.root / "scripts").mkdir()
        for name in (GATEWAY.name, "bybit_config.mjs"):
            shutil.copyfile(GATEWAY.with_name(name), self.root / "scripts" / name)
        (self.root / "mock.mjs").write_text(MOCK, encoding="utf-8")
        self.config = self.root / ".env.trading"
        self.config.write_text(CONFIG, encoding="utf-8-sig")
        self.demo_config = self.root / ".env.trading.demo"
        self.demo_config.write_text(DEMO_CONFIG, encoding="utf-8-sig")
        self.unified = self.root / "config.json"
        self.env = {k: v for k, v in os.environ.items() if k.upper() in {"PATH", "SYSTEMROOT", "TEMP", "TMP"}}
        self.env.update(BYBIT_API_KEY="ambient", BYBIT_API_SECRET="ambient", BYBIT_NETWORK="demo")
        self.state = self.root / ".friestrader"
        self.state.mkdir()
        (self.state / "running.lock").write_text(str(os.getpid()), encoding="ascii")
        self.authorize()

    def authorize(self, request=CREATE, *, settings=None, ledger=None, intent=None, prior=None):
        network = request["network"]
        config = dict(enabled=True, network=network, symbols=["BTCUSDT", "ETHUSDT"], allocation_usdt=100,
                      max_orders_per_day=4, max_order_usdt=15, max_daily_usdt=30)
        pending = {k: request[k] for k in ("symbol", "side", "orderLinkId", "qty", "price")}
        pending.update(date=DAY, status="Pending")
        pending.update(intent or {})
        book = dict(network=network, keyId=request["keyId"], version=1, allocation="100", last_cycle=DAY,
                    orders=[*(prior or []), pending])
        config.update(settings or {})
        book.update(ledger or {})
        (self.state / "auto.json").write_text(json.dumps(config), encoding="utf-8-sig")
        (self.state / f"auto-{network}.json").write_text(json.dumps(book), encoding="utf-8")

    def call(self, request, *responses):
        (self.root / "responses.json").write_text(json.dumps(responses), encoding="utf-8")
        log = self.root / "calls.jsonl"
        log.write_text("", encoding="utf-8")
        proc = subprocess.run([NODE, "--import", "./mock.mjs", "scripts/bybit_orders.mjs"],
                              input=json.dumps(request), capture_output=True, cwd=self.root,
                              env=self.env, encoding="utf-8", timeout=10)
        for value in ("RAW-PRIVATE-ERROR", "demo-key", "demo#secret", "sim-key", "sim#secret", "ambient", "test key.pem"):
            self.assertNotIn(value, proc.stdout + proc.stderr)
        self.assertEqual(proc.stderr, "")
        self.assertEqual(len(proc.stdout.splitlines()), 1)
        result = json.loads(proc.stdout)
        self.assertEqual(proc.returncode, 0 if result["ok"] else 1)
        self.calls = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
        for call in self.calls:
            self.assertTrue(call["valid"])
            host = "api-demo" if request["network"] == "demo" else "api"
            self.assertEqual(call["origin"], f"https://{host}.bybit.com")
        return result

    def test_python_to_node_order_and_reconciliation(self):
        # Use the production subprocess boundary with an isolated, socket-disabled
        # copy of the gateway. Each process sees a response for its exact route.
        entry = self.root / "scripts" / GATEWAY.name
        entry.write_text("import '../mock.mjs';\n" + GATEWAY.read_text(encoding="utf-8"), encoding="utf-8")
        mock = MOCK.replace("responses.shift()", "responses[uri.pathname]")
        (self.root / "mock.mjs").write_text(mock, encoding="utf-8")
        replies = {
            "/v5/order/spot-borrow-check": ok(dict(symbol="BTCUSDT", side="Buy", spotMaxTradeAmount="8")),
            "/v5/order/create": ok(ACK),
            "/v5/order/realtime": ok(dict(category="spot", list=[dict(FILL, updatedTime="1736164800000")])),
        }
        (self.root / "responses.json").write_text(json.dumps(replies), encoding="utf-8")
        path = self.state / "auto-mainnet.json"
        self.authorize(ledger={"orders": [], "last_cycle": None})
        with patch.object(ledger, "GATEWAY", entry), redirect_stdout(io.StringIO()):
            book = ledger.load_book(path, "mainnet", Decimal(100), private=True)
            row = dict(date=DAY, symbol="BTCUSDT", side="Buy", price=CREATE["price"], qty=CREATE["qty"],
                       tiers=[], quote_step="0.00000001", base_step="0.00000001",
                       orderLinkId=ledger.link_id(book["keyId"], DAY, "BTCUSDT"))
            ledger.check_funds(book, row)
            book["last_cycle"] = DAY
            ledger.submit(path, book, row)
            confirmed = ledger.load_book(path, "mainnet")
            ledger.sync(path, confirmed)
            cash, positions, _, _ = ledger.portfolio(confirmed, date.fromisoformat(DAY))
        self.assertEqual(cash, Decimal("93.53549908"))
        self.assertEqual(positions["BTCUSDT"]["quantity"], Decimal("0.00009226"))
        calls = [json.loads(line) for line in (self.root / "calls.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertEqual([c["method"] for c in calls], ["GET", "POST", "GET"])
        self.assertTrue(all(c["valid"] for c in calls))

    def test_identity_and_wrong_config_are_offline(self):
        self.assertEqual(self.call(IDENTITY), {"ok": True, "result": {"keyId": KEY_ID}})
        self.assertEqual(self.calls, [])
        (self.root / ".env").write_text(CONFIG, encoding="utf-8")
        self.config.unlink()
        self.assertFalse(self.call(CREATE)["ok"])
        self.assertEqual(self.calls, [])
        for bad in (CONFIG.replace("mainnet", "demo"), CONFIG.replace("BYBIT_NETWORK=mainnet", ""),
                    CONFIG + "BYBIT_NETWORK=mainnet", CONFIG + "BYBIT_API_PRIVATE_KEY_PATH=unused.pem",
                    CONFIG + "BYBIT_API_URL=https://invalid.invalid"):
            self.config.write_text(bad, encoding="utf-8")
            self.assertFalse(self.call(CREATE)["ok"])
            self.assertEqual(self.calls, [])

    def unified_config(self):
        main = dict(BYBIT_NETWORK="mainnet", BYBIT_API_KEY="demo-key", BYBIT_API_SECRET="demo#secret")
        demo = dict(BYBIT_NETWORK="demo", BYBIT_API_KEY="sim-key", BYBIT_API_SECRET="sim#secret")
        credentials = {item["BYBIT_NETWORK"]: dict(trading=item, readonly=dict(item, BYBIT_API_KEY="readonly"))
                       for item in (main, demo)}
        rules = dict(execution=dict(mode="dry_run", category="spot", quote_coin="USDT"),
                     universe=dict(symbols=["BTCUSDT", "ETHUSDT"]))
        auto = json.loads((self.state / "auto.json").read_bytes())
        return dict(version=1, credentials=credentials, spot=dict(auto=auto, risk_rules=rules))

    def test_unified_authorization_uses_only_spot_and_matching_trading_credentials(self):
        data = self.unified_config()
        self.unified.write_text(json.dumps(data), encoding="utf-8-sig")
        self.config.write_text("bad", encoding="utf-8")
        self.demo_config.write_text("bad", encoding="utf-8")
        (self.state / "auto.json").write_text("bad", encoding="utf-8")
        self.assertEqual(self.call(IDENTITY)["result"]["keyId"], KEY_ID)
        self.assertEqual(self.call(dict(IDENTITY, network="demo"))["result"]["keyId"], DEMO_ID)
        self.assertEqual(self.call(CREATE, ok(ACK))["result"], ACK)
        data["spot"]["auto"]["symbols"] = []
        self.unified.write_text(json.dumps(data), encoding="utf-8")
        self.assertEqual(self.call(CREATE, ok(ACK))["result"], ACK)
        data["spot"]["risk_rules"]["universe"]["symbols"] = ["ETHUSDT"]
        self.unified.write_text(json.dumps(data), encoding="utf-8")
        self.assertTrue(self.call(CREATE, ok(ACK))["notSent"])
        self.assertEqual(self.calls, [])

    def test_unified_invalid_or_missing_trading_group_never_falls_back(self):
        data = self.unified_config()
        main = data["credentials"]["mainnet"]
        pair = main["trading"]
        for bad in (None, dict(pair, BYBIT_NETWORK="demo"), dict(pair, BYBIT_API_KEY=""),
                    dict(pair, BYBIT_API_SECRET=42), dict(pair, BYBIT_API_PRIVATE_KEY_PATH="test key.pem"),
                    dict(pair, BYBIT_API_URL="bad")):
            main["trading"] = bad
            self.unified.write_text(json.dumps(data), encoding="utf-8")
            result = self.call(CREATE, ok(ACK))
            self.assertTrue(result["notSent"])
            self.assertIn("config.json", result["error"])
            self.assertNotIn(".env", result["error"])
            self.assertEqual(self.calls, [])
        main["trading"] = pair
        text = json.dumps(data).replace('"enabled": true', '"enabled": false, "enabled": true')
        self.unified.write_text(text, encoding="utf-8")
        self.assertTrue(self.call(CREATE, ok(ACK))["notSent"])
        self.unified.unlink()
        (self.state / "config.required").touch()
        self.assertTrue(self.call(CREATE, ok(ACK))["notSent"])
        self.assertEqual(self.calls, [])

    def test_demo_rechecks_unified_settings_and_credentials_before_post(self):
        self.authorize(DEMO_CREATE)
        for change in ("disable", "rotate"):
            data = self.unified_config()
            self.unified.write_text(json.dumps(data), encoding="utf-8")
            if change == "disable":
                data["spot"]["auto"]["enabled"] = False
            else:
                data["credentials"]["demo"]["trading"]["BYBIT_API_SECRET"] = "rotated"
            result = self.call(DEMO_CREATE, dict(demo_wallet(), replaceConfig=data), ok(DEMO_ACK))
            self.assertTrue(result["notSent"])
            self.assertEqual([call["method"] for call in self.calls], ["GET"])

    def test_network_and_key_must_match_the_selected_file_without_fallback(self):
        identity = dict(IDENTITY, network="demo")
        self.assertEqual(self.call(identity)["result"]["keyId"], DEMO_ID)
        self.assertEqual(self.call(IDENTITY)["result"]["keyId"], KEY_ID)
        for req in (dict(IDENTITY, network="testnet"), dict(QUOTA, keyId=DEMO_ID),
                    dict(DEMO_QUOTA, keyId=KEY_ID), dict(DEMO_CREATE, confirm="SUBMIT_MAINNET")):
            self.assertFalse(self.call(req)["ok"])
            self.assertEqual(self.calls, [])
        self.demo_config.unlink()
        self.assertFalse(self.call(identity)["ok"])
        self.assertEqual(self.call(IDENTITY)["result"]["keyId"], KEY_ID)
        for bad in (CONFIG, DEMO_CONFIG.replace("BYBIT_NETWORK=demo", "BYBIT_TESTNET=true"),
                    DEMO_CONFIG.replace("BYBIT_NETWORK=demo", ""),
                    DEMO_CONFIG + "BYBIT_NETWORK=demo", DEMO_CONFIG + "BYBIT_TESTNET=false"):
            self.demo_config.write_text(bad, encoding="utf-8")
            self.assertFalse(self.call(identity)["ok"])
            self.assertEqual(self.calls, [])
        self.demo_config.write_text(DEMO_CONFIG, encoding="utf-8")
        self.config.unlink()
        self.assertFalse(self.call(IDENTITY)["ok"])
        self.assertEqual(self.call(identity)["result"]["keyId"], DEMO_ID)

    def test_demo_buy_budget_uses_free_usdt_and_caps_by_account_availability(self):
        for response, cap in (
            (demo_wallet(), "91.8"),
            (demo_wallet(equity="80", usdValue="80"), "71.8"),
            (demo_wallet(locked="1.20000000000000000001"), "91.79999999999999999999"),
            (demo_wallet(available="5.0000001"), "5.0000001"),
            (demo_wallet(available="10.75", usdValue="125"), "8.6"),
            (demo_wallet(available="10.75", usdValue="95"), "10.75"),
            (demo_wallet(locked="100"), "0"),
        ):
            with self.subTest(cap=cap):
                self.assertEqual(self.call(DEMO_QUOTA, response)["result"],
                                 dict(symbol="BTCUSDT", side="Buy", spotMaxTradeAmount=cap))
                self.assertEqual(self.calls, [dict(method="GET", origin="https://api-demo.bybit.com",
                                                  path="/v5/account/wallet-balance", valid=True,
                                                  params=dict(accountType="UNIFIED", coin="USDT"))])

    def test_demo_blind_or_borrowed_wallet_cannot_authorize_a_post(self):
        self.authorize(DEMO_CREATE)
        fields = demo_wallet()["result"]["list"][0]["coin"][0]
        invalid = [demo_wallet(**{key: None}) for key in fields]
        invalid += [demo_wallet(available=""), demo_wallet(coin="BTC"), demo_wallet(usdValue="0"),
                    demo_wallet(borrowAmount="0.000000001"), demo_wallet(spotBorrow="0.01"),
                    demo_wallet(accruedInterest="0.0001"), demo_wallet(totalOrderIM=""),
                    demo_wallet(locked="-1"), demo_wallet(walletBalance="NaN"),
                    ok({"list": []}), {"networkError": True}, {"retCode": 10003, "result": {}}]
        for response in invalid:
            with self.subTest(response=response):
                result = self.call(DEMO_CREATE, response, ok(DEMO_ACK))
                self.assertTrue(result["notSent"])
                self.assertEqual([c["path"] for c in self.calls], ["/v5/account/wallet-balance"])

    def test_demo_buy_refreshes_budget_and_local_authorization_before_ioc(self):
        self.authorize(DEMO_CREATE)
        cost = Decimal(DEMO_CREATE["price"]) * Decimal(DEMO_CREATE["qty"])
        short = demo_wallet(available=str(cost - Decimal("0.00000000000000000001")))
        self.assertTrue(self.call(DEMO_CREATE, short, ok(DEMO_ACK))["notSent"])
        self.assertEqual(len(self.calls), 1)
        wallet = demo_wallet(available=str(cost))
        self.assertEqual(self.call(DEMO_CREATE, wallet, ok(DEMO_ACK))["result"], DEMO_ACK)
        self.assertEqual([c["path"] for c in self.calls], ["/v5/account/wallet-balance", "/v5/order/create"])
        self.assertEqual(self.calls[-1]["params"], dict(category="spot", symbol="BTCUSDT", side="Buy",
                         orderType="Limit", timeInForce="IOC", isLeverage=0, orderLinkId=DEMO_CREATE["orderLinkId"],
                         price=DEMO_CREATE["price"], qty=DEMO_CREATE["qty"]))
        self.assertTrue(self.call(DEMO_CREATE, dict(wallet, stop=True), ok(DEMO_ACK))["notSent"])
        self.assertEqual(len(self.calls), 1)

    def test_reject_overrides_or_invalid_inputs_before_network(self):
        for changes in ({"qty": "0.00"}, {"qty": "1e1"}, {"price": -1}, {"price": "NaN"},
                        {"orderLinkId": "x"}, {"side": "buy"}, {"op": "withdraw"}, {"isLeverage": 1},
                        {"network": "live"}, {"symbol": "ETHUSD"}, {"price": "0"}, {"keyId": "0" * 64},
                        {"confirm": None}, {"confirm": "SUBMIT_DEMO"}, {"orderType": "Market"}):
            with self.subTest(changes=changes):
                self.assertFalse(self.call(dict(CREATE, **changes), ok(ACK))["ok"])
                self.assertEqual(self.calls, [])

    def test_signed_buy_and_sell_quotas_preserve_precision(self):
        quote = {"symbol": "BTCUSDT", "side": "Buy", "spotMaxTradeAmount": "100.00000001"}
        self.assertEqual(self.call(QUOTA, ok(dict(quote, maxTradeAmount="1000")))["result"], quote)
        self.assertEqual(self.calls[0]["path"], "/v5/order/spot-borrow-check")
        self.assertEqual(self.calls[0]["params"], {"category": "spot", "symbol": "BTCUSDT", "side": "Buy"})
        base = dict(walletBalance="0.00009872", locked="0.00000001", borrowAmount="0", spotBorrow="0")
        wallet = {"list": [{"accountType": "UNIFIED", "coin": [dict(base, coin="BTC")]}]}
        self.assertEqual(self.call(dict(QUOTA, side="Sell"), ok(wallet))["result"],
                         dict(base, symbol="BTCUSDT", side="Sell"))
        self.assertEqual(self.calls[0]["path"], "/v5/account/wallet-balance")
        self.assertEqual(self.calls[0]["params"], {"accountType": "UNIFIED", "coin": "BTC"})
        wallet["list"][0]["coin"][0]["coin"] = "ETH"
        self.assertFalse(self.call(dict(QUOTA, side="Sell"), ok(wallet))["ok"])
        self.assertFalse(self.call(QUOTA, ok(dict(quote, spotMaxTradeAmount=None)))["ok"])

    def test_create_signed_spot_limit_ioc_only(self):
        self.assertEqual(self.call(CREATE, ok(ACK))["result"], ACK)
        self.assertEqual(self.calls, [{
            "origin": "https://api.bybit.com", "path": "/v5/order/create",
            "valid": True, "method": "POST",
            "params": dict(category="spot", symbol="BTCUSDT", side="Buy", orderType="Limit",
                           timeInForce="IOC", isLeverage=0, orderLinkId=LINK, price=CREATE["price"], qty=CREATE["qty"]),
        }])

    def test_empty_spot_allowlist_reads_current_valid_universe(self):
        path = self.state / "risk_rules.json"
        execution = dict(mode="dry_run", category="spot", quote_coin="USDT")
        rules = dict(execution=execution, universe=dict(symbols=["BTCUSDT", "ETHUSDT"]))
        self.authorize(settings={"symbols": []})
        self.assertTrue(self.call(CREATE, ok(ACK))["notSent"])
        self.assertEqual(self.calls, [])
        path.write_text(json.dumps(rules), encoding="utf-8-sig")
        self.assertEqual(self.call(CREATE, ok(ACK))["result"], ACK)
        for changes in (dict(market="crypto-perp"), dict(market=None), dict(category="linear"),
                        dict(mode="live"), dict(quote_coin="USD")):
            path.write_text(json.dumps(dict(rules, execution=dict(execution, **changes))), encoding="utf-8")
            self.assertTrue(self.call(CREATE, ok(ACK))["notSent"])
            self.assertEqual(self.calls, [])
        for symbols in (None, [], "BTCUSDT", ["ETHUSDT"], ["BTCUSDT", "BTCUSDT"],
                        ["BTCUSDT", "ethusdt"], ["BTCUSDT", None], ["BTCUSDT", "ETHUSD"]):
            path.write_text(json.dumps(dict(rules, universe=dict(symbols=symbols))), encoding="utf-8")
            self.assertTrue(self.call(CREATE, ok(ACK))["notSent"])
            self.assertEqual(self.calls, [])

    def test_nonempty_or_invalid_auto_symbols_never_expand_to_watchlist(self):
        rules = dict(execution=dict(market="spot", mode="dry_run", category="spot", quote_coin="USDT"),
                     universe=dict(symbols=["BTCUSDT", "ETHUSDT"]))
        (self.state / "risk_rules.json").write_text(json.dumps(rules), encoding="utf-8")
        path = self.state / "auto.json"
        cfg = json.loads(path.read_text(encoding="utf-8-sig"))
        del cfg["symbols"]
        for changes in ({}, dict(symbols=False), dict(symbols=["ETHUSDT"]), dict(symbols=None), dict(symbols="BTCUSDT"),
                        dict(symbols=["BTCUSDT", "BTCUSDT"]), dict(symbols=["BTCUSDT", 12]),
                        dict(symbols=["BTCUSDT"], market="stock-perp")):
            path.write_text(json.dumps(dict(cfg, **changes)), encoding="utf-8")
            self.assertTrue(self.call(CREATE, ok(ACK))["notSent"])
            self.assertEqual(self.calls, [])

    def test_create_requires_owned_lock_current_intent_and_active_settings(self):
        for changes in (
            {"settings": {"enabled": 1}}, {"settings": {"network": "demo"}},
            {"settings": {"symbols": ["ETHUSDT"]}}, {"ledger": {"keyId": "b" * 64}},
            {"ledger": {"network": "demo"}}, {"ledger": {"last_cycle": "2025-01-05"}},
            {"ledger": {"orders": []}}, {"intent": {"date": "2025-01-05"}},
            {"intent": {"orderId": "known"}}, {"intent": {"status": "Filled"}},
            {"intent": {"qty": "1"}}, {"intent": {"price": "100"}}, {"intent": {"side": "Sell"}},
            {"intent": {"symbol": "ETHUSDT"}}, {"intent": {"orderLinkId": "ft-" + "1" * 32}},
        ):
            with self.subTest(changes=changes):
                self.authorize(**changes)
                self.assertTrue(self.call(CREATE, ok(ACK))["notSent"])
                self.assertEqual(self.calls, [])
        self.authorize()
        (self.state / "AUTO_STOP").touch()
        self.assertTrue(self.call(CREATE, ok(ACK))["notSent"])
        self.assertEqual(self.calls, [])
        # The stop applies only to new orders. Reconciliation must remain available.
        self.assertEqual(self.call(STATUS, ok(dict(EMPTY, list=[FILL])))["result"], FILL)
        (self.state / "AUTO_STOP").unlink()
        (self.state / "running.lock").write_text("0", encoding="ascii")
        self.assertTrue(self.call(CREATE, ok(ACK))["notSent"])
        self.assertEqual(self.calls, [])

    def test_create_rechecks_exact_caps_and_prior_attempts(self):
        prior = dict(date=DAY, symbol="ETHUSDT", qty="1", price="10", status="Rejected")
        for changes in (
            {"settings": {"max_orders_per_day": 1}, "prior": [prior]},
            {"settings": {"max_daily_usdt": 16}, "prior": [prior]},
            {"settings": {"max_order_usdt": 6}},
            {"prior": [dict(prior, symbol="BTCUSDT")]},
            {"prior": [dict(prior, status="Pending")]},
        ):
            self.authorize(**changes)
            self.assertTrue(self.call(CREATE, ok(ACK))["notSent"])
            self.assertEqual(self.calls, [])
        # Binary floating point would round the second amount down to the cap.
        for price, permitted in (("15.00", True), ("15.00000000000000000001", False)):
            order = dict(CREATE, qty="1", price=price)
            self.authorize(order, prior=[prior])
            self.assertEqual(self.call(order, ok(ACK))["ok"], permitted)
            self.assertEqual(len(self.calls), int(permitted))

    def test_mainnet_rsa_signature_with_temporary_local_key(self):
        source = """
const { generateKeyPairSync } = require('node:crypto');
const { writeFileSync } = require('node:fs');
const keys = generateKeyPairSync('rsa', {modulusLength:2048});
writeFileSync('test key.pem', keys.privateKey.export({format:'pem',type:'pkcs8'}));
writeFileSync('public.pem', keys.publicKey.export({format:'pem',type:'spki'}));
"""
        subprocess.run([NODE, "-"], input=source, encoding="utf-8", env=self.env,
                       cwd=self.root, check=True, timeout=15)
        self.config.write_text('BYBIT_API_KEY=demo-key\nBYBIT_API_PRIVATE_KEY_PATH="test key.pem"\n'
                               'BYBIT_NETWORK=mainnet\n', encoding="utf-8")
        main_id = hashlib.sha256(b"mainnet:demo-key").hexdigest()
        create = dict(CREATE, network="mainnet", confirm="SUBMIT_MAINNET", side="Sell",
                      keyId=main_id, orderLinkId=link_id(main_id))
        self.authorize(create)
        ack = dict(ACK, orderLinkId=create["orderLinkId"])
        self.assertEqual(self.call(create, ok(ack))["result"], ack)
        self.assertEqual(self.calls[0]["origin"], "https://api.bybit.com")
        self.assertEqual(self.calls[0]["params"]["side"], "Sell")
        data = self.unified_config()
        data["credentials"]["mainnet"]["trading"] = dict(
            BYBIT_NETWORK="mainnet", BYBIT_API_KEY="demo-key", BYBIT_API_PRIVATE_KEY_PATH="test key.pem")
        self.config.unlink()
        self.unified.write_text(json.dumps(data), encoding="utf-8")
        self.assertEqual(self.call(create, ok(ack))["result"], ack)

    def test_status_realtime_history_and_closed_orders(self):
        for index in range(3):
            order = dict(FILL, orderStatus="Cancelled" if index == 2 else "Filled")
            result = self.call(STATUS, *([ok(EMPTY)] * index), ok(dict(EMPTY, list=[order])))
            self.assertEqual(result["result"], order)
            self.assertEqual(len(self.calls), index + 1)
            for call in self.calls:
                self.assertEqual(call["method"], "GET")
                self.assertEqual(call["params"]["orderLinkId"], LINK)
        self.assertEqual([call["path"] for call in self.calls],
                         ["/v5/order/realtime", "/v5/order/history", "/v5/order/history"])
        self.assertEqual(self.calls[-1]["params"]["orderStatus"], "Cancelled,Rejected,Deactivated")
        self.assertIsNone(self.call(STATUS, ok(EMPTY), ok(EMPTY), ok(EMPTY))["result"])
        for rows in ([dict(FILL, side="Sell")], [dict(FILL, orderLinkId="unrelated")],
                     [dict(FILL, isLeverage="1")], [FILL, FILL]):
            self.assertFalse(self.call(STATUS, ok(dict(EMPTY, list=rows)))["ok"])
            self.assertEqual(len(self.calls), 1)

    def test_errors_are_redacted_and_create_is_never_retried(self):
        for code in (10005, 170131, 170141, 170146, 10014, 10016):
            failure = self.call(CREATE, {"retCode": code, "retMsg": "RAW-PRIVATE-ERROR", "result": {}})
            self.assertFalse(failure["ok"])
            self.assertEqual(failure["rejected"], code in (10005, 170131))
            self.assertNotIn("notSent", failure)
            self.assertEqual(len(self.calls), 1)
        for response in ({"networkError": True}, {"httpError": True}, {"retCode": 170131, "result": ACK},
                         ok(dict(ACK, orderLinkId="wrong")), {"retCode": "RAW-PRIVATE-ERROR"}):
            result = self.call(CREATE, response)
            self.assertFalse(result["ok"])
            self.assertFalse(result["rejected"])
            self.assertNotIn("notSent", result)
            self.assertEqual(len(self.calls), 1)
