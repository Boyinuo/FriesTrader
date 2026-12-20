"""Public Bybit V5 quotes with explicit USDT spot and perpetual product checks."""
from decimal import Decimal, InvalidOperation
import re

from scripts.networks import validate_network


MARKETS = ("spot", "linear")
LEGACY_PERPS = ("crypto-perp", "tradfi-perp")
_SYMBOL = re.compile(r"[A-Z0-9]+USDT")


def normalize_market(market):
    """Keep old market identities distinct when reading class-specific files."""
    if market == "stock-perp":
        return "tradfi-perp"
    if market not in MARKETS + LEGACY_PERPS:
        raise ValueError("市场参数请选择 " + " 或 ".join(MARKETS))
    return market


def category(market):
    return "spot" if normalize_market(market) == "spot" else "linear"


def _check_usdt_symbol(symbol):
    if not isinstance(symbol, str) or not _SYMBOL.fullmatch(symbol):
        raise ValueError("交易对须为大写 USDT 代码，如 BTCUSDT")
    return symbol


def validate_symbol(market, symbol):
    """Check syntax offline. Only exchange metadata identifies the actual product."""
    category(market)
    return _check_usdt_symbol(symbol)


def perpetual_class(item):
    """Classify linear instruments from exchange metadata, never from the symbol."""
    kind = item.get("symbolType")
    # An explicit empty type denotes crypto. Missing metadata is not equivalent.
    if kind == "" and item.get("marketRegion", "") == "" and item.get("underlyingTicker", "") == "":
        return "crypto-perp"
    if kind == "commodity" or (kind == "stock" and item.get("marketRegion") == "US"):
        return "tradfi-perp"
    return None


def validate_instrument(market, symbol, item):
    """Reject mismatched instruments even when markets share a symbol or category."""
    market = normalize_market(market)
    expected = category(market)
    _check_usdt_symbol(symbol)
    if (not isinstance(item, dict) or item.get("symbol") != symbol
            or item.get("category", expected) != expected or item.get("baseCoin") != symbol[:-4]
            or item.get("quoteCoin") != "USDT" or item.get("status") != "Trading"
            or item.get("isPreListing", False) is not False):
        raise ValueError(f"{symbol} 当前不可交易或产品信息不符，请检查 --market {market}")
    if market == "spot":
        if (any(k in item for k in ("contractType", "settleCoin", "optionsType", "leverageFilter"))
                or item.get("symbolType") in ("linear", "inverse", "option", "stock", "commodity", "ETF")):
            raise ValueError(f"{symbol} 返回了合约数据，请检查现货代码")
        return item

    if item.get("contractType") != "LinearPerpetual" or item.get("settleCoin") != "USDT":
        raise ValueError(f"{symbol} 仅支持 USDT 结算的永续合约")
    product = perpetual_class(item)
    if product is None or market not in ("linear", product):
        raise ValueError(f"{symbol} 合约类型不符，请检查 --market {market}")
    return item


def _single(path, product, symbol, network):
    from scripts.market_data import MissingMarketData, public_get

    result = public_get("/v5/market/" + path, {"category": product, "symbol": symbol}, network=network)
    items = result.get("list")
    if path == "tickers" and result.get("category") == product and items == []:
        raise MissingMarketData(f"{symbol} 缺少行情")
    if (result.get("category") != product or not isinstance(items, list) or len(items) != 1
            or not isinstance(items[0], dict) or items[0].get("symbol") != symbol):
        data = "行情" if path == "tickers" else "产品信息"
        raise ValueError(f"{symbol} {data}缺失或不符，请检查 --market 和网络环境")
    return items[0]


def instrument(market, symbol, *, network="mainnet"):
    validate_network(network)
    _check_usdt_symbol(symbol)
    item = _single("instruments-info", category(market), symbol, network)
    return validate_instrument(market, symbol, item)


def perpetual_instrument(symbol, *, network="mainnet"):
    """For unfiltered funding requests, accept any supported perpetual class."""
    return instrument("linear", symbol, network=network)


def _ticker(market, symbol, network, *, allow_empty_book=False):
    from scripts.market_data import MissingMarketData

    item = _single("tickers", category(market), symbol, network)
    try:
        prices = {}
        for key in ("lastPrice", "bid1Price", "ask1Price"):
            raw = item.get(key)
            if key == "lastPrice" and raw in (None, ""):
                continue
            if allow_empty_book and key != "lastPrice" and raw == "":
                continue
            if not isinstance(raw, str) or "_" in raw:
                raise ValueError
            value = Decimal(raw)
            if key == "lastPrice" and value.is_zero():
                continue
            if not value.is_finite() or value <= 0:
                raise ValueError
            prices[key] = value
        if "bid1Price" in prices and "ask1Price" in prices and prices["bid1Price"] > prices["ask1Price"]:
            raise ValueError
    except (InvalidOperation, ValueError):
        raise ValueError(f"{symbol} 最新价或买卖报价无效") from None
    if "lastPrice" not in prices:
        raise MissingMarketData(f"{symbol} 缺少最新成交价")
    return item


def ticker(market, symbol, *, network="mainnet"):
    # A linear ticker alone cannot distinguish stocks, commodities and crypto.
    instrument(market, symbol, network=network)
    return _ticker(market, symbol, network)


def quote(market, symbol, *, network="mainnet", allow_empty_book=False):
    item = instrument(market, symbol, network=network)
    return {"market": market, "category": category(market), "symbol": symbol,
            "instrument": item, "ticker": _ticker(market, symbol, network, allow_empty_book=allow_empty_book)}
