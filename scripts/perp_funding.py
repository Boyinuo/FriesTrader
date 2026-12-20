"""Reconcile signed USDT funding transactions for confirmed one-way holdings."""
from bisect import bisect_right
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, localcontext
import re

from scripts import live_ledger as ledger
from scripts.perp_closes import confirmed_rows
from scripts.live_ledger import require
from scripts.markets import category, normalize_market
from scripts.networks import validate_network


DAY = 86_400_000
PAGE = 7 * DAY
OVERLAP = 2 * DAY
EPOCH = date(1970, 1, 1)


def _periods(book, until):
    """Return disjoint, inclusive millisecond windows per symbol, excluding the closing fill."""
    periods, held, last = {}, {}, {}
    for row in confirmed_rows(book):
        require(isinstance(row, dict) and row.get("status") in ledger.FINAL,
                "请先核实待确认订单，再核对资金费。")
        quantity = ledger.amount(row.get("filled"), zero=True)
        ledger.validate_fill(row["status"], quantity, ledger.amount(row.get("qty")))
        if not quantity:
            continue
        symbol, stamp, side = row.get("symbol"), row.get("fill_time_ms"), row.get("side")
        require(isinstance(symbol, str) and re.fullmatch(r"[A-Z0-9]{1,32}USDT", symbol)
                and side in ("Buy", "Sell") and type(row.get("reduceOnly")) is bool,
                "永续合约成交数据无效，无法核对资金费。")
        require(type(stamp) is int and 10**12 <= stamp < 10**13 and last.get(symbol, 0) < stamp <= until
                and (EPOCH + timedelta(days=stamp // DAY)).isoformat() == row.get("fill_date"),
                "成交时间 fill_time_ms 缺失或不一致，请先核对原始成交记录。")
        last[symbol] = stamp
        if not row["reduceOnly"]:
            require(symbol not in held, "账本中同一合约存在重叠的开仓记录。")
            held[symbol] = (stamp, side, quantity)
            continue
        require(symbol in held, "减仓记录缺少对应的已确认开仓记录。")
        start, direction, size = held[symbol]
        require(side != direction and quantity <= size, "账本中的合约减仓记录无效。")
        if quantity == size:
            periods.setdefault(symbol, []).append((start, stamp - 1))
            del held[symbol]
        else:
            held[symbol] = (start, direction, size - quantity)
    for symbol, (start, _, _) in held.items():
        periods.setdefault(symbol, []).append((start, until))
    return periods


def _record(events, market, symbol, row, windows):
    """Reject incorrect time ranges and conflicting IDs, including in persisted data."""
    require(isinstance(row, dict), "资金费记录无效。")
    uid, raw, value = row.get("id"), row.get("transactionTime"), row.get("funding")
    require(isinstance(uid, str) and re.fullmatch(r"[A-Za-z0-9_.:-]{1,160}", uid)
            and isinstance(raw, str) and re.fullmatch(r"[0-9]{13}", raw)
            and isinstance(value, str) and re.fullmatch(r"-?(?:0|[1-9][0-9]{0,39})(?:\.[0-9]{1,32})?", value)
            and normalize_market(row.get("market", market)) == normalize_market(market)
            and row.get("symbol", symbol) == symbol,
            "资金费流水格式错误或与合约不符。")
    stamp = int(raw)
    i = bisect_right(windows, (stamp, 10**14)) - 1
    require(i >= 0 and stamp <= windows[i][1], "资金费结算时间不在已确认的持仓期间内。")
    item = dict(market=market, symbol=symbol, id=uid, transactionTime=raw, funding=value)
    if uid in events:
        previous = events[uid]
        require(previous["symbol"] == symbol and previous["transactionTime"] == raw
                and Decimal(previous["funding"]) == Decimal(value), "同一资金费流水号对应不同记录。")
    else:
        events[uid] = item


def _stored(book, windows, until):
    require(category(book.get("market")) == "linear", "需要永续合约资金费账本。")
    rows = book.get("funding", [])
    through = book.get("funding_through_ms", 0)
    require(isinstance(rows, list) and type(through) is int and 0 <= through <= until
            and (not through or "funding" in book), "资金费账本或 UTC 截止时间无效。")
    events = {}
    for row in rows:
        require(isinstance(row, dict) and isinstance(row.get("symbol"), str),
                "本地资金费流水缺少合约代码。")
        symbol = row["symbol"]
        _record(events, book["market"], symbol, row, windows.get(symbol, []))
        require(int(row["transactionTime"]) <= through, "资金费流水时间晚于上次同步时间。")
    return events, through


def refresh(book, now: datetime):
    """Stage the entire scan in memory. The caller saves the book after success."""
    require(isinstance(now, datetime) and now.utcoffset() is not None, "截止时间必须包含时区。")
    require(category(book.get("market")) == "linear", "需要有效的永续合约交易账本。")
    validate_network(book.get("network"))
    until = (now.astimezone(timezone.utc) - datetime(1970, 1, 1, tzinfo=timezone.utc)) // timedelta(milliseconds=1)
    with localcontext() as ctx:
        ctx.prec = 128
        windows = _periods(book, until)
        events, through = _stored(book, windows, until)
        if not windows:
            return
        for symbol, periods in windows.items():
            for start, end in periods:
                # Revisit recent settlements, including positions just closed.
                cursor = max(start, through - OVERLAP)
                while cursor <= end:
                    upper = min(end, cursor + PAGE - 1)
                    result = ledger.gateway(book["network"], "funding", keyId=book["keyId"],
                                            market=book["market"], symbol=symbol,
                                            startTime=cursor, endTime=upper)
                    require(isinstance(result, dict) and isinstance(result.get("events"), list),
                            "未收到有效的资金费流水。")
                    for row in result["events"]:
                        _record(events, book["market"], symbol, row, [(cursor, upper)])
                    cursor = upper + 1
    ordered = sorted(events.values(), key=lambda r: (r["transactionTime"], r["symbol"], r["id"]))
    book.update(funding=ordered, funding_through_ms=until)


def totals(book, today: date):
    """Return all-time, UTC-day and ISO-week funding. Receipts are already positive."""
    total = daily = weekly = Decimal(0)
    if "funding" not in book and "funding_through_ms" not in book:
        return total, daily, weekly
    midnight = (today - EPOCH).days * DAY
    monday = midnight - today.weekday() * DAY
    until = midnight + DAY - 1
    with localcontext() as ctx:
        ctx.prec = 128
        events, _ = _stored(book, _periods(book, until), until)
        for row in events.values():
            stamp, value = int(row["transactionTime"]), Decimal(row["funding"])
            total += value
            if stamp >= midnight:
                daily += value
            if stamp >= monday:
                weekly += value
    return total, daily, weekly
