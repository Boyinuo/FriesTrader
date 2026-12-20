"""Verify that previous perpetual ledgers can only be reconciled, never traded."""
import unittest

if __package__:
    from . import test_perp_gateway as gateway
else:
    import test_perp_gateway as gateway


LEGACY = (("stock-perp", "stock"), ("crypto-perp", "crypto"))


class LinearGatewayTests(gateway.GatewayFixture):
    def test_same_network_legacy_book_blocks_creation_but_not_reconciliation(self):
        for market, _ in LEGACY:
            folder = self.state / market
            folder.mkdir()
            (folder / "auto-mainnet.json").touch()
            self.assertTrue(self.call(self.create)["ok"])
            legacy = folder / "auto-demo.json"
            legacy.touch()
            self.assertTrue(self.call(self.create)["notSent"])
            self.assertEqual(self.calls, {})
            self.check_order_status()
            legacy.unlink()

    def check_order_status(self):
        order = dict(self.ack, symbol=self.base["symbol"], side="Buy", orderType="Limit",
                     timeInForce="IOC", reduceOnly=False, positionIdx=0, orderStatus="Filled")
        self.assertEqual(self.call(self.status, {gateway.OPEN: gateway.linear(order)})["result"], order)
        self.assertEqual(self.calls[gateway.OPEN]["category"], "linear")

    def test_old_markets_only_support_order_and_funding_reconciliation(self):
        # Even a valid old book with no competing linear book cannot authorize new trades.
        (self.state / "linear" / "auto-demo.json").unlink()
        for market, product in LEGACY:
            with self.subTest(market=market):
                self.configure(product=product, market=market)
                self.check_order_status()
                funding = dict(self.base, op="funding", startTime=1735516800000, endTime=1735516801000)
                response = gateway.ok(dict(list=[], nextPageCursor=""))
                self.assertEqual(self.call(funding, {gateway.FUNDING: response})["result"], {"events": []})
                for req in (self.create, dict(self.base, op="position"), dict(self.base, op="margin")):
                    self.assertEqual(self.call(req)["error"], "Invalid trading gateway request")
                    self.assertEqual(self.calls, {})

    def test_old_order_id_cannot_authorize_new_linear_intent(self):
        for market, product in LEGACY:
            with self.subTest(market=market):
                self.configure(product=product, market=market)
                old_link = self.create["orderLinkId"]
                (self.state / market / "auto-demo.json").unlink()
                self.configure(product=product)
                self.assertNotEqual(old_link, self.create["orderLinkId"])
                self.authorize(row=dict(orderLinkId=old_link))
                self.assertTrue(self.call(dict(self.create, orderLinkId=old_link))["notSent"])
                self.assertEqual(self.calls, {})


if __name__ == "__main__":
    unittest.main()
