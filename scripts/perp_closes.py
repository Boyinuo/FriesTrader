"""Reconcile a complete Web close against its Demo linear opening. No exchange writes."""
from datetime import datetime, timezone
from decimal import Decimal, localcontext
import json
import os
import re

from scripts import live_ledger as ledger
from scripts.live_ledger import amount, require
from scripts.terminal import highlight, paint


_ID = re.compile(r"[A-Za-z0-9_-]{1,80}")
_FIELDS = {"symbol", "orderId", "orderLinkId", "execId", "execType", "createType", "side", "execTime",
           "execQty", "execValue", "execPrice", "execFee", "feeCurrency", "closedSize"}
_WEEK_MS = 7 * 86_400_000


def _time(fill):
    raw = fill.get("execTime")
    require(isinstance(raw, str) and re.fullmatch(r"[0-9]{13}", raw), "成交时间无效。")
    return int(raw)


def _trade(fill, symbol, side):
    require(fill.get("symbol") == symbol and fill.get("execType") == "Trade" and fill.get("side") == side
            and fill.get("feeCurrency") == "USDT"
            and all(isinstance(fill.get(k), str) and _ID.fullmatch(fill[k]) for k in ("orderId", "execId")),
            f"{symbol} 成交类型、方向、编号或手续费币种不符。")
    qty, value = amount(fill.get("execQty")), amount(fill.get("execValue"))
    fee = amount(fill.get("execFee"), zero=True)
    require(fee < value and abs(amount(fill.get("execPrice")) * qty - value) <= Decimal("0.00000001"),
            f"{symbol} 成交价格、金额或手续费不符。")
    return qty, value, fee


def _close_row(opening, record, seen, order_ids):
    """Replay a single exchange order. Its fills can share the same timestamp."""
    symbol, fills = opening["symbol"], record.get("fills")
    stamp = opening.get("fill_time_ms")
    require(opening.get("reduceOnly") is False and opening["status"] in ledger.FINAL
            and type(stamp) is int and record.get("symbol") == symbol
            and isinstance(fills, list) and fills and all(isinstance(f, dict) for f in fills),
            f"{symbol} 手动平仓缺少对应的开仓记录或成交明细。")
    side = "Sell" if opening["side"] == "Buy" else "Buy"
    order_id = fills[0].get("orderId")
    qty = value = fee = Decimal(0)
    last = 0
    for fill in fills:
        size, cost, charge = _trade(fill, symbol, side)
        when = _time(fill)
        require(fill.keys() == _FIELDS and fill.get("createType") == "CreateByClosing" and fill.get("orderLinkId") == ""
                and amount(fill.get("closedSize")) == size and when > stamp
                and fill["orderId"] == order_id and order_id not in order_ids and fill["execId"] not in seen
                and (not last or when // 86_400_000 == last // 86_400_000),
                f"{symbol} 无法确认单笔手动全平，存在其他成交、重复记录或时间异常。")
        seen.add(fill["execId"])
        last = max(last, when)
        qty, value, fee = qty + size, value + cost, fee + charge
    require(qty == amount(opening["filled"]), f"{symbol} 手动平仓数量与原开仓成交量不符。")
    order_ids.add(order_id)
    day = datetime.fromtimestamp(last // 1000, timezone.utc).date().isoformat()
    return dict(symbol=symbol, side=side, reduceOnly=True, reason="manual_close", status="Filled",
                qty=format(qty, "f"), filled=format(qty, "f"), value=format(value, "f"), orderId=order_id,
                base_fee="0", quote_fee=format(fee, "f"), date=day, fill_date=day, fill_time_ms=last)


def confirmed_rows(book):
    """Insert verified closes after their opening for accounting only, never as bot attempts."""
    orders = book["orders"]
    if "manual_closes" not in book:
        return orders
    records = book["manual_closes"]
    require(book.get("market") == "linear" and book.get("network") == "demo" and isinstance(records, list),
            "仅 Demo 永续账本允许手动平仓记录。")
    by_opening = {}
    for record in records:
        require(isinstance(record, dict) and record.keys() == {"symbol", "after", "fills"}
                and isinstance(record.get("after"), str)
                and record["after"] not in by_opening, "手动平仓记录无效或重复。")
        by_opening[record["after"]] = record
    result, seen = [], set()
    order_ids = {row.get("orderId") for row in orders if isinstance(row.get("orderId"), str)}
    with localcontext() as ctx:
        ctx.prec = 128
        for row in orders:
            result.append(row)
            record = by_opening.pop(row.get("orderLinkId"), None)
            if record is not None:
                result.append(_close_row(row, record, seen, order_ids))
    require(not by_opening, "手动平仓记录没有匹配的开仓订单。")
    return result


def closed_on(book, day):
    if not book.get("manual_closes"):
        return set()
    return {r["symbol"] for r in confirmed_rows(book)
            if r.get("reason") == "manual_close" and r["fill_date"] == day.isoformat()}


def _history(book, opening, until):
    symbol = opening["symbol"]
    start = opening.get("fill_time_ms")
    require(type(start) is int and 0 < until - start < _WEEK_MS and not opening["reduceOnly"],
            f"{symbol} 仅支持近 7 天内开仓、未经过其他减仓的 Demo 持仓。")
    # IOC order updatedTime can be slightly later than its first execution.
    lower = max(start - 60_000, until - _WEEK_MS)
    result = ledger.gateway("demo", "executions", keyId=book["keyId"], market="linear", symbol=symbol,
                            startTime=lower, endTime=until)
    fills = result.get("fills")
    require(isinstance(fills, list) and all(isinstance(f, dict) and f.get("symbol") == symbol
            and lower <= _time(f) <= until for f in fills), f"{symbol} 成交历史不完整。")
    trades = [f for f in fills if f.get("execType") != "Funding"]
    anchor = [f for f in trades if f.get("orderId") == opening.get("orderId")]
    require(anchor, f"{symbol} 未查到原开仓成交，无法核对手动平仓。")
    qty = value = fee = Decimal(0)
    seen = set()
    for fill in anchor:
        size, cost, charge = _trade(fill, symbol, opening["side"])
        require(fill.get("orderLinkId") == opening["orderLinkId"] and fill["execId"] not in seen
                and _time(fill) <= start and amount(fill.get("closedSize"), zero=True) == 0,
                f"{symbol} 开仓成交与原订单不符。")
        seen.add(fill["execId"])
        qty, value, fee = qty + size, value + cost, fee + charge
    require((qty, value, fee) == (amount(opening["filled"]), amount(opening["value"]),
                                  amount(opening["quote_fee"], zero=True)),
            f"{symbol} 原开仓成交量、金额或手续费不符。")
    first = min(map(_time, anchor))
    exits = [f for f in trades if _time(f) >= first and f.get("orderId") != opening["orderId"]]
    require(exits and all(isinstance(f.get("execId"), str) and f["execId"] not in seen for f in exits),
            f"{symbol} 手动平仓成交尚未确认或编号重复，请稍后重试。")
    return dict(symbol=symbol, after=opening["orderLinkId"], fills=sorted(exits, key=_time))


def reconcile(path, book):
    """Return True when the locked sync has already saved the book and refreshed funding."""
    from scripts import auto_trade, perp_funding, perp_trade

    if book.get("network") != "demo" or book.get("market") != "linear" or not book["orders"]:
        return False
    now = auto_trade.utcnow()
    held = perp_trade.portfolio(book, now.date())[1]
    candidates = []
    for symbol in sorted(held):
        current = perp_trade.read_position(book, symbol)
        if current.get("side") == "" and amount(current.get("size"), zero=True) == 0:
            candidates.append(symbol)
        else:
            perp_trade.position_details(book, symbol, held, current=current)
    if not candidates:
        return False
    require(path.is_file() and not path.is_symlink(), "未找到独立的 Demo 永续账本。")
    for market in ("crypto-perp", "stock-perp"):
        require(not os.path.lexists(path.parent.parent / market / path.name), "存在旧版 Demo 账本，请先核对。")
    original = path.read_bytes()
    require(json.loads(original) == book, "核对期间账本已变更，请重试。")
    print(paint("正在核实手动平仓", "info"), "|", "、".join(candidates), flush=True)
    until = int(auto_trade.utcnow().timestamp() * 1000)
    staged = dict(book, manual_closes=list(book.get("manual_closes", [])))
    for symbol in candidates:
        opening = next(r for r in reversed(book["orders"])
                       if r["symbol"] == symbol and amount(r["filled"], zero=True))
        record = _history(book, opening, until)
        staged["manual_closes"].append(record)
    # Validate amounts and exact funding windows before making any local change.
    perp_funding.refresh(staged, auto_trade.utcnow())
    remaining = perp_trade.portfolio(staged, auto_trade.utcnow().date())[1]
    require(set(remaining) == set(held) - set(candidates), "导入后持仓与预期不符。")
    for symbol in sorted(held):
        perp_trade.position_details(staged, symbol, remaining)
    require(path.read_bytes() == original, "核对期间账本已变更，请重试。")
    backup = path.parent / "backups" / f"auto-demo-{now:%Y%m%dT%H%M%S%fZ}.json"
    backup.parent.mkdir(exist_ok=True)
    with backup.open("xb") as out:
        out.write(original)
        out.flush()
        os.fsync(out.fileno())
    ledger.save(path, staged)
    book.update(staged)
    for symbol in candidates:
        print(paint(symbol, "symbol"), "| 已核实手动全平 | 数量",
              highlight(format(held[symbol]["quantity"], "f"), "quantity"))
    print(paint("已导入手动平仓", "success"), f"| {len(candidates)} 笔 | 平仓当日（UTC）不再开回对应合约")
    print("原账本备份", backup)
    return True
