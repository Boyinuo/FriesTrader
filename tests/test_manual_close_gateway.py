"""Exercise Demo web-close history and both position guards with sockets disabled."""
from datetime import datetime, timezone
import json
import os
import subprocess
import unittest

if __package__:
    from . import test_perp_gateway as gw
else:
    import test_perp_gateway as gw


EXECUTIONS = "/v5/execution/list"
DAY_MS = 86_400_000
TODAY = int(datetime.fromisoformat(gw.DAY).replace(tzinfo=timezone.utc).timestamp() * 1000)


class ManualCloseGatewayTests(gw.GatewayFixture):
    def history(self, *, side="Buy", day=TODAY - DAY_MS):
        symbol = self.base["symbol"]
        date = datetime.fromtimestamp(day / 1000, timezone.utc).date().isoformat()
        link = gw.ledger.link_id(self.base["keyId"], date, symbol, "linear")
        entry = dict(symbol=symbol, status="Filled", filled="0.1", qty="0.1", price="100", side=side,
                     orderLinkId=link, orderId="entry", date=date, fill_date=date,
                     fill_time_ms=day + 100, reduceOnly=False)
        fill = dict(symbol=symbol, orderId="web-close", orderLinkId="", execId="first",
                    execType="Trade", createType="CreateByClosing", side="Sell" if side == "Buy" else "Buy",
                    execTime=str(day + 200), execQty="0.04", execValue="4", execPrice="100",
                    execFee="0.002", feeCurrency="USDT", closedSize="0.04")
        second = dict(fill, execId="second", execTime=str(day + 300), execQty="0.06", closedSize="0.060",
                      execValue="6", execFee="0")
        return entry, dict(symbol=symbol, after=link, fills=[second, fill])

    def test_close_replays_before_new_orders_and_does_not_replace_live_position_check(self):
        for side in ("Buy", "Sell"):
            entry, close = self.history(side=side)
            self.authorize(book=dict(orders=[entry, *self.book["orders"]], manual_closes=[close]))
            self.assertEqual(self.call(self.create)["result"], self.ack)
            self.assertTrue(self.call(self.create, {gw.POSITION: gw.linear(self.held)})["notSent"])
            self.assertIn(gw.POSITION, self.calls)
            changed = dict(self.book, orders=[entry, *self.book["orders"]], manual_closes=[close, close])
            self.assertTrue(self.call(self.create, {gw.OPEN: dict(gw.linear(), replaceDemoBook=changed)})["notSent"])
            self.assertIn(gw.OPEN, self.calls)
        self.configure(reduce=True)
        entry, close = self.history(day=TODAY - 2 * DAY_MS)
        active, exit_order = self.book["orders"]
        active.update(fill_time_ms=TODAY - DAY_MS + 1, fill_date=active["date"], orderId="second-entry")
        self.authorize(book=dict(orders=[entry, active, exit_order], manual_closes=[close]))
        self.assertEqual(self.call(self.create)["result"], self.ack)

    def test_same_day_close_blocks_only_that_symbol_and_never_spends_auto_caps(self):
        entry, close = self.history()
        for fill in close["fills"]:
            fill["execTime"] = str(TODAY)
        self.authorize(book=dict(orders=[entry, *self.book["orders"]], manual_closes=[close]))
        self.assertTrue(self.call(self.create)["notSent"])
        self.assertEqual(self.calls, {})
        self.configure(product="stock")
        self.authorize(cfg=dict(max_orders_per_day=1, max_daily_usdt=10),
                       book=dict(orders=[entry, *self.book["orders"]], manual_closes=[close]))
        self.assertEqual(self.call(self.create)["result"], self.ack)

    def test_manual_closes_require_exact_entry_and_reject_conflicting_automatic_exit(self):
        entry, close = self.history()
        pending = self.book["orders"][0]
        exit_order = dict(entry, orderLinkId="ft-" + "b" * 32, orderId="auto-exit",
                          side="Sell", reduceOnly=True, fill_time_ms=entry["fill_time_ms"] + 300)
        for orders, records in (
            ([], [close]), ([entry], [close, close]), ([entry], [dict(close, fills=[])]),
            ([entry], [dict(close, symbol="ABCUSDT")]), ([entry], [dict(close, after="ft-" + "a" * 32)]),
            ([entry, exit_order], [close]), ([dict(entry, reduceOnly=True)], [close]),
            ([dict(entry, status="Rejected")], [close]), ([dict(entry, filled="0.2")], [close]),
            ([entry], None), ([entry], [dict(close, extra=True)]),
        ):
            with self.subTest(orders=orders, records=records):
                self.authorize(book=dict(orders=[*orders, pending], manual_closes=records))
                self.assertTrue(self.call(self.create)["notSent"])
                self.assertEqual(self.calls, {})
        self.configure(network="mainnet")
        entry, close = self.history()
        self.authorize(book=dict(orders=[entry, *self.book["orders"]], manual_closes=[close]))
        self.assertTrue(self.call(self.create)["notSent"])
        self.assertEqual(self.calls, {})

    def test_malformed_or_partial_fills_fail_closed_before_network_access(self):
        entry, close = self.history()
        second, first = close["fills"]
        for change in (
            dict(symbol="XAUUSDT"), dict(orderId="other"), dict(orderLinkId="client"),
            dict(execId=second["execId"]), dict(execType="BustTrade"), dict(createType="CreateByUser"),
            dict(side=entry["side"]), dict(execTime=str(entry["fill_time_ms"])), dict(execTime=str(TODAY)),
            dict(execTime=str(TODAY + DAY_MS)), dict(execQty="0.0399999999999999999", closedSize="0.0399999999999999999"),
            dict(closedSize="0"), dict(execFee="-1"), dict(execFee="4"), dict(execValue="0"), dict(execPrice="NaN"),
            dict(execValue="4.00000002"),
            dict(feeCurrency="BTC"), dict(extra=True),
        ):
            with self.subTest(change=change):
                invalid = dict(close, fills=[second, dict(first, **change)])
                self.authorize(book=dict(orders=[entry, *self.book["orders"]], manual_closes=[invalid]))
                self.assertTrue(self.call(self.create)["notSent"])
                self.assertEqual(self.calls, {})

    def test_leverage_guard_also_replays_the_close_and_rejects_unmatched_records(self):
        entry, close = self.history()
        rules = dict(execution=dict(mode="dry_run", category="linear", market="linear", leverage=2,
                                    quote_coin="USDT"), universe=dict(symbols=self.cfg["symbols"]))
        (self.state / "linear" / "risk_rules.json").write_text(json.dumps(rules), encoding="utf-8")
        request = dict(self.base, op="setLeverage", leverage=2, confirm="SYNC_DEMO_LEVERAGE")
        self.authorize(book=dict(orders=[entry], manual_closes=[close]))
        result = self.call(request, {gw.POSITION: gw.linear(dict(self.flat, isReduceOnly=False))})
        self.assertFalse(result["result"]["changed"])
        self.authorize(book=dict(orders=[entry], manual_closes=[dict(close, fills=close["fills"][:1])]))
        self.assertFalse(self.call(request)["ok"])
        self.assertEqual(self.calls, {})

    def executions(self, pages):
        # This GET supports pagination, unlike the fixture's single-read position endpoints.
        request = dict(self.base, op="executions", startTime=TODAY, endTime=TODAY + 1000)
        (self.root / "mock.json").write_text(json.dumps({EXECUTIONS: pages}), encoding="utf-8")
        log = self.root / "requests"
        log.write_text("", encoding="utf-8")
        env = {k: v for k, v in os.environ.items() if k.upper() in {"PATH", "SYSTEMROOT", "TMP", "TEMP"}}
        result = subprocess.run([gw.NODE, "--import", "./mock.mjs", "scripts/bybit_orders.mjs"], cwd=self.root,
                                input=json.dumps(request), capture_output=True, env=env, encoding="utf-8", timeout=10)
        self.assertEqual(result.stderr, "")
        self.assertNotIn("fake-", result.stdout)
        data = json.loads(result.stdout)
        self.assertEqual(result.returncode, 0 if data["ok"] else 1)
        self.queries = []
        for line in log.read_text(encoding="utf-8").splitlines():
            call = json.loads(line)
            self.assertTrue(call["valid"])
            self.assertEqual((call["origin"], call["method"], call["pathname"]),
                             ("https://api-demo.bybit.com", "GET", EXECUTIONS))
            self.queries.append(call["params"])
        return data

    def test_execution_history_is_demo_linear_only_and_forbids_query_overrides(self):
        req = dict(self.base, op="executions", startTime=TODAY, endTime=TODAY + 1000)
        for args in (dict(network="mainnet"), dict(market="stock-perp"), dict(market="crypto-perp"),
                     dict(market="spot"), dict(startTime=TODAY - 7 * DAY_MS), dict(cursor="override")):
            self.assertEqual(self.call(dict(req, **args))["error"], "Invalid trading gateway request")
            self.assertEqual(self.calls, {})
        del req["market"]
        self.assertEqual(self.call(req)["error"], "Invalid trading gateway request")
        self.assertEqual(self.calls, {})

    def test_execution_pages_filter_fields_keep_nontrades_and_reject_ambiguous_history(self):
        _, close = self.history(day=TODAY)
        fill, other = close["fills"]
        other["execType"] = "BustTrade"
        first = gw.ok(dict(category="linear", list=[dict(fill, unrelated="private")], nextPageCursor="a%3Ab%2Cc"))
        second = gw.ok(dict(category="linear", list=[other], nextPageCursor=""))
        self.assertEqual(self.executions([first, second])["result"], {"fills": [fill, other]})
        query = dict(category="linear", symbol=fill["symbol"], startTime=str(TODAY), endTime=str(TODAY + 1000),
                     limit="100")
        self.assertEqual(self.queries, [query, dict(query, cursor="a:b,c")])
        empty = gw.ok(dict(category="linear", list=[], nextPageCursor=None))
        self.assertEqual(self.executions([first, empty])["result"], {"fills": [fill]})
        for bad in (first, gw.ok(dict(second["result"], nextPageCursor=None)),
                    gw.ok(dict(second["result"], category="spot")),
                    gw.ok(dict(second["result"], list=[dict(fill, symbol="ETHUSDT")])),
                    gw.ok(dict(second["result"], list=[dict(fill, execTime=str(TODAY - 1))]))):
            result = self.executions([first, bad])
            self.assertFalse(result["ok"])
            self.assertNotIn("result", result)
            self.assertEqual(len(self.queries), 2)


if __name__ == "__main__":
    unittest.main()
