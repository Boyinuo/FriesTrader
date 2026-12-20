"""Run only the leverage operation in a temporary Node gateway with all sockets blocked."""
import json
import os
import subprocess
import unittest

if __package__:
    from . import test_perp_gateway as gw
else:
    import test_perp_gateway as gw


SET = "/v5/position/set-leverage"
READS = {gw.MARKET, gw.POSITION, gw.OPEN}


class DemoLeverageTests(gw.GatewayFixture):
    def setUp(self):
        super().setUp()
        self.folder = self.state / "linear"
        self.ledger = self.folder / "auto-demo.json"
        self.prepare()

    def prepare(self, target=1):
        self.req = dict(self.base, op="setLeverage", leverage=target, confirm="SYNC_DEMO_LEVERAGE")
        self.cfg.update(leverage=target, max_spread_bps=25)
        self.rules = dict(execution=dict(mode="dry_run", market="linear", category="linear",
                                         quote_coin="USDT", leverage=1),
                          universe=dict(symbols=[self.base["symbol"]]))
        self.write("risk_rules.json", self.rules)
        self.write("auto.json", self.cfg)
        self.ledger.unlink(missing_ok=True)
        self.flat.update(leverage="2.00" if target != 2 else "3", isReduceOnly=False)
        self.after = dict(self.flat, leverage=str(target))
        self.replies.update({gw.POSITION: [gw.linear(self.flat), gw.linear(self.after)], SET: gw.ok({})})

    def write(self, name, value):
        (self.folder / name).write_text(json.dumps(value), encoding="utf-8-sig")

    def invoke(self, overrides=None, **changes):
        # The normal fixture forbids duplicate GETs. Here a second GET verifies the change.
        (self.root / "mock.json").write_text(json.dumps({**self.replies, **(overrides or {})}), encoding="utf-8")
        log = self.root / "requests"
        log.write_text("", encoding="utf-8")
        env = {k: v for k, v in os.environ.items() if k.upper() in {"PATH", "SYSTEMROOT", "TMP", "TEMP"}}
        proc = subprocess.run([gw.NODE, "--import", "./mock.mjs", "scripts/bybit_orders.mjs"], cwd=self.root,
                              input=json.dumps(dict(self.req, **changes)), capture_output=True,
                              env=env, encoding="utf-8", timeout=10)
        self.assertEqual(proc.stderr, "")
        self.assertNotIn("fake-", proc.stdout)
        data = json.loads(proc.stdout)
        self.assertEqual(proc.returncode, 0 if data["ok"] else 1)
        calls = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
        self.paths = [call["pathname"] for call in calls]
        self.assertLessEqual(self.paths.count(SET), 1, "Leverage POST must never be retried")
        for call in calls:
            self.assertTrue(call["valid"])
            self.assertEqual(call["origin"], "https://api-demo.bybit.com")
            path = call["pathname"]
            self.assertIn(path, READS | {SET})
            self.assertEqual(call["method"], "POST" if path == SET else "GET")
            params = dict(category="linear", symbol=self.req["symbol"])
            if path == gw.OPEN:
                params.update(openOnly="0", limit="1")
            if path == SET:
                target = str(self.req["leverage"])
                params.update(buyLeverage=target, sellLeverage=target)
            self.assertEqual(call["params"], params)
        return data

    def blocked(self, overrides=None, **changes):
        data = self.invoke(overrides, **changes)
        self.assertFalse(data["ok"])
        self.assertNotIn(SET, self.paths)

    def test_demo_one_way_changes_once_then_reads_back_all_supported_classes(self):
        for target, product in enumerate(gw.CONTRACTS, start=1):
            with self.subTest(product=product):
                self.configure(product=product)
                self.prepare(target)
                self.write("auto.json", dict(self.cfg, symbols=[]))
                data = self.invoke()
                self.assertTrue(data["ok"], data)
                self.assertEqual(data["result"], dict(symbol=self.base["symbol"], leverage=str(target), changed=True))
                idx = self.paths.index(SET)
                self.assertCountEqual(self.paths[:idx], READS)
                self.assertIn(gw.POSITION, self.paths[idx + 1:])
                self.assertFalse(self.ledger.exists())

    def test_already_matching_leverage_does_not_post_or_modify_existing_book(self):
        self.write(self.ledger.name, dict(self.book, orders=[], leverage=1, last_cycle=None))
        before = self.ledger.read_bytes()
        data = self.invoke({gw.POSITION: gw.linear(dict(self.after, leverage="1.00"))})
        self.assertEqual(data["result"], dict(symbol=self.base["symbol"], leverage="1", changed=False))
        self.assertCountEqual(self.paths, READS)
        self.assertEqual(self.ledger.read_bytes(), before)

    def test_unified_leverage_uses_current_authorization_before_write(self):
        data = self.unified_config()
        (self.folder / "auto.json").unlink()
        (self.folder / "risk_rules.json").unlink()
        self.assertTrue(self.invoke()["ok"])
        self.assertIn(SET, self.paths)
        data["linear"]["auto"]["enabled"] = False
        self.blocked({gw.OPEN: dict(gw.linear(), replaceConfig=data)})
        self.assertIn(gw.OPEN, self.paths)
        self.blocked()
        self.assertEqual(self.paths, [])

    def test_unused_demo_contract_can_be_confirmed_after_a_timeout_without_reposting(self):
        blank = dict(self.flat, positionStatus="", leverage="10")
        data = self.invoke({SET: dict(timeout=True), gw.POSITION: [gw.linear(blank), gw.linear(self.after)]})
        self.assertEqual(data["result"], dict(symbol=self.base["symbol"], leverage="1", changed=True))
        self.assertEqual(self.paths.count(SET), 1)
        self.assertEqual(self.paths[self.paths.index(SET) + 1:], [gw.POSITION, gw.OPEN])

    def test_explicit_rejection_is_final_even_if_a_later_read_would_match(self):
        data = self.invoke({SET: dict(retCode=110007, result={})})
        self.assertFalse(data["ok"])
        self.assertIn("110007", data["error"])
        self.assertEqual(self.paths[-1], SET)

    def test_no_change_reply_requires_matching_readback(self):
        no_change = dict(retCode=110043, result={})
        for final, confirmed in ((self.flat, False), (self.after, True)):
            with self.subTest(confirmed=confirmed):
                data = self.invoke({SET: no_change, gw.POSITION: [gw.linear(self.flat), gw.linear(final)]})
                self.assertIs(data["ok"], confirmed)
                self.assertEqual(self.paths[self.paths.index(SET) + 1:], [gw.POSITION, gw.OPEN])
                if confirmed:
                    self.assertEqual(data["result"]["leverage"], "1")

    def test_never_uses_live_credentials_even_if_authorized(self):
        self.configure(network="mainnet")
        self.prepare()
        self.blocked()
        self.assertEqual(self.paths, [])

    def test_rejects_overrides_malformed_requests_and_wrong_fingerprint_locally(self):
        for change in (dict(confirm="SUBMIT_DEMO"), dict(confirm=None), dict(market="stock-perp"),
                       dict(market="spot"), dict(keyId="a" * 64), dict(symbol="ETHUSDT"),
                       dict(leverage=True), dict(leverage="1"), dict(leverage=1.5), dict(leverage=0),
                       dict(leverage=4), dict(buyLeverage="2"), dict(side="Buy")):
            with self.subTest(change=change):
                self.blocked(**change)
                self.assertEqual(self.paths, [])

    def test_requires_parent_lock_enabled_matching_configuration_and_watchlist(self):
        for changes in (dict(enabled=False), dict(network="mainnet"), dict(market="crypto-perp"),
                        dict(symbols=["ETHUSDT"]), dict(leverage=2), dict(symbols=["BTCUSDT", "ETHUSDT"])):
            with self.subTest(changes=changes):
                self.write("auto.json", dict(self.cfg, **changes))
                self.blocked()
                self.assertEqual(self.paths, [])
        self.write("auto.json", self.cfg)
        lock = self.state / "running.lock"
        lock.write_text("0", encoding="ascii")
        self.blocked()
        lock.unlink()
        self.blocked()

    def test_stops_on_legacy_books_pending_orders_or_unclosed_ledger_position(self):
        for market in ("crypto-perp", "stock-perp"):
            path = self.state / market / self.ledger.name
            path.parent.mkdir()
            path.touch()
            self.blocked()
            path.unlink()
        pending = self.book["orders"][0]
        filled = dict(pending, status="Filled", filled=pending["qty"])
        book = dict(self.book, leverage=1, orders=[])
        for change in (dict(orders=[pending]), dict(orders=[dict(pending, symbol="ETHUSDT")]),
                       dict(orders=[filled]), dict(keyId="0" * 64), dict(market="stock-perp"),
                       dict(network="mainnet"), dict(leverage=3)):
            with self.subTest(change=change):
                self.write(self.ledger.name, dict(book, **change))
                self.blocked()

    def test_stop_and_configuration_are_rechecked_after_public_and_private_reads(self):
        self.blocked({gw.OPEN: dict(gw.linear(), replaceAuto=dict(self.cfg, enabled=False))})
        self.assertIn(gw.OPEN, self.paths)
        self.write("auto.json", self.cfg)
        removed = dict(self.rules, universe=dict(symbols=["ETHUSDT"]))
        self.blocked({gw.OPEN: dict(gw.linear(), replaceRules=removed)})
        self.assertIn(gw.OPEN, self.paths)
        self.write("risk_rules.json", self.rules)
        self.blocked({gw.OPEN: dict(gw.linear(), stop=True)})
        self.assertIn(gw.OPEN, self.paths)
        self.blocked()
        self.assertEqual(self.paths, [])

    def test_contract_position_and_open_order_checks_before_post(self):
        for override in (
            {gw.MARKET: gw.linear(dict(self.contract, contractType="LinearFutures"))},
            {gw.MARKET: gw.linear(dict(self.contract, leverageFilter=dict(self.contract["leverageFilter"],
                                                                         minLeverage="2")))},
            {gw.POSITION: gw.linear(dict(self.held, isReduceOnly=False))},
            {gw.POSITION: gw.linear(dict(self.flat, positionIdx=1))},
            {gw.POSITION: gw.linear(dict(self.flat, liqPrice="10"))},
            {gw.POSITION: gw.linear(dict(self.flat, isReduceOnly=True))},
            {gw.POSITION: gw.linear({k: v for k, v in self.flat.items() if k != "isReduceOnly"})},
            {gw.OPEN: gw.linear(dict(symbol=self.base["symbol"]))},
            {gw.OPEN: dict(timeout=True)},
        ):
            with self.subTest(override=override):
                self.blocked(override)
        self.prepare(target=2)
        off_step = dict(self.contract["leverageFilter"], leverageStep="2")
        self.blocked({gw.MARKET: gw.linear(dict(self.contract, leverageFilter=off_step))})

    def test_unconfirmed_post_or_failed_readback_never_retries_or_claims_success(self):
        for override in ({SET: dict(timeout=True), gw.POSITION: gw.linear(self.flat)},
                         {SET: dict(timeout=True), gw.POSITION: [gw.linear(self.flat), dict(timeout=True)]},
                         {gw.POSITION: [gw.linear(self.flat), dict(timeout=True)]},
                         {gw.POSITION: [gw.linear(self.flat), gw.linear(self.flat)]},
                         {gw.OPEN: [gw.linear(), gw.linear(dict(symbol=self.base["symbol"]))]},
                         {gw.POSITION: [gw.linear(self.flat), gw.linear(dict(self.after, isReduceOnly=True))]},
                         {gw.POSITION: [gw.linear(self.flat), gw.linear(dict(self.after, side="Buy", size="1",
                                                                           avgPrice="100"))]}):
            with self.subTest(override=override):
                data = self.invoke(override)
                self.assertFalse(data["ok"])
                self.assertFalse(data.get("notSent"))
                self.assertEqual(self.paths.count(SET), 1)
