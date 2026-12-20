"""Linear USDT perpetual replay. No account, order or network access."""
from datetime import date, timedelta
import math
import re

from scripts import market_data
from scripts.markets import category, normalize_market
from scripts.perp_strategy import (DAILY_HISTORY, DEFAULT_RISK, INTRADAY_HISTORY, MARGIN_FRACTION,
                                   WARMUP, analyze, signal, stop_fraction, target_notional,
                                   validate_factors, validate_filters)


# A simplified isolated-margin stress test, not an exchange risk-tier lookup.
MAINTENANCE = 0.005
DAY_MS = 86_400_000
HOUR_MS = DAY_MS // 24
EPOCH = date(1970, 1, 1)
DEFAULT_LIMITS = {"max_order_usdt": 100, "max_daily_usdt": 200, "max_orders_per_day": 4}


def validate_controls(rules, market=None):
    try:
        strategy = rules.get("strategy", {})
        if not isinstance(strategy, dict) or strategy.get("mode", "legacy") not in ("legacy", "enhanced"):
            raise ValueError("永续 strategy.mode 须为 legacy 或 enhanced")
        if set(strategy) - {"mode", "risk_fraction", "filters", "factors"}:
            raise ValueError("永续 strategy 仅支持 mode、risk_fraction、filters 和 factors")
        if "factors" in strategy and strategy["factors"] is None:
            raise ValueError("strategy.factors 须为对象")
        validate_factors(strategy.get("factors"))
        validate_filters(strategy.get("filters"))
        risk = strategy.get("risk_fraction", DEFAULT_RISK)
        if type(risk) not in (int, float) or not 0 < risk <= 1:
            raise ValueError("永续 strategy.risk_fraction 须大于 0 且不超过 1")
        execution = rules.get("execution", {})
        configured = normalize_market(execution.get("market", market))
        if (category(configured) != "linear"
                or (market is not None and configured != normalize_market(market))
                or execution.get("category", "linear") != "linear"
                or execution.get("quote_coin", "USDT") != "USDT"):
            raise ValueError("永续市场与 USDT 风控配置不符，请检查 --market")
        symbols = rules["universe"]["symbols"]
        sizing, limits = rules["position_sizing"], rules["loss_limits"]
        n = sizing["max_concurrent_positions"]
        fractions = (sizing["max_position_pct_of_account"], sizing["min_cash_buffer_pct"],
                     limits["daily_loss_limit_pct_of_account"], limits["weekly_loss_limit_pct_of_account"],
                     rules["stop_loss"]["hard_stop_pct"])
        if (not isinstance(symbols, list) or not symbols
                or not all(isinstance(s, str) and re.fullmatch(r"[A-Z0-9]+USDT", s) for s in symbols)
                or len(set(symbols)) != len(symbols) or type(n) is not int or n <= 0
                or any(type(f) not in (int, float) or not 0 <= f <= 1 for f in fractions)
                or fractions[-1] <= 0):
            raise ValueError("永续合约代码或风控参数无效")
    except (AttributeError, KeyError, TypeError) as exc:
        raise ValueError("缺少永续合约风控参数") from exc


def replay_limits(cfg):
    """Persist only the three numeric limits used in the simulated account."""
    if cfg is None:
        return DEFAULT_LIMITS.copy()
    if (not isinstance(cfg, dict) or any(type(cfg.get(k)) not in (int, float)
            or not math.isfinite(cfg[k]) or cfg[k] <= 0 for k in DEFAULT_LIMITS)
            or cfg["max_order_usdt"] > cfg["max_daily_usdt"]
            or int(cfg["max_orders_per_day"]) != cfg["max_orders_per_day"]):
        raise ValueError("回测单笔、每日金额或订单笔数上限无效")
    return {k: cfg[k] for k in DEFAULT_LIMITS}


def _inputs(symbols, bars, first, last, funding, warmup):
    """Require one candle per test day. Pre-listing history can be shorter."""
    offsets = {}
    for symbol in symbols:
        series = bars.get(symbol)
        if not series:
            raise ValueError(f"{symbol} 缺少日线")
        offset = (first - date.fromisoformat(series[0]["date"])).days
        final = offset + (last - first).days
        if offset < 0 or final >= len(series):
            raise ValueError(f"{symbol} 回测日期内的日线不完整")
        for i in range(max(0, offset - warmup), final + 1):
            bar = series[i]
            if (bar["date"] != (first + timedelta(days=i-offset)).isoformat()
                    or any(not math.isfinite(bar[k]) or bar[k] <= 0 for k in ("open", "close", "low", "high"))
                    or not bar["low"] <= min(bar["open"], bar["close"]) <= max(bar["open"], bar["close"]) <= bar["high"]):
                raise ValueError(f"{symbol} 日线无效或不连续")
        offsets[symbol] = offset
        if funding is not None and symbol not in funding:
            raise ValueError(f"{symbol} 缺少历史资金费率")
    return offsets


def _events(symbols, funding, current):
    midnight = (current - EPOCH).days * DAY_MS
    events = []
    for symbol in symbols:
        seen = set()
        for timestamp, rate in funding.get(symbol, {}).get(current.isoformat(), []):
            if (type(timestamp) is not int or not midnight <= timestamp < midnight + DAY_MS
                    or timestamp in seen or type(rate) not in (int, float) or not math.isfinite(rate)):
                raise ValueError(f"{symbol} 资金费结算记录无效或重复")
            seen.add(timestamp)
            events.append((timestamp - midnight, symbol, timestamp, rate))
    return sorted(events)


def _pnl(pos, price):
    return pos["sign"] * pos["quantity"] * (price - pos["entry"])


class _Book:
    """Wallet includes posted collateral. Only fees, funding and closed P&L change it."""
    def __init__(self, initial, fee, slip, leverage):
        self.wallet = initial
        self.fee, self.slip, self.leverage = fee, slip, leverage
        self.positions, self.trades, self.funding = {}, [], []
        self.hour = None

    def mark(self, prices):
        unrealized = math.fsum(_pnl(p, prices[s]) for s, p in self.positions.items())
        margin = math.fsum(p["margin"] for p in self.positions.values())
        exposure = math.fsum(p["quantity"] * prices[s] for s, p in self.positions.items())
        return {"cash": self.wallet - margin, "wallet": self.wallet, "margin": margin,
                "equity": self.wallet + unrealized, "unrealized_pnl": unrealized, "exposure": exposure}

    def settle(self, day, event, prices):
        _, symbol, timestamp, rate = event
        pos = self.positions.get(symbol)
        signed_qty = pos["sign"] * pos["quantity"] if pos else 0.0
        payment = -signed_qty * prices[symbol] * rate
        if pos:
            self.wallet += payment
            pos["funding_pnl"] += payment
        self.funding.append({"date": day, "timestamp_ms": timestamp, "symbol": symbol,
                             "rate": rate, "price_proxy": prices[symbol],
                             "signed_quantity": signed_qty, "funding_pnl": payment})

    def fill(self, day, symbol, reference, reason, *, direction=None, margin=None, close_cap=None):
        opening = direction is not None
        sign = (1 if direction == "long" else -1) if opening else -self.positions[symbol]["sign"]
        price = reference * (1 + sign * self.slip)
        if opening:
            qty = margin * self.leverage / price
            pos = {"sign": sign, "direction": direction, "quantity": qty, "entry": price,
                   "entry_date": day, "margin": margin, "funding_pnl": 0.0}
            self.positions[symbol] = pos
        else:
            pos = self.positions.pop(symbol)
            qty = pos["quantity"]
            # A bounded reduce-only order can leave a remainder. Allocate
            # collateral, entry fees and accrued funding to the closed slice.
            if close_cap is not None and qty * price > close_cap * (1 + 1e-12):
                share = close_cap / (qty * price)
                remainder = pos.copy()
                for key in ("quantity", "margin", "entry_fee", "funding_pnl"):
                    pos[key] *= share
                    remainder[key] -= pos[key]
                qty = pos["quantity"]
                self.positions[symbol] = remainder
        value = qty * price
        fee = value * self.fee
        pnl = realized = credit = 0.0
        if opening:
            pos["entry_fee"] = fee
        else:
            pnl = _pnl(pos, price)
            # In a gap, an isolated close can consume at most its collateral.
            credit = max(0.0, fee - pnl - pos["margin"])
            realized = pnl + credit - fee - pos["entry_fee"] + pos["funding_pnl"]
        self.wallet += pnl + credit - fee
        self.trades.append({
            "date": day, "symbol": symbol, "action": "open" if opening else "close",
            "direction": pos["direction"], "side": "buy" if sign > 0 else "sell",
            "reason": reason, "price": price, "quantity": qty, "notional": value,
            "margin": pos["margin"], "fee": fee, "slippage_cost": abs(price - reference) * qty,
            "price_pnl": pnl, "funding_pnl": pos["funding_pnl"], "loss_cap_credit": credit,
            "realized_pnl": realized,
        })
        if self.hour is not None:
            self.trades[-1]["hour_utc"] = self.hour

    def liquidate(self, day, today, at_open):
        for symbol, pos in list(self.positions.items()):
            sign = pos["sign"]
            # Solve margin + signed P&L = maintenance * current notional.
            threshold = (sign * pos["entry"] - pos["margin"] / pos["quantity"]) / (sign - MAINTENANCE)
            observed = today[symbol]["open" if at_open else "low" if sign > 0 else "high"]
            if sign * (observed - threshold) <= 0:
                self.fill(day, symbol, observed if at_open else threshold, "liquidation")


class _DayBudget:
    """Entry and exit orders share UTC day limits. Forced liquidation is external."""
    def __init__(self, cfg):
        self.cfg = cfg
        self.count = self.used = 0
        self.attempted_exits = set()
        self.partial = self.blocked = 0

    def entry_cap(self):
        # No entries on an exit cycle. Reserve one order of equal value per entry.
        if (self.count + 1) * 2 > self.cfg["max_orders_per_day"]:
            return 0
        available = self.cfg["max_daily_usdt"] / 2 - self.used
        return min(self.cfg["max_order_usdt"], max(0.0, available))

    def record(self, trade):
        self.used += trade["notional"]
        self.count += 1

    def exit(self, book, day, symbol, price, reason):
        if symbol in self.attempted_exits:
            return
        self.attempted_exits.add(symbol)
        remaining = self.cfg["max_daily_usdt"] - self.used
        cap = min(self.cfg["max_order_usdt"], remaining)
        if self.count >= self.cfg["max_orders_per_day"] or cap <= 1e-12:
            self.blocked += 1
            return
        book.fill(day, symbol, price, reason, close_cap=cap)
        self.record(book.trades[-1])
        if symbol in book.positions:
            self.partial += 1


def _enhanced_entries(book, day, opening, analyses, stops, budget, sizing, risk):
    marked = book.mark(opening)
    equity = marked["equity"]
    free = min(book.wallet, equity) - marked["margin"] - equity * sizing["min_cash_buffer_pct"]
    cost_per_unit = 1 / book.leverage + max(book.fee, 0.002)
    for symbol in sorted(analyses, key=lambda s: (-abs(analyses[s]["score"]), s)):
        info = analyses[symbol]
        if symbol in book.positions or not info["entry"]:
            continue
        if len(book.positions) >= sizing["max_concurrent_positions"]:
            break
        target = target_notional(equity, book.leverage, sizing["max_position_pct_of_account"],
                                 stops[symbol], risk)
        notional = min(target, budget.entry_cap(), free / cost_per_unit)
        if notional <= 1e-12:
            break
        book.fill(day, symbol, opening[symbol], "trend", direction=info["direction"],
                  margin=notional / book.leverage)
        budget.record(book.trades[-1])
        free -= notional * cost_per_unit


def _day_hours(symbol, series, current, bar):
    start_ms = (current - EPOCH).days * DAY_MS
    offset = (start_ms - series[0]["time_ms"]) // HOUR_MS
    rows = series[offset:offset+24]
    if (offset < 0 or len(rows) != 24
            or any(r["time_ms"] != start_ms + i * HOUR_MS for i, r in enumerate(rows))):
        raise ValueError(f"{symbol} {current} 小时线缺失或不连续")
    # Don't combine daily signals and stress tests from different price series.
    values = (rows[0]["open"], max(r["high"] for r in rows), min(r["low"] for r in rows), rows[-1]["close"])
    if not all(math.isclose(bar[k], value, rel_tol=1e-8)
               for k, value in zip(("open", "high", "low", "close"), values)):
        raise ValueError(f"{symbol} {current} 小时线与日线价格不一致")
    return rows


def _hourly_exits(book, current, today, hourly, budget, stops, events):
    """Sample stops at hourly opens, allowing gaps and same-day reduces only."""
    day = current.isoformat()
    candles = {s: _day_hours(s, hourly[s], current, bar) for s, bar in today.items()}
    for hour in range(24):
        book.hour = hour
        rows = {s: series[hour] for s, series in candles.items()}
        prices = {s: row["open"] for s, row in rows.items()}
        # Midnight settlements and opening orders have already run.
        if hour:
            for event in events:
                if event[0] == hour * HOUR_MS:
                    book.settle(day, event, prices)
            book.liquidate(day, rows, at_open=True)
            for symbol, pos in sorted(book.positions.items()):
                move = pos["sign"] * (prices[symbol] - pos["entry"]) / pos["entry"]
                if move <= -stops[symbol]:
                    budget.exit(book, day, symbol, prices[symbol], "stop_loss")
        book.liquidate(day, rows, at_open=False)
        for event in events:
            if hour * HOUR_MS < event[0] < (hour + 1) * HOUR_MS:
                book.settle(day, event, prices)


def replay(rules, bars, first, last, initial, fee, slip, leverage, funding, *,
           market=None, hourly=None, limits_cfg=None, intraday_stops=False):
    validate_controls(rules, market)
    symbols = sorted(rules["universe"]["symbols"])
    strategy = rules.get("strategy", {})
    enhanced = strategy.get("mode") == "enhanced"
    factors = strategy.get("factors")
    if intraday_stops and not enhanced:
        raise ValueError("小时止损检查仅支持增强永续策略")
    if enhanced and (not isinstance(hourly, dict) or any(not hourly.get(s) for s in symbols)):
        raise ValueError("增强回测需要每个合约的 UTC 小时线")
    caps = replay_limits(limits_cfg) if enhanced else None
    warmup = DAILY_HISTORY if enhanced else WARMUP
    offsets = _inputs(symbols, bars, first, last, funding, warmup)
    sizing, limits = rules["position_sizing"], rules["loss_limits"]
    fraction = min(MARGIN_FRACTION, sizing["max_position_pct_of_account"])
    book = _Book(initial, fee, slip, leverage)
    weekly_start = peak = initial
    rows, diagnostics = [], []
    blocked = partial = 0
    for i in range((last - first).days + 1):
        current = first + timedelta(days=i)
        day = current.isoformat()
        if intraday_stops:
            book.hour = 0
        daily_start = book.wallet
        if current.weekday() == 0:
            weekly_start = daily_start
        indices = {s: offsets[s] + i for s in symbols}
        today = {s: bars[s][j] for s, j in indices.items()}
        opening = {s: row["open"] for s, row in today.items()}
        if not i:
            baseline = {s: initial / len(symbols) / opening[s] for s in symbols}
        # At 00:00 UTC only carried positions participate.
        events = _events(symbols, funding or {}, current)
        for event in events:
            if event[0] == 0:
                book.settle(day, event, opening)
        prior_count = len(book.trades)
        book.liquidate(day, today, at_open=True)
        history = {s: bars[s][max(0, j-warmup):j] for s, j in indices.items()}
        hard_stop = rules["stop_loss"]["hard_stop_pct"]
        if enhanced:
            budget = _DayBudget(caps)
            analyses = {s: analyze(history[s], *market_data.intraday_windows(hourly[s], day, INTRADAY_HISTORY),
                                   filters=strategy.get("filters"), factors=factors)
                        for s in symbols}
            signals = {s: a["direction"] for s, a in analyses.items()}
            stops = {s: stop_fraction(a, hard_stop, factors=factors) for s, a in analyses.items()}
            for s, info in analyses.items():
                diagnostics.append({"date": day, "symbol": s, "stop_fraction": stops[s],
                                    **{k: info["features"].get(k) for k in
                                       ("rsi14", "macd", "macd_signal", "macd_histogram", "bb_upper",
                                        "bb_middle", "bb_lower", "volume_ratio", "trend_4h", "momentum_1h")},
                                    **{k: info[k] for k in ("direction", "score", "entry", "regime",
                                                            "atr", "adx", "reason")}})
        else:
            signals = {s: signal(history[s]) for s in symbols}
            stops = dict.fromkeys(symbols, hard_stop)
        exiting = False
        for symbol, pos in sorted(book.positions.items()):
            move = pos["sign"] * (opening[symbol] - pos["entry"]) / pos["entry"]
            if move <= -stops[symbol]:
                reason = "stop_loss"
            elif signals[symbol] != pos["direction"]:
                reason = "trend_exit"
            else:
                continue
            exiting = True
            if enhanced:
                budget.exit(book, day, symbol, opening[symbol], reason)
            else:
                book.fill(day, symbol, opening[symbol], reason)
        halted = (daily_start - book.wallet >= initial * limits["daily_loss_limit_pct_of_account"]
                  or weekly_start - book.wallet >= initial * limits["weekly_loss_limit_pct_of_account"])
        can_enter = not (halted or exiting) and len(book.trades) == prior_count
        if can_enter and enhanced:
            _enhanced_entries(book, day, opening, analyses, stops, budget, sizing,
                              strategy.get("risk_fraction", DEFAULT_RISK))
        elif can_enter:
            marked = book.mark(opening)
            margin = marked["equity"] * fraction
            available = marked["cash"] - marked["equity"] * sizing["min_cash_buffer_pct"]
            required = margin * (1 + leverage * fee)
            for symbol in symbols:
                if (margin <= 0 or available < required
                        or len(book.positions) >= sizing["max_concurrent_positions"]):
                    break
                if symbol in book.positions or signals[symbol] == "flat":
                    continue
                book.fill(day, symbol, opening[symbol], "trend", direction=signals[symbol], margin=margin)
                available -= required

        if intraday_stops:
            _hourly_exits(book, current, today, hourly, budget, stops, events)
        else:
            # Daily OHLC does not reveal the order of intraday extrema.
            book.liquidate(day, today, at_open=False)
            for event in events:
                if event[0] > 0:
                    book.settle(day, event, opening)
        if enhanced:
            blocked += budget.blocked
            partial += budget.partial
        closing = {s: row["close"] for s, row in today.items()}
        mark = book.mark(closing)
        if not math.isfinite(mark["equity"]) or mark["equity"] <= 0:
            raise ValueError(f"{day} 账户权益无效或已耗尽，请检查资金费和行情")
        peak = max(peak, mark["equity"])
        rows.append({"date": day, **mark, "drawdown": mark["equity"] / peak - 1,
                     "benchmark": math.fsum(baseline[s] * closing[s] for s in symbols),
                     "entries_halted": halted})
    closes = [t for t in book.trades if t["action"] == "close"]
    metrics = {
        "long_entries": sum(t["direction"] == "long" and t["action"] == "open" for t in book.trades),
        "short_entries": sum(t["direction"] == "short" and t["action"] == "open" for t in book.trades),
        "liquidations": sum(t["reason"] == "liquidation" for t in closes),
        "loss_cap_credit": math.fsum(t["loss_cap_credit"] for t in closes),
        "realized_pnl": math.fsum(t["realized_pnl"] for t in closes),
        "unrealized_pnl": rows[-1]["unrealized_pnl"],
        "funding_pnl": math.fsum(e["funding_pnl"] for e in book.funding),
        "slippage_cost": math.fsum(t["slippage_cost"] for t in book.trades),
        "peak_margin": max(r["margin"] for r in rows),
        "final_margin": rows[-1]["margin"], "final_wallet": book.wallet,
    }
    result = {"metrics": metrics, "trades": book.trades, "equity": rows,
              "positions": book.positions, "funding": book.funding}
    if enhanced:
        result["signals"] = diagnostics
        metrics.update(blocked_exits=blocked, partial_exits=partial)
    return result
