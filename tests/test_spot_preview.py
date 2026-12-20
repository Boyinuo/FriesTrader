"""Exercise the public CLI with local instrument fixtures only."""
from decimal import Decimal
import json
from pathlib import Path
import subprocess
import sys
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "spot_preview.py"


class SpotPreviewTests(unittest.TestCase):
    def setUp(self):
        # The category is on result, not on the nested result.list[0].
        self.instrument = {
            "symbol": "BTCUSDT", "baseCoin": "BTC", "quoteCoin": "USDT", "status": "Trading",
            "priceFilter": {"tickSize": "0.1"},
            "lotSizeFilter": {
                "basePrecision": "0.000001", "minOrderAmt": "5", "maxMarketOrderQty": "41.5",
                # These obsolete limits deliberately conflict with the active ones.
                "minOrderQty": "999", "maxOrderQty": "0.000001", "maxOrderAmt": "1",
            },
        }

    def run_cli(self, *args, raw=None, stdin=False):
        data = json.dumps(self.instrument) if raw is None else raw
        proc = subprocess.run(
            [sys.executable, str(SCRIPT), *args, "--instrument", "-" if stdin else data],
            input=data if stdin else None, capture_output=True, text=True, timeout=10, check=True,
        )
        self.assertEqual(proc.stderr, "")
        result = json.loads(proc.stdout)
        self.assertEqual(set(result), {"passed", "price", "quantity", "notional_usdt", "reason"})
        if result["passed"]:
            for field in ("price", "quantity", "notional_usdt"):
                self.assertIsInstance(result[field], str)
            self.assertIsNone(result["reason"])
        else:
            self.assertTrue(result["reason"])
            for field in ("price", "quantity", "notional_usdt"):
                self.assertIsNone(result[field])
        return result

    def buy(self, amount="100", price="30000.1", **kwargs):
        return self.run_cli("--side", "buy", "--price", price, "--amount", amount, **kwargs)

    def sell(self, quantity, price="10", **kwargs):
        return self.run_cli("--side", "sell", "--price", price, "--quantity", quantity, **kwargs)

    def test_buy_floors_to_budget_and_ignores_deprecated_limits(self):
        result = self.buy()
        self.assertTrue(result["passed"])
        self.assertEqual(result["price"], "30000.1")
        self.assertEqual(result["quantity"], "0.003333")
        self.assertEqual(result["notional_usdt"], "99.9903333")

    def test_just_below_boundary_does_not_round_up(self):
        budget = "5.9999999999999999999999999999999999999999999"
        result = self.buy(budget, "3")
        self.assertEqual(result["quantity"], "1.999999")
        self.assertLessEqual(Decimal(result["notional_usdt"]), Decimal(budget))

    def test_sell_stdin_and_non_power_of_ten_step(self):
        self.instrument["lotSizeFilter"]["basePrecision"] = "0.025"
        result = self.sell("1.07499", stdin=True)
        self.assertEqual(result["quantity"], "1.050")
        self.assertEqual(Decimal(result["notional_usdt"]), Decimal("10.5"))

    def test_minimum_applies_after_flooring(self):
        self.instrument["lotSizeFilter"]["basePrecision"] = "0.25"
        self.assertIn("minOrderAmt", self.buy("5", "3")["reason"])
        self.assertIn("minOrderAmt", self.sell("0.49", "10")["reason"])
        self.assertTrue(self.buy("5", "10")["passed"])
        self.assertIn("zero", self.sell("0.0001")["reason"])

    def test_exact_maximum_allowed_but_excess_rejected(self):
        self.assertTrue(self.sell("41.5")["passed"])
        self.assertIn("maxMarketOrderQty", self.sell("41.500001")["reason"])
        self.assertIn("maxMarketOrderQty", self.buy("420", "10")["reason"])

    def test_off_tick_quote_is_never_repriced(self):
        self.instrument["priceFilter"]["tickSize"] = "0.05"
        self.assertTrue(self.buy("10", "10.05")["passed"])
        self.assertIn("tickSize", self.buy("10", "10.04")["reason"])
        self.assertIn("tickSize", self.sell("1", "10.01")["reason"])

    def test_rejects_non_spot_and_mismatched_instruments(self):
        for field, value in (("category", "linear"), ("contractType", "LinearPerpetual"),
                             ("optionsType", "Put"), ("quoteCoin", "USDC"), ("status", "PreLaunch"),
                             ("symbol", "BTCUSDC"), ("baseCoin", "ETH")):
            with self.subTest(field=field):
                self.assertFalse(self.buy(raw=json.dumps({**self.instrument, field: value}))["passed"])

    def test_required_limits_cannot_be_replaced_by_obsolete_fields(self):
        for group, name in (("priceFilter", "tickSize"), ("lotSizeFilter", "basePrecision"),
                            ("lotSizeFilter", "minOrderAmt"), ("lotSizeFilter", "maxMarketOrderQty")):
            with self.subTest(name=name):
                filters = self.instrument[group].copy()
                del filters[name]
                self.assertIn(name, self.buy(raw=json.dumps({**self.instrument, group: filters}))["reason"])

    def test_invalid_decimals_fail_closed(self):
        for value in ("0", "-1", "NaN", "Infinity", "1_0", "bad"):
            with self.subTest(amount=value):
                self.assertFalse(self.buy(value)["passed"])
        self.assertFalse(self.buy(price="NaN")["passed"])
        self.assertFalse(self.sell("-1")["passed"])
        for value in (None, False, 0, "-1", "NaN", "Infinity"):
            with self.subTest(step=value):
                self.instrument["lotSizeFilter"]["basePrecision"] = value
                self.assertFalse(self.buy()["passed"])

    def test_malformed_instrument_and_side_inputs_return_json(self):
        for raw in ("{", "null", "[]", '{"result":{"list":[]}}'):
            with self.subTest(raw=raw):
                self.assertFalse(self.buy(raw=raw)["passed"])
        for args in (("--side", "sell", "--amount", "100"), ("--side", "buy", "--quantity", "1"),
                     ("--side", "buy", "--quantity", "1", "--amount", "10"), ("--side", "buy")):
            with self.subTest(args=args):
                self.assertFalse(self.run_cli("--price", "10", *args)["passed"])


if __name__ == "__main__":
    unittest.main()
