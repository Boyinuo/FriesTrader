"""Exercise the standalone linear gateway using synthetic credentials and no sockets."""
import hashlib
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
DAY = "2025-01-06"
POSITION = "/v5/position/list"
OPEN = "/v5/order/realtime"
WALLET = "/v5/account/wallet-balance"
ACCOUNT = "/v5/account/info"
FUNDING = "/v5/account/transaction-log"
MARKET = "/v5/market/instruments-info"
POST = "/v5/order/create"
CONTRACTS = {
    "crypto": ("BTCUSDT", "", ""),
    "stock": ("AAPLUSDT", "stock", "US"),
    "commodity": ("XAUUSDT", "commodity", ""),
}

MOCK = r"""
import { Socket } from 'node:net';
import { appendFileSync, readFileSync, writeFileSync } from 'node:fs';
import { createHmac } from 'node:crypto';
Socket.prototype.connect = () => { throw new Error('Sockets disabled'); };
globalThis.Date = class extends Date {
  static now() { return Date.parse('2025-01-06T12:00:00Z'); }
  constructor() { super(Date.now()); }
};
const replies = JSON.parse(readFileSync('mock.json', 'utf8'));
globalThis.fetch = async (url, { method, body, headers, redirect, signal }) => {
  const {origin, pathname, search, searchParams} = new URL(url);
  const payload = body ?? search.slice(1);
  const sig = createHmac('sha256', 'fake-secret').update(Date.now() + 'fake-key5000' + payload).digest('hex');
  const valid = pathname === '/v5/market/instruments-info'
    ? !Object.keys(headers).some(k => k.toLowerCase().startsWith('x-bapi-'))
    : headers['X-BAPI-SIGN'] === sig && headers['X-BAPI-API-KEY'] === 'fake-key'
      && headers['X-BAPI-RECV-WINDOW'] === '5000' && headers['X-BAPI-TIMESTAMP'] === String(Date.now());
  const params = body ? JSON.parse(body) : Object.fromEntries(searchParams);
  appendFileSync('requests', JSON.stringify({ origin, pathname, method, params,
    valid: valid && redirect === 'error' && signal instanceof AbortSignal }) + '\n');
  const reply = Array.isArray(replies[pathname]) ? replies[pathname].shift() : replies[pathname];
  if (reply?.stop) writeFileSync('.friestrader/AUTO_STOP', '');
  if (reply?.replaceConfig) writeFileSync('config.json', JSON.stringify(reply.replaceConfig));
  if (reply?.replaceAuto) {
    const file = '.friestrader/' + reply.replaceAuto.market + '/auto.json';
    writeFileSync(file, JSON.stringify(reply.replaceAuto));
  }
  if (reply?.replaceRules) {
    const file = '.friestrader/' + reply.replaceRules.execution.market + '/risk_rules.json';
    writeFileSync(file, JSON.stringify(reply.replaceRules));
  }
  if (reply?.replaceDemoBook) {
    writeFileSync('.friestrader/linear/auto-demo.json', JSON.stringify(reply.replaceDemoBook));
  }
  if (reply?.readTimeout) throw new DOMException('fake-secret', 'TimeoutError');
  if (reply?.http) return {ok: false, status: reply.http};
  if (!reply || reply.timeout) throw new Error('private timeout fake-secret');
  return {ok: true, json: async () => reply};
};
"""


def ok(result):
    return {"retCode": 0, "result": result}


def linear(*rows):
    return ok({"category": "linear", "list": rows})


@unittest.skipUnless(NODE, "Node required for the linear gateway")
class GatewayFixture(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        (self.root / "scripts").mkdir()
        for name in (GATEWAY.name, "bybit_config.mjs"):
            shutil.copyfile(GATEWAY.with_name(name), self.root / "scripts" / name)
        (self.root / "mock.mjs").write_text(MOCK, encoding="utf-8")
        self.state = self.root / ".friestrader"
        self.state.mkdir()
        (self.state / "running.lock").write_text(str(os.getpid()), encoding="ascii")
        self.configure()

    def configure(self, *, product="crypto", market="linear", network="demo", side="Buy", reduce=False):
        symbol, kind, region = CONTRACTS[product]
        (self.root / (".env.trading.demo" if network == "demo" else ".env.trading")).write_text(
            f"BYBIT_NETWORK={network}\nBYBIT_API_KEY=fake-key\n"
            "BYBIT_API_SECRET=fake-secret\n", encoding="utf-8")
        key = hashlib.sha256(f"{network}:fake-key".encode()).hexdigest()
        link = "ft-" + hashlib.sha256(f"{key}|{market}|{DAY}|{symbol}".encode()).hexdigest()[:32]
        self.base = dict(network=network, keyId=key, market=market, symbol=symbol)
        self.status = dict(self.base, op="status", side=side, orderLinkId=link, reduceOnly=reduce)
        self.create = dict(self.status, op="create", qty="0.1", price="100", confirm="SUBMIT_" + network.upper())
        self.cfg = dict(enabled=True, market=market, network=network, symbols=[symbol], leverage=2,
                        max_order_usdt=10, max_daily_usdt=20, allocation_usdt=100, max_orders_per_day=3)
        row = {k: self.create[k] for k in ("side", "symbol", "orderLinkId", "qty", "price", "reduceOnly")}
        self.book = dict(version=1, keyId=key, market=market, network=network, allocation="100", leverage=2,
                         last_cycle=DAY, orders=[dict(row, date=DAY, status="Pending")])
        if reduce:
            origin = f"{key}|{market}|2025-01-05|{symbol}".encode()
            self.book["orders"].insert(0, dict(row, date="2025-01-05", status="Filled", filled="0.1",
                side="Sell" if side == "Buy" else "Buy", price="102", reduceOnly=False,
                orderLinkId="ft-" + hashlib.sha256(origin).hexdigest()[:32]))
        self.authorize()
        self.flat = dict(symbol=symbol, positionIdx=0, side="", size="0", avgPrice="", liqPrice="",
                         positionStatus="Normal", leverage="2.00")
        self.held = dict(self.flat, side="Sell" if side == "Buy" else "Buy", size="0.1", avgPrice="102")
        self.contract = dict(symbol=symbol, baseCoin=symbol[:-4], quoteCoin="USDT", settleCoin="USDT",
                             contractType="LinearPerpetual", status="Trading", isPreListing=False,
                             marketRegion=region, symbolType=kind,
                             lotSizeFilter=dict(maxOrderQty="1", qtyStep="0.01", minOrderQty="0.01",
                                                minNotionalValue="12" if reduce else "5"),
                             priceFilter=dict(tickSize="0.1", minPrice="0.1", maxPrice="10000"),
                             leverageFilter=dict(minLeverage="1", maxLeverage="5", leverageStep="0.01"))
        self.ack = dict(orderId="123", orderLinkId=link)
        self.replies = {POSITION: linear(self.held if reduce else self.flat), OPEN: linear(),
                        ACCOUNT: ok(dict(marginMode="REGULAR_MARGIN")), WALLET: self.wallet("5.02"),
                        MARKET: linear(self.contract), POST: ok(self.ack)}

    @staticmethod
    def wallet(amount):
        return ok({"list": [dict(accountType="UNIFIED", totalAvailableBalance=amount, totalEquity="900")]})

    def authorize(self, cfg=None, book=None, row=None):
        state = self.state / self.base["market"]
        state.mkdir(exist_ok=True)
        orders = self.book["orders"]
        ledger = dict(self.book, orders=[*orders[:-1], dict(orders[-1], **(row or {}))])
        ledger.update(book or {})
        (state / "auto.json").write_text(json.dumps(dict(self.cfg, **(cfg or {}))), encoding="utf-8-sig")
        (state / f"auto-{self.base['network']}.json").write_text(json.dumps(ledger), encoding="utf-8")

    def unified_config(self):
        network = self.base["network"]
        trading = dict(BYBIT_NETWORK=network, BYBIT_API_KEY="fake-key", BYBIT_API_SECRET="fake-secret")
        rules = dict(execution=dict(mode="dry_run", market="linear", category="linear", leverage=1,
                                    quote_coin="USDT"), universe=dict(symbols=[self.base["symbol"]]))
        config = dict(version=1, credentials={network: dict(trading=trading)},
                      linear=dict(auto=self.cfg, risk_rules=rules), spot=dict(auto=dict(enabled=False)))
        (self.root / "config.json").write_text(json.dumps(config), encoding="utf-8")
        return config

    def call(self, req, overrides=None):
        (self.root / "mock.json").write_text(json.dumps({**self.replies, **(overrides or {})}), encoding="utf-8")
        log = self.root / "requests"
        log.write_text("", encoding="utf-8")
        env = {k: v for k, v in os.environ.items() if k.upper() in {"PATH", "SYSTEMROOT", "TMP", "TEMP"}}
        proc = subprocess.run([NODE, "--import", "./mock.mjs", "scripts/bybit_orders.mjs"], cwd=self.root,
                              input=json.dumps(req), capture_output=True, env=env, encoding="utf-8", timeout=10)
        self.assertEqual(proc.stderr, "")
        self.assertNotIn("fake-", proc.stdout)
        data = json.loads(proc.stdout)
        self.assertEqual(proc.returncode, 0 if data["ok"] else 1)
        calls = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
        self.funding_calls = [c["params"] for c in calls if c["pathname"] == FUNDING]
        routes = [c["pathname"] for c in calls if c["pathname"] != FUNDING]
        self.assertEqual(len(routes), len(set(routes)), "unexpected retry")
        self.calls = {c["pathname"]: c["params"] for c in calls}
        for call in calls:
            self.assertTrue(call["valid"])
            self.assertIn(call["pathname"], self.replies.keys() | {"/v5/order/history", FUNDING})
            self.assertEqual(call["method"], "POST" if call["pathname"] == POST else "GET")
            expected = "api-demo" if req["network"] == "demo" else "api"
            self.assertEqual(call["origin"], f"https://{expected}.bybit.com")
        if data.get("notSent"):
            self.assertNotIn(POST, self.calls)
        return data


class PerpGatewayTests(GatewayFixture):
    def test_unified_linear_watchlist_rechecked_before_post(self):
        data = self.unified_config()
        (self.state / "linear" / "auto.json").unlink()
        self.assertEqual(self.call(self.create)["result"], self.ack)
        data["linear"]["risk_rules"]["universe"]["symbols"] = ["ETHUSDT"]
        self.assertTrue(self.call(self.create, {OPEN: dict(linear(), replaceConfig=data)})["notSent"])
        self.assertIn(OPEN, self.calls)
        self.assertTrue(self.call(self.create)["notSent"])
        self.assertEqual(self.calls, {})

    def test_transient_demo_reads_exclude_order_preflight_post_and_status(self):
        for failed in ({"http": 503}, {"readTimeout": True}):
            error = self.call(dict(self.base, op="position"), {POSITION: failed})
            self.assertTrue(error["readUnavailable"])
            for req, path in ((self.create, POSITION), (self.create, POST), (self.status, OPEN)):
                result = self.call(req, {path: failed})
                self.assertFalse(result["ok"])
                self.assertNotIn("readUnavailable", result)
        self.assertNotIn("readUnavailable", self.call(dict(self.base, op="position"), {POSITION: {"http": 403}}))
        self.configure(network="mainnet")
        self.assertNotIn("readUnavailable", self.call(dict(self.base, op="position"), {POSITION: {"http": 503}}))

    def test_demo_python_gateway_detects_transient_position_failure(self):
        target = self.root / "scripts" / GATEWAY.name
        target.write_text("import '../mock.mjs';\n" + GATEWAY.read_text(encoding="utf-8"), encoding="utf-8")
        (self.root / "mock.json").write_text(json.dumps({POSITION: {"http": 503}}), encoding="utf-8")
        with patch.object(ledger, "GATEWAY", target), self.assertRaises(ledger.ReadUnavailable):
            ledger.gateway(op="position", **self.base)

    def same_day_exit(self, *, network="demo", side="Sell", status="Filled", filled="0.1",
                      qty="0.1", reason="stop_loss"):
        self.configure(network=network, side=side, reduce=True)
        entry, exit_order = self.book["orders"]
        entry.update(date=DAY, fill_date=DAY, price="100", status=status, filled=filled,
                     orderLinkId=self.create["orderLinkId"])
        raw = f"{self.base['keyId']}|linear|{DAY}|{self.base['symbol']}|reduceOnly".encode()
        link = "ft-" + hashlib.sha256(raw).hexdigest()[:32]
        exit_order.update(qty=qty, reason=reason, orderLinkId=link)
        self.create.update(qty=qty, orderLinkId=link)
        self.held.update(size=filled, avgPrice=entry["price"])
        self.ack.update(orderLinkId=link)
        self.authorize()
        return entry, exit_order

    def test_demo_same_day_exit_uses_a_distinct_id_and_only_confirmed_size(self):
        for side, status, filled, qty, reason in (
                ("Sell", "Filled", "0.1", "0.1", "stop_loss"),
                ("Buy", "PartiallyFilledCanceled", "0.05", "0.05", "trend_exit"),
                ("Sell", "Cancelled", "0.04", "0.03", "liquidation_buffer")):
            with self.subTest(status=status):
                entry, exit_order = self.same_day_exit(side=side, status=status, filled=filled, qty=qty, reason=reason)
                self.assertNotEqual(entry["orderLinkId"], exit_order["orderLinkId"])
                self.assertEqual(self.call(self.create)["result"], self.ack)
                self.assertEqual(set(self.calls), {POSITION, OPEN, MARKET, POST})
                self.assertEqual(self.calls[POST], dict(category="linear", symbol=self.base["symbol"],
                    positionIdx=0, side=side, reduceOnly=True, orderType="Limit", timeInForce="IOC",
                    qty=qty, price="100", orderLinkId=exit_order["orderLinkId"]))

    def test_same_day_exit_requires_a_valid_filled_entry_and_reverse_exit(self):
        entry, exit_order = self.same_day_exit()
        for bad in (dict(orderLinkId="ft-" + "0" * 32), dict(reduceOnly=True), dict(side="Sell"),
                    dict(side="Invalid"), dict(status="Pending"), dict(status="Rejected"),
                    dict(status="Deactivated"), dict(fill_date="2025-01-05"), dict(fill_date=None),
                    dict(status="Cancelled", filled="0"), dict(filled="0.09"), dict(filled="0.11"),
                    dict(filled="NaN"), dict(status="PartiallyFilledCanceled"), dict(status="Cancelled")):
            with self.subTest(entry=bad):
                self.authorize(book=dict(orders=[dict(entry, **bad), exit_order]))
                self.assertTrue(self.call(self.create)["notSent"])
                self.assertEqual(self.calls, {})
        for bad in (dict(reason="trend"), dict(reason=None), dict(orderLinkId=entry["orderLinkId"]),
                    dict(orderLinkId="ft-" + "b" * 32), dict(reduceOnly=False), dict(side=entry["side"])):
            with self.subTest(exit_order=bad):
                self.authorize(row=bad)
                req = dict(self.create, **{key: value for key, value in bad.items() if key in self.create})
                self.assertTrue(self.call(req)["notSent"])
                self.assertEqual(self.calls, {})
        self.same_day_exit(status="PartiallyFilledCanceled", filled="0.09999999999999999999")
        self.assertTrue(self.call(self.create)["notSent"])
        self.assertEqual(self.calls, {})
        self.same_day_exit(network="mainnet")
        self.assertTrue(self.call(self.create)["notSent"])
        self.assertEqual(self.calls, {})

    def test_same_day_exit_preserves_caps_position_checks_and_last_moment_recheck(self):
        entry, exit_order = self.same_day_exit()
        for limits in (dict(max_orders_per_day=1), dict(max_order_usdt=9), dict(max_daily_usdt=19)):
            self.authorize(cfg=limits)
            self.assertTrue(self.call(self.create)["notSent"])
            self.assertEqual(self.calls, {})
        self.authorize()
        for mismatch in ({POSITION: linear(dict(self.held, size="0.09"))}, {POSITION: linear(self.flat)},
                         {OPEN: linear(dict(symbol=self.base["symbol"]))},
                         {OPEN: dict(linear(), replaceDemoBook=dict(self.book,
                             orders=[entry, dict(exit_order, reason="trend")]))}):
            self.assertTrue(self.call(self.create, mismatch)["notSent"])
            self.assertIn(POSITION, self.calls)
            self.assertNotIn(POST, self.calls)

    def test_failed_exit_counts_as_second_attempt_and_other_symbols_can_still_trade(self):
        entry, exit_order = self.same_day_exit()
        failed = dict(exit_order, status="Rejected", filled="0")
        self.authorize(cfg=dict(max_daily_usdt=30), book=dict(orders=[entry, failed, exit_order]))
        self.assertTrue(self.call(self.create)["notSent"])
        self.assertEqual(self.calls, {})
        self.configure(product="stock")
        for previous in (failed, dict(exit_order, status="Filled", filled="0.1", fill_date=DAY)):
            orders = [entry, previous, *self.book["orders"]]
            self.authorize(cfg=dict(symbols=["BTCUSDT", "AAPLUSDT"], max_daily_usdt=30),
                           book=dict(orders=orders))
            self.assertEqual(self.call(self.create)["result"], self.ack)
            self.assertEqual(self.calls[POST]["symbol"], "AAPLUSDT")
            self.authorize(cfg=dict(symbols=["BTCUSDT", "AAPLUSDT"], max_daily_usdt=29),
                           book=dict(orders=orders))
            self.assertTrue(self.call(self.create)["notSent"])
            self.assertEqual(self.calls, {})

    def test_position_one_way_and_matching_open_orders_only(self):
        req = dict(self.base, op="position")
        self.assertEqual(self.call(req)["result"], dict(self.flat, openOrders=False))
        params = dict(symbol="BTCUSDT", category="linear")
        self.assertEqual(self.calls, {POSITION: params, OPEN: dict(params, openOnly="0", limit="1")})
        held = self.call(req, {POSITION: linear(dict(self.held, privateField="hidden")),
                               OPEN: linear(dict(symbol="BTCUSDT"))})
        self.assertEqual(held["result"], dict(self.held, openOrders=True))
        for bad in (linear(), linear(self.flat, self.flat), linear(dict(self.flat, leverage="")),
                    linear(dict(self.flat, positionIdx=1)), linear(dict(self.held, symbol="ETHUSDT")),
                    linear(dict(self.held, positionStatus="Adl")), linear(dict(self.held, side=""))):
            self.assertFalse(self.call(req, {POSITION: bad})["ok"])
        self.assertFalse(self.call(req, {OPEN: linear(dict(symbol="ETHUSDT"))})["ok"])

    def test_only_demo_normalizes_an_explicitly_flat_blank_position(self):
        blank = dict(self.flat, positionStatus="", leverage="10", isReduceOnly=False, privateField="fake-private")
        req = dict(self.base, op="position")
        self.assertEqual(self.call(req, {POSITION: linear(blank)})["result"],
                         dict(self.flat, leverage="10", openOrders=False))
        # Normalization never fixes leverage or bypasses open-order checks.
        self.assertTrue(self.call(self.create, {POSITION: linear(blank)})["notSent"])
        matching = dict(blank, leverage="2")
        self.assertTrue(self.call(self.create, {POSITION: linear(matching), OPEN: linear({"symbol": "BTCUSDT"})})
                        ["notSent"])
        self.assertEqual(self.call(self.create, {POSITION: linear(matching)})["result"], self.ack)
        self.configure(network="mainnet")
        for request in (dict(self.base, op="position"), self.create):
            failed = self.call(request, {POSITION: linear(matching)})
            self.assertEqual(failed["error"], "Invalid linear position: positionStatus")
            self.assertNotIn(POST, self.calls)

    def test_demo_blank_status_requires_explicit_unrestricted_flat_fields(self):
        req = dict(self.base, op="position")
        blank = dict(self.flat, positionStatus="", isReduceOnly=False)
        for field, invalid in (
            ("positionIdx", ("0", 1)), ("size", (None, "", 0, "-1")), ("leverage", ("", "0")),
            ("avgPrice", (None, "1")), ("liqPrice", (None, "100")),
            ("side", (None, "Buy", "Sell")), ("positionStatus", (None, "Liq", "Adl", "fake-private")),
            ("isReduceOnly", (True, None, "false", 0)),
        ):
            missing = blank.copy()
            del missing[field]
            for entry in (missing, *(dict(blank, **{field: value}) for value in invalid)):
                with self.subTest(field=field, value=entry.get(field, "missing")):
                    failed = self.call(req, {POSITION: linear(entry)})
                    self.assertEqual(failed["error"], "Invalid linear position: " + field)
                    self.assertEqual(set(self.calls), {POSITION})

    def test_restricted_positions_only_allow_normal_held_reductions(self):
        self.configure(reduce=True)
        protected = dict(self.held, isReduceOnly=True)
        self.assertEqual(self.call(self.create, {POSITION: linear(protected)})["result"], self.ack)
        for row, field in (
            (dict(self.held, isReduceOnly=False, positionStatus=""), "positionStatus"),
            (dict(protected, positionStatus="Liq"), "positionStatus"),
            (dict(protected, isReduceOnly="true"), "isReduceOnly"),
            (dict(protected, avgPrice=""), "avgPrice"),
            (dict(self.flat, isReduceOnly=True), "isReduceOnly"),
        ):
            with self.subTest(field=field):
                failed = self.call(self.create, {POSITION: linear(row)})
                self.assertTrue(failed["notSent"])
                self.assertEqual(failed["error"], "Invalid linear position: " + field)

    def test_margin_requires_regular_account_and_available_usd(self):
        req = dict(self.base, op="margin")
        self.assertEqual(self.call(req)["result"], {"availableUsd": "5.02"})
        self.assertEqual(self.calls, {ACCOUNT: {}, WALLET: {"accountType": "UNIFIED", "coin": "USDT"}})
        for bad in ({WALLET: self.wallet("")}, {ACCOUNT: ok(dict(marginMode="ISOLATED_MARGIN"))},
                    {ACCOUNT: ok(dict(marginMode="PORTFOLIO_MARGIN"))}):
            self.assertFalse(self.call(req, bad)["ok"])

    def test_signed_funding_filters_pages_and_preserves_amounts(self):
        start = 1735516800000
        end = start + 7 * 86400000
        req = dict(self.base, op="funding", startTime=start, endTime=end)
        paid = dict(id="123_BTCUSDT_100", transactionTime=str(start), funding="-0.0000000000000001")
        received = dict(id="123_BTCUSDT_101", transactionTime=str(end), funding="0.002")
        fields = dict(type="SETTLEMENT", category="linear", currency="USDT", symbol="BTCUSDT", cashBalance="999")
        first = ok(dict(nextPageCursor="21963%3A1%2C14954%3A1",
                        list=[dict(received, **fields), dict(fields, symbol="ETHUSDT", id="unrelated")]))
        second = ok(dict(nextPageCursor="", list=[dict(received, **fields), dict(paid, **fields)]))
        result = self.call(req, {FUNDING: [first, second]})
        self.assertEqual(result["result"], dict(events=[paid, received]))
        query = dict(accountType="UNIFIED", currency="USDT", type="SETTLEMENT", category="linear",
                     limit="50", startTime=str(start), endTime=str(end))
        self.assertEqual(self.funding_calls, [query, dict(query, cursor="21963:1,14954:1")])
        self.assertEqual(self.call(req, {FUNDING: ok(dict(list=[], nextPageCursor=""))})["result"], {"events": []})

    def test_demo_null_cursor_ends_only_explicitly_empty_funding_pages(self):
        req = dict(self.base, op="funding", startTime=1735516800000, endTime=1735516801000)
        empty = ok(dict(list=[], nextPageCursor=None))
        self.assertEqual(self.call(req, {FUNDING: empty})["result"], {"events": []})
        self.assertEqual(len(self.funding_calls), 1)
        event = dict(id="123", transactionTime=str(req["startTime"]), funding="-0.01")
        row = dict(event, type="SETTLEMENT", category="linear", currency="USDT", symbol=self.base["symbol"])
        first = ok(dict(list=[row], nextPageCursor="123%3A1"))
        self.assertEqual(self.call(req, {FUNDING: [first, empty]})["result"], {"events": [event]})
        self.assertEqual(self.funding_calls[1]["cursor"], "123:1")
        for page, error in ((dict(list=None, nextPageCursor=None), "Invalid funding page"),
                            (dict(nextPageCursor=None), "Invalid funding page"),
                            (dict(list=[row], nextPageCursor=None), "Invalid funding cursor"),
                            (dict(list=[]), "Invalid funding cursor"),
                            (dict(list=[], nextPageCursor=0), "Invalid funding cursor"),
                            (dict(list=[], nextPageCursor="%xx"), "Invalid funding cursor"),
                            (dict(list=[{}], nextPageCursor=""), "Invalid funding symbol")):
            with self.subTest(page=page):
                result = self.call(req, {FUNDING: [first, ok(page)]})
                self.assertFalse(result["ok"])
                self.assertEqual(result["error"], error)
                self.assertNotIn("result", result)
        self.configure(network="mainnet")
        result = self.call(dict(req, **self.base), {FUNDING: empty})
        self.assertEqual(result["error"], "Invalid funding cursor")

    def test_funding_rejects_bad_ranges_rows_and_cursor_loops(self):
        req = dict(self.base, op="funding", startTime=1735516800000, endTime=1735516801000)
        for changes in (dict(startTime=True), dict(endTime="1735516801000"), dict(startTime=req["endTime"] + 1),
                        dict(endTime=req["startTime"] + 7 * 86400000 + 1), dict(cursor="override"), dict(side="Buy")):
            self.assertFalse(self.call(dict(req, **changes))["ok"])
            self.assertEqual(self.calls, {})
        row = dict(type="SETTLEMENT", category="linear", currency="USDT", symbol="BTCUSDT", id="101",
                   funding="-0.1", transactionTime=str(req["endTime"]))
        for bad in (dict(id=""), dict(type="TRADE"), dict(currency="USDC"), dict(category="spot"),
                    dict(funding="--2"), dict(funding="1e-9"), dict(transactionTime=str(req["endTime"] + 1))):
            page = ok(dict(list=[dict(row, **bad)], nextPageCursor=""))
            self.assertFalse(self.call(req, {FUNDING: page})["ok"])
        repeated = ok(dict(list=[row], nextPageCursor="loop"))
        conflict = ok(dict(list=[dict(row, funding="2")], nextPageCursor=""))
        for second in (repeated, conflict, {"timeout": True}):
            self.assertFalse(self.call(req, {FUNDING: [repeated, second]})["ok"])
            self.assertEqual(len(self.funding_calls), 2)

    def test_signed_limit_ioc_on_all_perpetuals_and_both_networks(self):
        for product in CONTRACTS:
            network = "mainnet" if product == "stock" else "demo"
            for side in ("Buy", "Sell"):
                for reduce in (False, True):
                    self.configure(product=product, network=network, side=side, reduce=reduce)
                    self.assertEqual(self.call(self.create)["result"], self.ack)
                    self.assertEqual(set(self.calls), {POST, POSITION, OPEN, MARKET} | (set() if reduce else {WALLET, ACCOUNT}))
                    self.assertEqual(self.calls[POST], dict(category="linear", positionIdx=0, side=side,
                        reduceOnly=reduce, orderType="Limit", timeInForce="IOC", qty="0.1", price="100",
                        symbol=self.base["symbol"], orderLinkId=self.ack["orderLinkId"]))

    def test_only_empty_allowlist_inherits_same_market_and_rechecks_before_post(self):
        for product in CONTRACTS:
            self.configure(product=product)
            market = self.base["market"]
            symbols = ["BTCUSDT", "AAPLUSDT", "XAUUSDT"]
            rules = dict(execution=dict(mode="dry_run", market=market, category="linear", quote_coin="USDT", leverage=1),
                         universe=dict(symbols=symbols))
            path = self.state / market / "risk_rules.json"
            path.unlink(missing_ok=True)
            (self.state / "risk_rules.json").write_text(json.dumps(rules), encoding="utf-8")
            self.authorize(cfg=dict(symbols=[]))
            self.assertTrue(self.call(self.create)["notSent"])
            self.assertEqual(self.calls, {})
            path.write_text(json.dumps(rules), encoding="utf-8-sig")
            self.assertEqual(self.call(self.create)["result"], self.ack)
            other = [s for s in symbols if s != self.base["symbol"]]
            removed = dict(rules, universe=dict(symbols=other))
            self.assertTrue(self.call(self.create, {OPEN: dict(linear(), replaceRules=removed)})["notSent"])
            self.assertIn(OPEN, self.calls)
            self.assertTrue(self.call(self.create)["notSent"])
            self.assertEqual(self.calls, {})
            path.write_text(json.dumps(rules), encoding="utf-8")
            for allowed in (other, None, self.base["symbol"]):
                self.authorize(cfg=dict(symbols=allowed))
                self.assertTrue(self.call(self.create)["notSent"])
                self.assertEqual(self.calls, {})
            self.authorize(cfg=dict(symbols=symbols))
            self.assertEqual(self.call(self.create)["result"], self.ack)
            removed = dict(self.cfg, symbols=other)
            self.assertTrue(self.call(self.create, {OPEN: dict(linear(), replaceAuto=removed)})["notSent"])
            self.assertIn(OPEN, self.calls)

    def test_invalid_or_cross_market_inheritance_blocks_all_requests(self):
        self.configure(product="commodity")
        self.authorize(cfg=dict(symbols=[]))
        path = self.state / self.base["market"] / "risk_rules.json"
        execution = dict(mode="dry_run", category="linear", quote_coin="USDT", leverage=1)
        for change in ({}, dict(market=None), dict(market="crypto-perp"), dict(market="stock-perp"),
                       dict(market="commodity-perp"), dict(market="linear", category="spot"),
                       dict(market="linear", mode="live"), dict(market="linear", leverage=4),
                       dict(market="linear", leverage=True), dict(market="linear", leverage=None),
                       dict(market="linear", quote_coin="USDC")):
            rules = dict(execution=dict(execution, **change), universe=dict(symbols=["XAUUSDT"]))
            path.write_text(json.dumps(rules), encoding="utf-8")
            self.assertTrue(self.call(self.create)["notSent"])
            self.assertEqual(self.calls, {})
        for universe in ({}, dict(symbols=[]), dict(symbols=["XAUUSDT", "XAUUSDT"]), dict(symbols="XAUUSDT")):
            rules = dict(execution=dict(execution, market="linear"), universe=universe)
            path.write_text(json.dumps(rules), encoding="utf-8")
            self.assertTrue(self.call(self.create)["notSent"])
            self.assertEqual(self.calls, {})

    def test_unified_market_rejects_unsupported_instruments(self):
        for fields in (dict(symbolType="ETF"), dict(symbolType="unknown"), dict(symbolType=None),
                       dict(symbolType="stock", marketRegion="HK"), dict(marketRegion="US"),
                       dict(settleCoin="USDC"), dict(category="spot"), dict(isPreListing=True)):
            with self.subTest(fields=fields):
                bad = dict(self.contract, **fields)
                self.assertTrue(self.call(self.create, {MARKET: linear(bad)})["notSent"])
                self.assertIn(MARKET, self.calls)
                self.assertNotIn(POST, self.calls)

    def test_rejects_overrides_and_inconsistent_authorization_offline(self):
        for changes in (dict(market="../"), dict(market=None), dict(market="commodity-perp"), dict(market="tradfi-perp"),
                        dict(category="linear"), dict(positionIdx=0),
                        dict(reduceOnly="false"), dict(reduceOnly=True), dict(confirm="SUBMIT_MAINNET"),
                        dict(op="position"), dict(isLeverage=1), dict(keyId="x")):
            self.assertFalse(self.call(dict(self.create, **changes))["ok"])
            self.assertEqual(self.calls, {})
        for changes in (dict(cfg=dict(enabled=False)), dict(cfg=dict(market="stock-perp")),
                        dict(cfg=dict(max_order_usdt=9)), dict(book=dict(market="stock-perp")),
                        dict(book=dict(leverage=1)), dict(cfg=dict(leverage=4), book=dict(leverage=4)),
                        dict(row=dict(reduceOnly=True)), dict(row=dict(orderLinkId="ft-" + "a" * 32)),
                        dict(book=dict(orders=[dict(self.book["orders"][0], status="Rejected"), *self.book["orders"]]))):
            self.authorize(**changes)
            self.assertTrue(self.call(self.create)["notSent"])
            self.assertEqual(self.calls, {})

    def test_rechecks_before_post_and_never_retries(self):
        for bad in ({POSITION: linear(self.held)}, {POSITION: linear(dict(self.flat, leverage="3"))},
                    {OPEN: linear({"symbol": "BTCUSDT"})}, {WALLET: self.wallet("5.01999999999999999999")},
                    {ACCOUNT: ok(dict(marginMode="ISOLATED_MARGIN"))}, {OPEN: {"timeout": True}},
                    {MARKET: linear(dict(self.contract, symbolType="stock"))},
                    {MARKET: linear(dict(self.contract, underlyingTicker="TSLA"))},
                    {MARKET: linear(dict(self.contract, contractType="LinearFutures"))}):
            self.assertTrue(self.call(self.create, bad)["notSent"])
        for field, change in (("lotSizeFilter", dict(minNotionalValue="10.0000000001")),
                              ("lotSizeFilter", dict(minOrderQty="0.11")),
                              ("priceFilter", dict(tickSize="0.3")),
                              ("leverageFilter", dict(maxLeverage="1.5")),
                              ("leverageFilter", dict(leverageStep="2"))):
            contract = {**self.contract, field: {**self.contract[field], **change}}
            self.assertTrue(self.call(self.create, {MARKET: linear(contract)})["notSent"])
        self.configure(product="stock", reduce=True)
        for bad in ({POSITION: linear(self.flat)}, {POSITION: linear(dict(self.held, side="Buy"))},
                    {POSITION: linear(dict(self.held, size="0.09"))},
                    {POSITION: linear(dict(self.held, size="0.1000000000000001"))},
                    {MARKET: linear(dict(self.contract, marketRegion="HK"))},
                    {MARKET: linear(dict(self.contract, lotSizeFilter=dict(maxOrderQty="0.09", qtyStep="0.01")))}):
            self.assertTrue(self.call(self.create, bad)["notSent"])
        for response, rejected in (({"timeout": True}, False), ({"retCode": 110072, "result": {}}, False),
                                   ({"retCode": 110007, "result": {}}, True)):
            data = self.call(self.create, {POST: response})
            self.assertNotIn("notSent", data)
            self.assertEqual(data["rejected"], rejected)
        self.assertTrue(self.call(self.create, {OPEN: dict(linear(), stop=True)})["notSent"])

    def test_status_validates_linear_mode_before_returning_order(self):
        order = dict(self.ack, symbol="BTCUSDT", side="Buy", orderType="Limit", timeInForce="IOC",
                     reduceOnly=False, positionIdx=0, orderStatus="Filled", cumExecQty="0.1")
        (self.state / "AUTO_STOP").touch()
        self.assertEqual(self.call(self.status, {"/v5/order/history": linear(order)})["result"], order)
        for bad in (dict(order, reduceOnly=True), dict(order, reduceOnly=0), dict(order, positionIdx=2),
                    dict(order, timeInForce="GTC"), dict(order, side="Sell")):
            self.assertFalse(self.call(self.status, {OPEN: linear(bad)})["ok"])
