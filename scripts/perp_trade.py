"""One-way USDT perpetuals. Position checks and Demo leverage sync never submit orders."""
from concurrent.futures import ThreadPoolExecutor, wait
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import shutil
import subprocess
import sys
import time

from scripts import auto_trade, live_ledger as ledger, markets, perp_closes, perp_funding, us_close
from scripts.live_ledger import amount, require
from scripts.market_data import InsufficientHistory, MissingMarketData, load_bars, load_recent_windows
from scripts.networks import validate_network
from scripts.perp_strategy import (DAILY_HISTORY, DEFAULT_RISK, INTRADAY_HISTORY, MARGIN_FRACTION, WARMUP,
                                   analyze, blended_score, signal, stop_fraction)
from scripts.terminal import (action_label, display_width, error_text, highlight, network_label,
                              pad_cell, paint, signed_value)


FEE_RESERVE = Decimal("0.002")
MAX_ABS_FUNDING = Decimal("0.003")
MAX_BASIS = Decimal("0.02")
LIQUIDATION_BUFFER = Decimal("0.10")
_RESERVED_EXIT = "已为减仓预留当日笔数或金额"


def dec(n):
    return Decimal(str(n))


def portfolio(book, today):
    """Reconstruct confirmed strategy fills and settled USDT funding. Wallet includes posted collateral."""
    funding, daily, weekly = perp_funding.totals(book, today)
    wallet = amount(book["allocation"]) + funding
    held = {}
    for row in perp_closes.confirmed_rows(book):
        require(row["status"] in ledger.FINAL, "订单尚未确认，请运行 python friestrader.py " + ledger.sync_command(book))
        qty = amount(row.get("filled"), zero=True)
        if not qty:
            continue
        day = date.fromisoformat(row["fill_date"])
        symbol, value = row["symbol"], amount(row.get("value"))
        require(day <= today and day.isoformat() >= row["date"], "成交日期无效。")
        require(amount(row.get("base_fee"), zero=True) == 0, "合约手续费须以 USDT 计收。")
        pnl = -amount(row.get("quote_fee"), zero=True)
        direction = "long" if row["side"] == "Buy" else "short"
        if row["reduceOnly"]:
            pos = held.get(symbol)
            require(pos and pos["side"] != direction and qty <= pos["quantity"],
                    "减仓方向或数量与策略持仓不符。")
            pnl += (1 if pos["side"] == "long" else -1) * (value - pos["average_cost"] * qty)
            pos["quantity"] -= qty
            if not pos["quantity"]:
                del held[symbol]
        else:
            require(symbol not in held, "账本中同一合约重复开仓。")
            held[symbol] = dict(side=direction, quantity=qty, average_cost=value / qty, entry_date=day.isoformat())
        wallet += pnl
        if day == today:
            daily += pnl
        if day.isocalendar()[:2] == today.isocalendar()[:2]:
            weekly += pnl
    return wallet, held, daily, weekly


def snapshots(market, symbols, today, *, network="mainnet", held=None, enhanced=False,
              as_of=None, filters=None, factors=None):
    validate_network(network)
    as_of = as_of or datetime.combine(today, datetime.min.time(), tzinfo=timezone.utc)
    require(as_of.date() == today and as_of.utcoffset() == timedelta(0), "行情日期或时区不符")
    first = today - timedelta(days=DAILY_HISTORY if enhanced else WARMUP)
    last = today - timedelta(days=1)
    required = today - timedelta(days=WARMUP)

    def fetch(symbol):
        try:
            options = {"required_from": required.isoformat()} if enhanced else {}
            series = load_bars([symbol], first.isoformat(), last.isoformat(),
                               market=market, network=network, **options)[symbol]
            require(len(series) >= WARMUP and series[-1]["date"] == last.isoformat(),
                    f"{symbol} 需要 {WARMUP} 根完整的 UTC 日线。")
            if enhanced:
                # A failed intraday request can veto entries, never a daily trend or risk exit.
                try:
                    windows = load_recent_windows(symbol, as_of, INTRADAY_HISTORY, network=network)
                except (ValueError, OSError):
                    windows = None
                analysis = analyze(series, *(windows or ()), filters=filters, factors=factors)
                analysis["as_of"] = as_of.isoformat(timespec="seconds")
                if windows is None:
                    analysis.update(entry=False, reason="小时线不可用，暂停开仓")
            data = markets.quote(market, symbol, network=network, allow_empty_book=True)
        except (InsufficientHistory, MissingMarketData) as exc:
            if held is None or symbol in held:
                raise
            return symbol, None, str(exc)
        tick = data["ticker"]
        snap = dict(instrument=data["instrument"], ticker=tick, direction=signal(series),
                    mark=amount(tick.get("markPrice")), last_close=series[-1]["close"],
                    close_date=series[-1]["date"])
        if enhanced:
            snap["analysis"] = analysis
        return symbol, snap, None

    # Bound concurrent public requests, keep deterministic symbol order and serialize private operations.
    results = {}
    with ThreadPoolExecutor(max_workers=4) as pool:
        for symbol, snap, error in pool.map(fetch, sorted(symbols)):
            if snap is None:
                auto_trade.show_skipped("跳过未持仓合约", symbol, error)
            else:
                results[symbol] = snap
    require(results, "所有合约的完整日线数据均不足。")
    return results


def apply_research(data, report, rules, *, pending=False):
    """Only public US stock metadata can associate a validated report with a contract."""
    factors = rules.get("strategy", {}).get("factors")
    for snap in data.values():
        screen = us_close.screen(snap["instrument"], report, pending=pending)
        info = snap.get("analysis")
        if screen:
            snap["screen"] = screen
        if info:
            snap["stop"] = stop_fraction(info, rules["stop_loss"]["hard_stop_pct"], factors=factors)
            bias = screen["bias"] if screen and not screen["block"] else 0
            score = blended_score(info["score"], bias, factors=factors)
            # Preserve integer output while ranking before rounding.
            snap["score"] = int(dec(score).to_integral_value(rounding=ROUND_HALF_UP))
            snap["rank_strength"] = abs(score)


def _stop(snap, rules):
    hard = rules["stop_loss"]["hard_stop_pct"]
    return dec(min(hard, snap.get("stop", hard)))


def _opening_cap(book, today, rows, cfg):
    """Leave one equal-sized reduce-only attempt per entry within the existing hard limits."""
    sent = [r for r in book["orders"] if r["date"] == today.isoformat()] + rows
    reduced = {r["symbol"] for r in sent if r["reduceOnly"]} | perp_closes.closed_on(book, today)
    reserve = [r for r in sent if not r["reduceOnly"] and r["symbol"] not in reduced]
    if len(sent) + len(reserve) + 2 > cfg["max_orders_per_day"]:
        return Decimal(0)
    committed = sum(amount(r["price"]) * amount(r["qty"]) for r in sent + reserve)
    return max(Decimal(0), (cfg["max_daily_usdt"] - committed) / 2)


def read_position(book, symbol):
    try:
        current = ledger.gateway(book["network"], "position", market=book["market"], keyId=book["keyId"], symbol=symbol)
    except ledger.ReadUnavailable as exc:
        raise ledger.ReadUnavailable(f"{symbol} {exc}") from None
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        raise ValueError(f"{symbol} 仓位检查失败，{error_text(exc)}") from None
    require(current.get("symbol") == symbol, f"{symbol} 返回合约代码不匹配。")
    require(current.get("positionIdx") == 0, f"{symbol} 需要单向持仓模式。")
    require(current.get("positionStatus") == "Normal", f"{symbol} 仓位状态异常。")
    require(current.get("openOrders") is False, f"{symbol} 有挂单或无法确认挂单状态。")
    return current


def position_details(book, symbol, held, *, current=None):
    if current is None:
        current = read_position(book, symbol)
    pos = held.get(symbol)
    expected = ("Buy" if pos["side"] == "long" else "Sell") if pos else ""
    size = amount(current.get("size"), zero=True)
    if current.get("side") != expected or size != (pos["quantity"] if pos else 0):
        message = f"{symbol} 持仓方向或数量与账本不符。"
        if pos and not size and current.get("side") == "" and book["network"] == "demo" and book["market"] == "linear":
            message += ("交易所已空仓。若已手动全平，请运行 "
                        "python friestrader.py auto --market linear --sync demo 核对成交。")
        raise ValueError(message)
    liquidation = None
    if pos:
        # Exchange average prices can be rounded. Reject a replaced or adjusted position.
        require(abs(amount(current.get("avgPrice")) - pos["average_cost"]) <= pos["average_cost"] * dec("0.00001"),
                f"{symbol} 开仓均价与账本不一致。")
        if current.get("liqPrice"):
            liquidation = amount(current["liqPrice"], zero=True)
    return amount(current.get("leverage")), liquidation


def check_position(book, symbol, held):
    actual, liquidation = position_details(book, symbol, held)
    if actual != book["leverage"]:
        hint = ("空仓时可单独运行 python friestrader.py auto --market linear --sync-leverage demo"
                if book["network"] == "demo" and symbol not in held else "请核对账户杠杆与策略配置")
        raise ValueError(f"{symbol} 杠杆不符，账户 {actual:f} 倍，配置 {book['leverage']} 倍。{hint}。")
    return liquidation


def exit_reason(pos, snap, hard_stop):
    sign = 1 if pos["side"] == "long" else -1
    mark, entry = snap["mark"], pos["average_cost"]
    liq = snap.get("liquidation")
    if liq and sign * (mark - liq) <= LIQUIDATION_BUFFER * mark:
        return "liquidation_buffer"
    if sign * (mark - entry) <= -hard_stop * entry:
        return "stop_loss"
    if pos["side"] != snap["direction"]:
        return "trend_exit"
    return None


def execution_price(tick, side, cfg, *, opening):
    require(tick.get("bid1Price") and tick.get("ask1Price"), "No two-sided order book. Cannot submit an IOC.")
    bid, ask = amount(tick.get("bid1Price")), amount(tick.get("ask1Price"))
    require(bid <= ask and (ask - bid) * 10000 <= bid * cfg["max_spread_bps"],
            "Crossed or excessive bid/ask spread.")
    price = ask if side == "Buy" else bid
    if opening:
        index, mark = amount(tick.get("indexPrice")), amount(tick.get("markPrice"))
        require(max(abs(mark - index), abs(price - index)) <= MAX_BASIS * index,
                "Mark or order price diverges from index by more than 2%.")
        try:
            rate = Decimal(tick.get("fundingRate") or "NaN")
        except (InvalidOperation, TypeError):
            raise ValueError("Missing funding rate.") from None
        require(rate.is_finite() and abs(rate) <= MAX_ABS_FUNDING, "Missing or excessive absolute funding rate.")
    return price


def prepare(symbol, snap, pos, reason, budget, cfg, book, today):
    item = markets.validate_instrument(cfg["market"], symbol, snap["instrument"])
    lot, prices, lev = (item.get(k) for k in ("lotSizeFilter", "priceFilter", "leverageFilter"))
    require(all(isinstance(obj, dict) for obj in (lot, prices, lev)), "Missing contract trading filters.")
    minimum = amount(lev.get("minLeverage"))
    require(minimum <= cfg["leverage"] <= amount(lev.get("maxLeverage"))
            and (cfg["leverage"] - minimum) % amount(lev.get("leverageStep")) == 0,
            "Leverage outside contract limits.")
    buy = pos["side"] == "short" if pos else snap["direction"] == "long"
    side = "Buy" if buy else "Sell"
    price = execution_price(snap["ticker"], side, cfg, opening=not pos)
    require(amount(prices.get("minPrice")) <= price <= amount(prices.get("maxPrice"))
            and price % amount(prices.get("tickSize")) == 0, "Invalid limit price or tick.")
    step = amount(lot.get("qtyStep"))
    cap = min(budget / price, amount(lot.get("maxOrderQty")))
    if pos:
        cap = min(cap, pos["quantity"])
    qty = (cap // step) * step
    require(qty > 0 and qty >= amount(lot.get("minOrderQty"))
            and (pos or price * qty >= amount(lot.get("minNotionalValue"))),
            "Below contract minimum after rounding down. Order not enlarged.")
    day = today.isoformat()
    return dict(symbol=symbol, price=format(price, "f"), qty=format(qty, "f"), side=side,
                reduceOnly=bool(pos), date=day, reason=reason, quote_step="0.00000001",
                orderLinkId=ledger.link_id(book["keyId"], day, symbol, cfg["market"]))


def _signal_strength(snap):
    """Use the absolute combined score before display rounding when available."""
    return snap.get("rank_strength", abs(snap.get("score", 0)))


def plan(book, account, data, rules, cfg, today, *, repeat=False, funding_ok=True):
    """Build order intents from closed daily signals and executable quotes. No side effects."""
    wallet, held, daily, weekly = account
    sizing, limits = rules["position_sizing"], rules["loss_limits"]
    allocation = amount(book["allocation"])
    leverage = cfg["leverage"]
    equity, margin = wallet, Decimal(0)
    strategy = rules.get("strategy", {})
    enhanced = strategy.get("mode") == "enhanced"
    exits = {}
    for symbol, pos in held.items():
        snap = data[symbol]
        signed = pos["quantity"] * (1 if pos["side"] == "long" else -1)
        equity += signed * (snap["mark"] - pos["average_cost"])
        margin += pos["quantity"] * pos["average_cost"] / leverage
        why = exit_reason(pos, snap, _stop(snap, rules))
        if why:
            exits[symbol] = why
    free = min(wallet, equity) - margin - equity * dec(sizing["min_cash_buffer_pct"])
    target = equity * min(dec(MARGIN_FRACTION), dec(sizing["max_position_pct_of_account"])) * leverage
    halted = (daily <= -allocation * dec(limits["daily_loss_limit_pct_of_account"])
              or weekly <= -allocation * dec(limits["weekly_loss_limit_pct_of_account"]))
    manual_exits = perp_closes.closed_on(book, today)
    rows, notes = [], {}

    def priority(symbol):
        snap = data[symbol]
        if enhanced:
            rank = _signal_strength(snap)
        else:
            rank = snap.get("screen", {}).get("bias", 0) * (1 if snap["direction"] == "long" else -1)
        return (symbol not in exits, -rank if symbol not in held else 0, symbol)

    for symbol in sorted(data, key=priority):
        snap = data[symbol]
        pos = held.get(symbol)
        if not snap["ticker"].get("bid1Price") or not snap["ticker"].get("ask1Price"):
            notes[symbol] = "No two-sided order book. Cannot submit an IOC."
            continue
        if pos and symbol not in exits:
            notes[symbol] = "hold"
            continue
        if not pos:
            if symbol in manual_exits:
                notes[symbol] = "今日已手动平仓，暂停重新开仓"
                continue
            if exits or halted or snap["direction"] == "flat":
                notes[symbol] = "exit cycle" if exits else "loss limit" if halted else "flat"
                continue
            if not funding_ok:
                notes[symbol] = "funding sync failed"
                continue
            if enhanced and not snap.get("analysis", {}).get("entry"):
                notes[symbol] = snap.get("analysis", {}).get("reason", "缺少增强信号")
                continue
            if snap.get("screen", {}).get("block"):
                notes[symbol] = snap["screen"]["block"]
                continue
            if len(held) + len(rows) >= sizing["max_concurrent_positions"] or free <= 0 or target <= 0:
                notes[symbol] = "position or cash limit"
                continue
        budget = cfg["max_order_usdt"]
        if not pos:
            budget = min(budget, target, free / (Decimal(1) / leverage + FEE_RESERVE))
            if enhanced:
                risk = dec(strategy.get("risk_fraction", DEFAULT_RISK))
                budget = min(budget, equity * risk / _stop(snap, rules),
                             _opening_cap(book, today, rows, cfg))
                if budget <= 0:
                    notes[symbol] = _RESERVED_EXIT
                    continue
        elif enhanced:
            sent = [r for r in book["orders"] if r["date"] == today.isoformat()] + rows
            used = sum(amount(r["price"]) * amount(r["qty"]) for r in sent)
            budget = min(budget, cfg["max_daily_usdt"] - used)
            if budget <= 0:
                notes[symbol] = "Order or daily USDT limit exceeded."
                continue
        try:
            row = prepare(symbol, snap, pos, exits.get(symbol, "trend"), budget, cfg, book, today)
            value = auto_trade.check_limits(book, row, cfg, free, rows, repeat=repeat)
        except ValueError as exc:
            notes[symbol] = str(exc)
            continue
        if not pos:
            free -= value / leverage + value * FEE_RESERVE
        rows.append(row)
        notes[symbol] = row["reason"]
    return rows, notes


# Keep the original plan notes in the research JSON and translate only when rendering.
_NOTES = {
    "trend": "顺势开仓",
    "trend_exit": "趋势结束，平仓",
    "liquidation_buffer": "接近强平价，减仓",
    "hold": "继续持仓",
    "flat": "暂不开仓",
    "exit cycle": "本轮只减仓",
    "loss limit": "触发亏损上限，暂停开仓",
    "position or cash limit": "持仓已达上限或可用资金不足",
    "funding sync failed": "资金费同步失败，暂停开仓",
    "No two-sided order book. Cannot submit an IOC.": "买卖盘不全，跳过",
    "Crossed or excessive bid/ask spread.": "买卖价倒挂或价差过大",
    "Mark or order price diverges from index by more than 2%.": "标记价或订单价偏离指数价超过 2%",
    "Missing funding rate.": "缺少资金费率",
    "Missing or excessive absolute funding rate.": "资金费率缺失或绝对值超限",
    "Missing contract trading filters.": "缺少合约交易规则",
    "Leverage outside contract limits.": "杠杆超出合约限制",
    "Invalid limit price or tick.": "限价或价格步长无效",
    "Below contract minimum after rounding down. Order not enlarged.": "向下取整后低于最低下单要求，跳过",
}


def note_text(note):
    return _NOTES[note] if note in _NOTES else auto_trade.reason_text(note)


def _score(value):
    return signed_value(f"{value:+d}", value)


def _regime_cell(regime):
    role = {"上涨趋势": "success", "下跌趋势": "error", "极端波动": "error"}.get(regime, "warning")
    return f"  {paint(regime, role)}"


def _score_cells(analysis, score, report_cells):
    adx = f"{analysis['adx']:.1f}" if analysis["adx"] is not None else "—"
    return (f"  {paint('综合')} {pad_cell(_score(score), 4, right=True)}",
            f"{paint('技术')} {pad_cell(_score(analysis['score']), 4, right=True)}",
            *report_cells,
            f"{paint('ADX', 'info')} {pad_cell(highlight(adx, 'price'), 5, right=True)}")


_RISK_COLORS = {"低": "success", "中": "warning", "中高": "elevated", "高": "error"}


def _screen_cells(research):
    if not research:
        return (), ""
    block = research["block"]
    bias = highlight("—") if block else _score(research["bias"])
    risk = research.get("risk")
    level = paint(risk, _RISK_COLORS[risk]) if risk in _RISK_COLORS else highlight("—")
    # The red event rating already explains this block. Keep the underlying reason intact.
    duplicate = risk == "高" and block == us_close.STOCK_HIGH_RISK
    note = "" if duplicate else paint(block, "info" if research.get("pending") else "error")
    return (f"{paint('倾向')} {pad_cell(bias, 4, right=True)}",
            f"{paint('事件风险')} {pad_cell(level, 4)}"), note


def _display_order(data):
    """Group only the printed signals. Keep order intents and snapshots untouched."""
    sections = {"crypto-perp": [], "tradfi-perp": [], None: []}
    for symbol, snap in data.items():
        product = markets.perpetual_class(snap.get("instrument", {}))
        sections[product].append(symbol)

    for product, title in (("crypto-perp", "加密永续"), ("tradfi-perp", "美股及商品永续")):
        symbols = sections[product]
        symbols.sort(key=lambda symbol: (-_signal_strength(data[symbol]), symbol))
        for index, symbol in enumerate(symbols):
            yield symbol, f"{title} · {len(symbols)} 个合约" if index == 0 else None

    # Partial snapshots without instrument metadata cannot be assigned a market.
    unknown = sections[None]
    for index, symbol in enumerate(unknown):
        yield symbol, "未分类" if index == 0 and len(unknown) < len(data) else None


def _signal_groups(data, notes, rules):
    """Each row contains aligned cells followed by optional explanatory text."""
    # Retain all quoted digits, including trailing zeroes, when lining up decimal points.
    marks = {symbol: str(snap["mark"]) for symbol, snap in data.items()}
    fractions = {symbol: len(text) - len(text.partition(".")[0]) for symbol, text in marks.items()}
    places = max(fractions.values(), default=0)
    mark_width = max((len(text) - fractions[s] for s, text in marks.items()), default=0) + places
    stops = {}
    for symbol, snap in data.items():
        if notes[symbol] in ("hold", "trend"):
            stop = _stop(snap, rules) if rules is not None else snap.get("stop")
            if stop is not None:
                stops[symbol] = f"{stop:.2%}"
    stop_width = max(map(len, stops.values()), default=0)
    for symbol, heading in _display_order(data):
        snap = data[symbol]
        analysis, research = snap.get("analysis"), snap.get("screen")
        detail = note_text(notes[symbol]).removeprefix(symbol + " ")
        # When a filter prevented entry, keep the exact reason on its own line only.
        if ((research and research["block"] and detail == research["block"])
                or (analysis and not analysis["entry"] and detail == analysis["reason"])):
            detail = _NOTES["flat"]
        elif detail == _RESERVED_EXIT:
            detail = paint(detail, "warning")
        mark = highlight(marks[symbol], "price") + " " * (places - fractions[symbol])
        primary = (paint(symbol, "symbol"), f"{paint('信号')} {action_label(snap['direction'])}",
                   f"{paint('标记价', 'secondary')} {pad_cell(mark, mark_width, right=True)}")
        if symbol in stops:
            stop = pad_cell(highlight(stops[symbol], "risk"), stop_width, right=True)
            group = [((*primary, detail, f"{paint('止损', 'info')} {stop}"), ())]
        else:
            group = [(primary, (detail,))]
        report_cells, report_note = _screen_cells(research)
        if analysis:
            reason = analysis["reason"]
            volume_issue = analysis.get("volume_issue")
            details = (reason, volume_issue if volume_issue != reason else "", report_note)
            group.append(((_regime_cell(analysis["regime"]),), details))
            group.append((_score_cells(analysis, snap["score"], report_cells), ()))
        elif report_cells:
            # Legacy signals have no technical scores or dynamic stop.
            bias, risk = report_cells
            group.append(((f"  {bias}", risk), (report_note,)))
        yield heading, group


def _show_signals(groups):
    # Size each column once for the whole cycle, independently of ANSI colouring.
    fields = [cells for _, group in groups for cells, _ in group]
    if not fields:
        return
    name_width = max(display_width(cells[0]) for cells in fields)
    columns = shutil.get_terminal_size().columns if sys.stdout.isatty() else None
    # Span the aligned fields, excluding free-form notes and the terminal's last cell.
    span = name_width + max(sum(3 + display_width(cell) for cell in cells[1:]) for cells in fields)
    if columns:
        span = min(span, max(1, columns - 1))
    divider = highlight("─" * span, "neutral")
    for index, (heading, group) in enumerate(groups):
        if heading:
            remaining = span - display_width(heading) - 1
            rule = " " + highlight("─" * remaining, "neutral") if remaining > 0 else ""
            print(paint(heading, "heading") + rule)
        elif index:
            print(divider)
        for cells, notes in group:
            line = pad_cell(cells[0], name_width)
            for cell in (*cells[1:], *notes):
                if not cell:
                    continue
                if columns and display_width(line) + 3 + display_width(cell) > columns:
                    print(line.rstrip())
                    line = "    " + cell
                else:
                    line += " | " + cell
            print(line.rstrip())


def show(data, rows, notes, *, rules=None):
    _show_signals(list(_signal_groups(data, notes, rules)))
    if not rows:
        print(paint("没有符合条件的订单。", "info"))
        return
    values = [amount(row["price"]) * amount(row["qty"]) for row in rows]
    symbol_width = max(len(row["symbol"]) for row in rows)
    widths = (max(len(row["qty"]) for row in rows), max(len(row["price"]) for row in rows),
              max(len(f"{value:f} USDT") for value in values))
    for row, value in zip(rows, values):
        buy = row["side"] == "Buy"
        action = ("平空" if buy else "平多") if row["reduceOnly"] else ("开多" if buy else "开空")
        symbol = pad_cell(paint(row["symbol"], "symbol"), symbol_width)
        print(f"  {symbol} {action_label(row['side'], action)} "
              f"{auto_trade.order_values(row, value, widths=widths)}", flush=True)


def sync_funding(path, book):
    if any(amount(row["filled"], zero=True) for row in book["orders"]):
        perp_funding.refresh(book, auto_trade.utcnow())
        ledger.save(path, book)


def check_active(state, cfg, rules, load_rules, network, today):
    require(cfg["enabled"] and cfg["network"] == network, "linear.auto 未启用下单或网络不匹配。")
    require(not (state.parent / "AUTO_STOP").exists(), "检测到 AUTO_STOP，已禁止下单。")
    # The same contract has different order IDs in the unified and legacy ledgers.
    # Check under the run lock before private access and again before each submission.
    require(cfg["market"] == "linear", "永续合约下单请使用 --market linear。")
    for other in ("crypto-perp", "stock-perp"):
        path = state.parent / other / f"auto-{network}.json"
        try:
            path.lstat()
        except FileNotFoundError:
            continue
        raise ValueError(f"发现冲突的永续账本 {path}，已阻止下单。"
                         f"切换前请运行 python friestrader.py auto --market linear --sync {network} 对账，并核对持仓。")
    require(auto_trade.settings(state, cfg["market"]) == cfg
            and load_rules(state / "risk_rules.json") == rules, "配置已变更，已停止本轮交易。")
    auto_trade.check_day(today)


def review_positions(state, cfg, rules, load_rules, network, *, apply):
    """Review the complete allowlist before writing any Demo setting. Never consume a daily cycle."""
    require(network == cfg["network"] and (not apply or network == "demo"),
            "网络不匹配，杠杆同步仅限 Demo 模拟盘。")
    require(cfg["market"] == rules["execution"]["market"] == "linear"
            and set(cfg["symbols"]) <= set(rules["universe"]["symbols"]), "请核对永续市场和自动交易白名单。")
    today = auto_trade.utcnow().date()
    if apply:
        check_active(state, cfg, rules, load_rules, network, today)
    target = cfg["leverage"]
    book = ledger.load_book(state / f"auto-{network}.json", network, cfg["allocation_usdt"], private=True,
                            market="linear", leverage=target)
    held = portfolio(book, today)[1]
    require(set(held) <= set(cfg["symbols"]), "白名单遗漏账本持仓，请先核对。")
    print(network_label(f"[{network}]"), paint("杠杆同步" if apply else "只读仓位检查", "heading"),
          f"| 目标 {target} 倍 | 不下单", flush=True)
    changes = {}
    for symbol in sorted(cfg["symbols"]):
        actual, _ = position_details(book, symbol, held)
        if actual != target:
            require(symbol not in held, f"{symbol} 已持仓，账户 {actual:f} 倍，配置 {target} 倍，禁止自动调整。")
            changes[symbol] = actual
        print(paint(symbol, "symbol"), "| 持仓" if symbol in held else "| 空仓",
              "| 无挂单 |", highlight(f"{actual:f} 倍", "leverage"),
              paint("杠杆不符", "warning") if actual != target else paint("一致", "success"), flush=True)
    if not apply and changes:
        raise ValueError(f"{len(changes)} 个合约杠杆与配置不符，本次未修改。")
    for symbol, actual in changes.items():
        check_active(state, cfg, rules, load_rules, network, today)
        try:
            result = ledger.gateway(network, "setLeverage", market="linear", keyId=book["keyId"],
                                    symbol=symbol, leverage=target, confirm="SYNC_DEMO_LEVERAGE")
            require(result.get("symbol") == symbol and amount(result.get("leverage")) == target
                    and type(result.get("changed")) is bool, "未确认目标杠杆")
        except (ValueError, OSError, subprocess.SubprocessError) as exc:
            raise ValueError(f"{symbol} 杠杆同步中止，{error_text(exc)}。请先用 --check-positions demo 复查。") from None
        print(paint(symbol, "symbol"), paint("已核对", "success"), f"| {actual:f} → {target} 倍", flush=True)
    print(paint("检查通过", "success"), f"| {len(cfg['symbols'])} 个合约杠杆均为 {target} 倍 | 未下单")


def cycle(state, cfg, rules, load_rules, network, *, repeat=False, defer=False, pending=None):
    """Return a pending report only before any order is planned or submitted."""
    require(not repeat or network == "demo", "轮询仅支持 --submit demo。")
    market, symbols = cfg["market"], cfg["symbols"]
    private = network is not None
    today = auto_trade.utcnow().date()
    if pending is not None:
        auto_trade.check_day(pending[0])
    day = today.isoformat()
    if private:
        check_active(state, cfg, rules, load_rules, network, today)
    require(market == rules["execution"]["market"] and set(symbols) <= set(rules["universe"]["symbols"]),
            "自动交易市场和合约白名单须与 linear.risk_rules 中的市场及自选相符。")
    network = validate_network(cfg["network"])
    path = state / f"auto-{network}.json"
    funding_error = None
    book = ledger.load_book(path, network, cfg["allocation_usdt"], private=private,
                            market=market, leverage=cfg["leverage"])
    auto_trade.show_cycle_header(network, day, private, markets.normalize_market(market), cfg["leverage"])
    if private:
        ledger.sync(path, book)
        auto_trade.check_day(today)
        # A manual close must be proved before refreshing its funding window or planning new entries.
        reconciled = perp_closes.reconcile(path, book)
        try:
            if not reconciled:
                sync_funding(path, book)
        except (ValueError, OSError, subprocess.SubprocessError) as exc:
            # Funding history downtime must not prevent a risk-reducing exit.
            print(f"{paint('警告', 'warning')} 资金费同步失败（{error_text(exc)}），本轮仅允许减仓。")
            funding_error = exc
        auto_trade.check_day(today)
        if not funding_error:
            print(paint("账本同步完成", "info"), "| 未决订单、持仓和资金费已核对" if network == "demo"
                  else "| 未决订单和资金费已核对", flush=True)
        if not auto_trade.ready_for_cycle(book, today, repeat=repeat):
            return
    account = portfolio(book, today)
    held = account[1]
    require(set(held) <= set(symbols), "无法从白名单移除仍有持仓的合约。")
    enhanced = rules.get("strategy", {}).get("mode") == "enhanced"
    report_job = pending[1] if pending else us_close.start(state.parent, today)

    def slow_report():
        # Normally disk cache validation takes milliseconds. Hand genuinely slow
        # research back to the runner so it can release the shared account lock.
        return defer and not report_job.done() and not wait([report_job], timeout=0.2).done

    def quotes():
        auto_trade.check_day(today)
        start = time.monotonic()
        options = (dict(enhanced=True, as_of=auto_trade.utcnow(), filters=rules["strategy"].get("filters"),
                        factors=rules["strategy"].get("factors")) if enhanced else {})
        current = snapshots(market, symbols, today, network=network, held=held, **options)
        if private:
            for symbol in current:
                current[symbol]["liquidation"] = check_position(book, symbol, held)
        return start, current

    # Never put a triggered exit behind a long research task. If waiting was
    # necessary, fetch fresh quotes instead of restarting their expiry clock.
    report_pending = False
    if held:
        started, data = quotes()
        apply_research(data, None, rules)
        reducing = any(exit_reason(pos, data[s], _stop(data[s], rules)) for s, pos in held.items())
        if not (reducing or repeat or report_job.done()):
            if slow_report():
                return today, report_job
            report_job.result()
            started, data = quotes()
        report_pending = not report_job.done()
        report = None if report_pending else report_job.result()
    else:
        if slow_report():
            return today, report_job
        report = report_job.result()
        started, data = quotes()
    apply_research(data, report, rules, pending=report_pending)
    rows, notes = plan(book, account, data, rules, cfg, today, repeat=repeat, funding_ok=funding_error is None)
    require(funding_error is None or all(row["reduceOnly"] for row in rows), "资金费同步失败，禁止开仓。")
    for symbol, pos in held.items():
        if exit_reason(pos, data[symbol], _stop(data[symbol], rules)):
            exit_qty = sum(amount(row["qty"]) for row in rows if row["symbol"] == symbol)
            if exit_qty < pos["quantity"]:
                print(f"{paint('警告', 'warning')} {paint(symbol, 'symbol')} 无法全部平仓，"
                      f"至少还会持有 {highlight(str(pos['quantity'] - exit_qty), 'quantity')}，请手动核对持仓。")
    show(data, rows, notes, rules=rules)
    if not private:
        print(paint("仅预览，", "info") + "未访问私人账户，也未下单。")
        return
    if not rows and isinstance(funding_error, ledger.ReadUnavailable):
        raise funding_error
    require(rows or not funding_error, "资金费同步失败，请检查账户流水后重试。")
    for row in rows:
        symbol, side = row["symbol"], row["side"]
        value = amount(row["price"]) * amount(row["qty"])
        if not row["reduceOnly"]:
            funds = ledger.gateway(network, "margin", market=market, keyId=book["keyId"], symbol=symbol)
            require(amount(funds.get("availableUsd"), zero=True) >= value / cfg["leverage"] + value * FEE_RESERVE,
                    "预留手续费后，交易所可用保证金不足。")
        current = markets.ticker(market, symbol, network=network)
        price = amount(row["price"])
        try:
            latest = execution_price(current, side, cfg, opening=not row["reduceOnly"])
        except ValueError as exc:
            raise ValueError(f"{symbol} {note_text(str(exc))}，已停止后续下单。") from None
        if (latest > price if side == "Buy" else latest < price):
            print(f"{paint(symbol, 'symbol')} {paint('跳过', 'warning')} | 最新报价超出 IOC 限价。")
            continue
        if time.monotonic() - started >= 60:
            raise auto_trade.ExpiredCycle("报价已过期，已停止后续下单。")
        require(abs(latest - price) * 10000 <= price * cfg["max_spread_bps"],
                "报价变化过大，已停止后续下单。")
        check_active(state, cfg, rules, load_rules, network, today)
        book["last_cycle"] = day
        ledger.submit(path, book, row)
        auto_trade.check_day(today)
        remaining = portfolio(book, today)[1]
        if row["reduceOnly"] and symbol in remaining:
            print(f"{paint('警告', 'warning')} {paint(symbol, 'symbol')} 仍有未平仓数量 "
                  f"{highlight(str(remaining[symbol]['quantity']), 'quantity')}，请立即在 Bybit 核对持仓。")
    if book["last_cycle"] != day:
        check_active(state, cfg, rules, load_rules, network, today)
        book["last_cycle"] = day
        ledger.save(path, book)
