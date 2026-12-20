"""Persist intent before sending. Only exchange-confirmed fills change the strategy book."""
from datetime import date, datetime, timezone
from decimal import Decimal
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import time

from scripts.market_rules import storage_market
from scripts.networks import validate_network
from scripts.terminal import error_text, highlight, paint


FINAL = {"Filled", "PartiallyFilledCanceled", "Cancelled", "Rejected", "Deactivated"}
_STATUS_TEXT = {
    "Filled": "已成交", "PartiallyFilledCanceled": "部分成交，余单已撤",
    "Cancelled": "已撤单", "Rejected": "已拒绝", "Deactivated": "已失效",
}
GATEWAY = Path(__file__).with_name("bybit_orders.mjs").resolve()


def require(ok, message):
    if not ok:
        raise ValueError(message)


def amount(value, *, zero=False):
    require(isinstance(value, str) and re.fullmatch(r"\d{1,40}(?:\.\d{1,40})?", value, re.ASCII),
            "订单或余额中的数值格式无效。")
    result = Decimal(value)
    require(zero or result > 0, "金额或数量必须大于零。")
    return result


class Refused(ValueError):
    """Confirmed local pre-send block or explicit refusal from the exchange."""


class AwaitingFill(ValueError):
    """The order may still be propagating through the exchange."""


class ReadUnavailable(ValueError):
    """Only transient Demo account reads, never an order submission or settlement."""


def gateway(network, op, **fields):
    validate_network(network)
    node = shutil.which("node")
    require(node, "访问 Bybit 私人账户需要 Node.js 20.6 或更高版本。")
    env = {k: v for k, v in os.environ.items() if k.upper() in {
        "SYSTEMROOT", "PATH", "TEMP", "TMP", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY"}}
    env["NODE_USE_ENV_PROXY"] = "1"
    payload = json.dumps(dict(network=network, op=op, **fields), allow_nan=False)
    response = subprocess.run([node, str(GATEWAY)], input=payload.encode(), capture_output=True,
                              env=env, timeout=40, cwd=GATEWAY.parent.parent)
    try:
        data = json.loads(response.stdout)
    except (UnicodeError, ValueError):
        raise ValueError("交易网关返回的数据格式无效。") from None
    require(isinstance(data, dict), "交易网关响应无效。")
    if response.returncode != 0 or data.get("ok") is not True:
        if network == "demo" and op in ("position", "margin", "quota", "funding", "executions") and data.get("readUnavailable") is True:
            raise ReadUnavailable("模拟盘账户暂时无法读取。")
        blocked = data.get("rejected") is True or data.get("notSent") is True
        error = Refused if op == "create" and blocked else ValueError
        raise error(error_text(data.get("error", "交易网关请求失败。")))
    result = data.get("result")
    require(isinstance(result, dict) or (op == "status" and result is None), "Bybit 未返回有效结果。")
    return result


def save(path, book):
    # Readers always see a complete version. Flush the pending record before a POST.
    raw = (json.dumps(book, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode()
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        tmp = Path(handle.name)
        handle.write(raw)
        handle.flush()
        os.fsync(handle.fileno())
    try:
        tmp.replace(path)
        if os.name == "posix":
            fd = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
    finally:
        tmp.unlink(missing_ok=True)


def link_id(key_id, day, symbol, market="spot", *, intraday_exit=False):
    market = storage_market(market)
    owner = key_id if market == "spot" else f"{key_id}|{market}"
    suffix = "|reduceOnly" if intraday_exit else ""
    raw = f"{owner}|{day}|{symbol}{suffix}".encode()
    return "ft-" + hashlib.sha256(raw).hexdigest()[:32]


def attempt_id(book, row, previous):
    """Reserve a second ID only for closing a confirmed same-day Demo linear entry."""
    market = book.get("market", "spot")
    args = book["keyId"], row["date"], row["symbol"], market
    if previous is None:
        return link_id(*args)
    require(book.get("network") == "demo" and market == "linear"
            and previous.get("orderLinkId") == link_id(*args)
            and previous.get("fill_date") == row["date"]
            and previous.get("status") in ("Filled", "PartiallyFilledCanceled", "Cancelled")
            and previous.get("reduceOnly") is False and row.get("reduceOnly") is True
            and (previous.get("side"), row.get("side")) in (("Buy", "Sell"), ("Sell", "Buy"))
            and row.get("reason") in ("stop_loss", "trend_exit", "liquidation_buffer"),
            "账本中的订单无效或重复。")
    filled = amount(previous.get("filled"))
    validate_fill(previous["status"], filled, amount(previous.get("qty")))
    require(amount(row.get("qty")) <= filled, "同日减仓数量超出实际开仓成交量。")
    return link_id(*args, intraday_exit=True)


def load_book(path, network, allocation=None, *, private=False, market="spot", leverage=None):
    validate_network(network)
    market = storage_market(market)
    perpetual = market != "spot"
    book = None
    if path.exists():
        book = json.loads(path.read_text(encoding="utf-8"))
        require(isinstance(book, dict) and book.get("network") == network
                and book.get("market", "spot") == market
                and isinstance(book.get("orders"), list) and book.get("version") == 1
                and re.fullmatch("[a-f0-9]{64}", str(book.get("keyId"))), "交易账本无效或与当前市场、网络不符。")
        if perpetual:
            require(type(book.get("leverage")) is int and 1 <= book["leverage"] <= 3
                    and (leverage is None or book["leverage"] == leverage),
                    "杠杆无效或与交易账本不一致。")
        if allocation is not None:
            require(amount(book.get("allocation")) == allocation, "策略分配金额与现有账本不一致。")
        seen, previous = set(), {}
        for row in book["orders"]:
            require(isinstance(row, dict) and row.get("status") in FINAL | {"Pending"}
                    and row.get("side") in ("Buy", "Sell")
                    and re.fullmatch(r"[A-Z0-9]{1,32}USDT", str(row.get("symbol")))
                    and row.get("date") and row.get("orderLinkId") not in seen
                    and (type(row.get("reduceOnly")) is bool if perpetual else "reduceOnly" not in row),
                    "账本中的订单无效或重复。")
            require(date.fromisoformat(row["date"]).isoformat() == row["date"], "账本日期无效。")
            key = row["date"], row["symbol"]
            require(row.get("orderLinkId") == attempt_id(book, row, previous.get(key)),
                    "账本中的订单无效或重复。")
            amount(row.get("price"))
            requested = amount(row.get("qty"))
            if row["status"] != "Pending":
                filled = amount(row.get("filled"), zero=True)
                validate_fill(row["status"], filled, requested)
            seen.add(row["orderLinkId"])
            previous[key] = row
        if "manual_closes" in book:
            from scripts.perp_closes import confirmed_rows
            confirmed_rows(book)
    else:
        require(allocation is not None, "当前网络没有可同步的交易账本。")
    if private:
        key = gateway(network, "identity").get("keyId")
        require(isinstance(key, str) and re.fullmatch("[a-f0-9]{64}", key), "交易密钥指纹无效。")
        require(book is None or key == book["keyId"], "交易密钥已变更，请核对原账户和账本。")
    else:
        key = None
    if book is None:
        book = dict(version=1, network=network, keyId=key, allocation=format(allocation, "f"),
                    orders=[], last_cycle=None)
        if perpetual:
            require(type(leverage) is int and 1 <= leverage <= 3, "杠杆须为 1 至 3 的整数。")
            book.update(market=market, leverage=leverage)
    return book


def credentials_for(book, row):
    fields = dict(keyId=book["keyId"], symbol=row["symbol"], side=row["side"])
    if book.get("market", "spot") != "spot":
        fields.update(market=book["market"], reduceOnly=row["reduceOnly"])
    return fields


def check_funds(book, row):
    quota = gateway(book["network"], "quota", **credentials_for(book, row))
    require(quota.get("symbol") == row["symbol"] and quota.get("side") == row["side"],
            "Bybit 返回的现货余额与查询条件不符。")
    if row["side"] == "Buy":
        available = amount(quota.get("spotMaxTradeAmount"), zero=True)
        require(available >= amount(row["price"]) * amount(row["qty"]), "可用自有 USDT 不足。")
    else:
        for field in ("borrowAmount", "spotBorrow"):
            require(amount(quota.get(field), zero=True) == 0, "账户存在借款，已阻止卖出。")
        available = amount(quota.get("walletBalance"), zero=True) - amount(quota.get("locked"), zero=True)
        require(available >= amount(row["qty"]), "未冻结的基础币余额不足。")


def validate_fill(status, qty, requested):
    require(qty <= requested and (status == "Filled") == (qty == requested)
            and (status not in ("Rejected", "Deactivated") or not qty)
            and (status != "PartiallyFilledCanceled" or qty > 0), "交易所成交数量、金额或状态不一致。")


def settle(book, row):
    result = gateway(book["network"], "status", orderLinkId=row["orderLinkId"], **credentials_for(book, row))
    if (not result and book["network"] == "demo"
            and (datetime.now(timezone.utc).date() - date.fromisoformat(row["date"])).days >= 7):
        raise AwaitingFill("Demo 模拟盘仅保留最近 7 天的订单记录。该订单仍待确认，请核对历史成交和账户持仓。")
    if not result or result.get("orderStatus") not in FINAL:
        raise AwaitingFill("订单尚未确认。")
    status = result["orderStatus"]
    perpetual = book.get("market", "spot") != "spot"
    correct_product = (result.get("reduceOnly") is row["reduceOnly"]
                       and str(result.get("positionIdx")) == "0" if perpetual
                       else str(result.get("isLeverage")) == "0")
    require(result.get("orderLinkId") == row["orderLinkId"] and result.get("symbol") == row["symbol"]
            and result.get("side") == row["side"] and result.get("orderType") == "Limit"
            and result.get("timeInForce") == "IOC" and correct_product
            and result.get("orderId") and row.get("orderId", result["orderId"]) == result["orderId"]
            and amount(result.get("price")) == amount(row["price"])
            and amount(result.get("qty")) == amount(row["qty"]), "订单查询结果与账本不符。")
    qty = amount(result.get("cumExecQty"), zero=True)
    value = amount(result.get("cumExecValue"), zero=True)
    requested = amount(row["qty"])
    validate_fill(status, qty, requested)
    require((qty > 0) == (value > 0), "交易所成交数量、金额或状态不一致。")
    fill = {"status": status, "orderId": result["orderId"], "filled": str(result["cumExecQty"])}
    if qty:
        limit_value = qty * amount(row["price"])
        tolerance = amount(row["quote_step"])
        require(value <= limit_value + tolerance if row["side"] == "Buy" else value >= limit_value - tolerance,
                "成交价超出订单限价。")
        fees = result.get("cumFeeDetail")
        base = row["symbol"][:-4]
        if perpetual and not fees and result.get("cumExecFee") is not None:
            fees = {"USDT": result["cumExecFee"]}
        require(isinstance(fees, dict) and set(fees) <= ({"USDT"} if perpetual else {base, "USDT"})
                and (fees or result.get("cumExecFee") in ("0", "0.0")),
                "手续费币种缺失或不受支持，请先对账。")
        base_fee = amount(fees.get(base, "0"), zero=True)
        quote_fee = amount(fees.get("USDT", "0"), zero=True)
        require(base_fee < qty and quote_fee < value, "手续费与成交数据不符。")
        stamp = result.get("updatedTime")
        require(isinstance(stamp, str) and re.fullmatch("[0-9]{13}", stamp), "缺少结算时间。")
        day = datetime.fromtimestamp(int(stamp) / 1000, timezone.utc).date().isoformat()
        require(day >= row["date"], "结算日期与下单日期不符。")
        fill.update(value=result["cumExecValue"], base_fee=format(base_fee, "f"),
                    quote_fee=format(quote_fee, "f"), fill_date=day)
        if perpetual:
            fill["fill_time_ms"] = int(stamp)
    row.update(fill)


def sync_command(book):
    flag = " --market linear" if book.get("market", "spot") != "spot" else ""
    return f"auto{flag} --sync {book['network']}"


def sync(path, book, *, after_ack=False):
    validate_network(book.get("network"))
    for row in book["orders"]:
        if row["status"] != "Pending":
            continue
        try:
            # An accepted IOC order may briefly be missing or New. Retry reads only.
            for delay in ([0, 0.5, 1, 2] if after_ack else [0]):
                if delay:
                    time.sleep(delay)
                try:
                    settle(book, row)
                    break
                except AwaitingFill:
                    if not after_ack or delay == 2:
                        raise
        except (ValueError, OSError, subprocess.SubprocessError) as exc:
            raise ValueError(f"{row['orderLinkId']} 尚未确认，请勿重复提交。"
                             f"请运行 python friestrader.py {sync_command(book)} 对账。{error_text(exc)}") from None
        save(path, book)
        role = {"Filled": "success", "Rejected": "error"}.get(row["status"], "warning")
        print(f"{paint(row['symbol'], 'symbol')} {paint(_STATUS_TEXT[row['status']], role)} "
              f"| {paint('成交数量', 'secondary')} {highlight(str(row['filled']), 'quantity')} | {row['orderLinkId']}")


def submit(path, book, row):
    """The caller holds the run lock and has checked current settings, prices and funds."""
    network = validate_network(book.get("network"))
    prior = [r for r in book["orders"] if r["date"] == row["date"] and r["symbol"] == row["symbol"]]
    require(all(prev["status"] in FINAL and prev["orderLinkId"] != row["orderLinkId"]
                for prev in book["orders"]) and len(prior) <= 1
            and row["orderLinkId"] == attempt_id(book, row, prior[0] if prior else None),
            "存在待确认订单或重复下单请求，已阻止重复提交。")
    row["status"] = "Pending"
    book["orders"].append(row)
    save(path, book)
    try:
        ack = gateway(network, "create", **credentials_for(book, row), orderLinkId=row["orderLinkId"],
                      price=row["price"], qty=row["qty"], confirm="SUBMIT_" + network.upper())
        require(ack.get("orderId") and ack.get("orderLinkId") == row["orderLinkId"], "订单回执无效。")
    except Refused:
        row.update(status="Rejected", filled="0")
        save(path, book)
        raise
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        raise ValueError(f"{row['orderLinkId']} 提交结果未知，请勿重试。"
                         f"请运行 python friestrader.py {sync_command(book)} 对账。{error_text(exc)}") from None
    row["orderId"] = ack["orderId"]
    save(path, book)
    sync(path, book, after_ack=True)


def portfolio(book, today):
    """Reconstruct the strategy allocation only. Never import unrelated wallet positions."""
    cash = amount(book["allocation"])
    holdings, basis = {}, {}
    daily = weekly = Decimal(0)
    for row in book["orders"]:
        require(row["status"] in FINAL, "订单尚未确认，请运行 python friestrader.py auto --sync " + book["network"])
        qty = amount(row["filled"], zero=True)
        if not qty:
            continue
        symbol = row["symbol"]
        day = date.fromisoformat(row["fill_date"])
        require(day <= today, "账本中的成交日期晚于今天。")
        base_fee = amount(row["base_fee"], zero=True)
        quote_fee = amount(row["quote_fee"], zero=True)
        value = amount(row["value"])
        if row["side"] == "Buy":
            require(symbol not in holdings and qty > base_fee, "买入记录与策略持仓不符。")
            cash -= value + quote_fee
            basis[symbol] = value + quote_fee
            holdings[symbol] = dict(quantity=qty - base_fee, average_cost=(value + quote_fee) / (qty - base_fee),
                                    entry_date=day.isoformat(), fired=[])
        else:
            pos = holdings.get(symbol)
            require(pos and pos["quantity"] >= qty + base_fee, "卖出数量超过策略持仓。")
            cash += value - quote_fee
            # Use the exact remaining acquisition cost on a full exit, including
            # the final fractions of fees from any earlier partial sales.
            cost = (basis[symbol] if qty + base_fee == pos["quantity"]
                    else basis[symbol] * (qty + base_fee) / pos["quantity"])
            basis[symbol] -= cost
            realized = value - quote_fee - cost
            if day == today:
                daily += realized
            if day.isocalendar()[:2] == today.isocalendar()[:2]:
                weekly += realized
            pos["quantity"] -= qty + base_fee
            # A partially filled tier consumes that trigger once. Never oversell on restart.
            pos["fired"].extend(row["tiers"])
            if pos["quantity"] < amount(row["base_step"]):
                # The remaining sub-step dust stays at the exchange, outside this book.
                del holdings[symbol]
        require(cash >= 0, "策略可用资金已耗尽，请核对账本。")
    return cash, holdings, daily, weekly
