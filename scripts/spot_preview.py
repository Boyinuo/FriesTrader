#!/usr/bin/env python3
# Part of FriesTrader (https://github.com/YizhiSong/FriesTrader)
# Copyright (c) 2026 Yizhi Song, MIT License -- see LICENSE
"""按买一价或卖一价在本地预览 Bybit USDT 现货市价单，无需连接账户。"""
from decimal import Decimal, DecimalException, Inexact, localcontext
import json
import re
import sys

if __package__:
    from .terminal import TerminalParser
else:
    # Isolated scripts (-I) cannot import siblings from sys.path.
    from pathlib import Path
    from runpy import run_path
    TerminalParser = run_path(str(Path(__file__).resolve().with_name("terminal.py")))["TerminalParser"]


class PreviewParser(TerminalParser):
    def error(self, message):
        # Keep the same JSON response shape even for missing CLI arguments.
        raise ValueError(message)


def positive(value, field):
    if not re.fullmatch(r"(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?", str(value)):
        raise ValueError(f"{field} must be a positive finite decimal")
    number = Decimal(value)
    if not number.is_finite() or number <= 0:
        raise ValueError(f"{field} must be a positive finite decimal")
    return number


def size_order(instrument, side, price, *, amount=None, quantity=None, limit=False):
    """Validate and floor an order against the matching spot instrument limits."""
    if not isinstance(instrument, dict):
        raise ValueError("Expected a single getInstrumentsInfo instrument object")
    # Bybit returns category on the result envelope, outside each instrument.
    if (instrument.get("category", "spot") != "spot"
            or instrument.get("symbolType") in ("linear", "inverse", "option")
            or any(k in instrument for k in ("contractType", "optionsType", "settleCoin", "leverageFilter"))):
        raise ValueError("Only spot instruments are supported")
    if instrument.get("status") != "Trading" or instrument.get("quoteCoin") != "USDT":
        raise ValueError("Expected status Trading and quoteCoin USDT")
    symbol = instrument.get("symbol")
    if (not isinstance(symbol, str) or not re.fullmatch(r"[A-Z0-9]+USDT", symbol)
            or instrument.get("baseCoin", symbol[:-4]) != symbol[:-4]):
        raise ValueError("Invalid USDT pair symbol or baseCoin")
    price_filter = instrument.get("priceFilter")
    lot = instrument.get("lotSizeFilter")
    if not isinstance(price_filter, dict) or not isinstance(lot, dict):
        raise ValueError("Missing priceFilter or lotSizeFilter")
    tick = positive(price_filter.get("tickSize"), "tickSize")
    step = positive(lot.get("basePrecision"), "basePrecision")
    minimum = positive(lot.get("minOrderAmt"), "minOrderAmt")
    cap = "maxLimitOrderQty" if limit else "maxMarketOrderQty"
    maximum = positive(lot.get(cap), cap)
    price = positive(price, "price")
    if side not in ("buy", "sell") or (side == "buy") != (amount is not None) or (amount is None) == (quantity is None):
        raise ValueError("Buys require --amount and sells require --quantity")

    with localcontext() as ctx:
        ctx.prec = 128
        ctx.traps[Inexact] = True
        if price % tick:
            raise ValueError("Quoted price is off tickSize")
        # Count whole base increments directly. Rounding an intermediate
        # amount / price could push a buy just below a boundary over budget.
        if side == "buy":
            steps = positive(amount, "amount") // (price * step)
        else:
            steps = positive(quantity, "quantity") // step
        quantity = steps * step
        notional = quantity * price

    if quantity == 0:
        raise ValueError("Quantity rounds down to zero at basePrecision")
    if quantity > maximum:
        raise ValueError("Quantity exceeds " + cap)
    if notional < minimum:
        raise ValueError("Rounded notional is below minOrderAmt")
    return {"passed": True, "quantity": format(quantity, "f"),
            "notional_usdt": format(notional, "f"), "price": format(price, "f"), "reason": None}


def preview(args):
    raw = sys.stdin.read() if args.instrument == "-" else args.instrument
    return size_order(json.loads(raw, parse_float=Decimal), args.side, args.price,
                      amount=args.amount, quantity=args.quantity)


def main():
    parser = PreviewParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--side", choices=("buy", "sell"), required=True, help="交易方向，buy 买入，sell 卖出")
    parser.add_argument("--price", required=True, metavar="价格", help="买入填卖一价，卖出填买一价")
    size = parser.add_mutually_exclusive_group(required=True)
    size.add_argument("--amount", metavar="金额", help="买入最多使用的 USDT 金额")
    size.add_argument("--quantity", metavar="数量", help="卖出的基础币数量上限")
    parser.add_argument("--instrument", required=True, metavar="规格",
                        help="单个 Bybit 交易对的 JSON 规格，填 - 从标准输入读取")
    try:
        result = preview(parser.parse_args())
    except (ValueError, DecimalException, RecursionError) as exc:
        reason = str(exc) if isinstance(exc, ValueError) else "Invalid numeric precision or input"
        result = {"passed": False, "quantity": None, "notional_usdt": None, "price": None, "reason": reason}
    print(json.dumps(result, allow_nan=False))


if __name__ == "__main__":
    main()
