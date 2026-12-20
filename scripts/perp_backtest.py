"""Linear USDT perpetual replay. No account, order or network access."""
from datetime import date, timedelta
import math
import re

from scripts.markets import category, normalize_market
from scripts.perp_strategy import MARGIN_FRACTION, WARMUP, signal


# A simplified isolated-margin stress test, not an exchange risk-tier lookup.
MAINTENANCE = 0.005
DAY_MS = 86_400_000
EPOCH = date(1970, 1, 1)


def validate_controls(rules, market=None):
    try:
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


def _inputs(symbols, bars, first, last, funding):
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
        for i in range(max(0, offset - WARMUP), final + 1):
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

    def fill(self, day, symbol, reference, reason, *, direction=None, margin=None):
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

    def liquidate(self, day, today, at_open):
        for symbol, pos in list(self.positions.items()):
            sign = pos["sign"]
            # Solve margin + signed P&L = maintenance * current notional.
            threshold = (sign * pos["entry"] - pos["margin"] / pos["quantity"]) / (sign - MAINTENANCE)
            observed = today[symbol]["open" if at_open else "low" if sign > 0 else "high"]
            if sign * (observed - threshold) <= 0:
                self.fill(day, symbol, observed if at_open else threshold, "liquidation")


def replay(rules, bars, first, last, initial, fee, slip, leverage, funding, *, market=None):
    validate_controls(rules, market)
    symbols = sorted(rules["universe"]["symbols"])
    offsets = _inputs(symbols, bars, first, last, funding)
    sizing, limits = rules["position_sizing"], rules["loss_limits"]
    fraction = min(MARGIN_FRACTION, sizing["max_position_pct_of_account"])
    book = _Book(initial, fee, slip, leverage)
    weekly_start = peak = initial
    rows = []
    for i in range((last - first).days + 1):
        current = first + timedelta(days=i)
        day = current.isoformat()
        daily_start = book.wallet
        if current.weekday() == 0:
            weekly_start = daily_start
        indices = {s: offsets[s] + i for s in symbols}
        today = {s: bars[s][j] for s, j in indices.items()}
        opening = {s: row["open"] for s, row in today.items()}
        if not i:
            baseline = {s: initial / len(symbols) / opening[s] for s in symbols}
        # At 00:00 UTC only carried positions participate. The day's opening
        # price is also the settlement proxy for subsequent intraday events.
        events = _events(symbols, funding or {}, current)
        for event in events:
            if event[0] == 0:
                book.settle(day, event, opening)
        prior_count = len(book.trades)
        book.liquidate(day, today, at_open=True)
        signals = {s: signal(bars[s][max(0, j-WARMUP):j]) for s, j in indices.items()}
        for symbol, pos in list(book.positions.items()):
            move = pos["sign"] * (opening[symbol] - pos["entry"]) / pos["entry"]
            if move <= -rules["stop_loss"]["hard_stop_pct"]:
                book.fill(day, symbol, opening[symbol], "stop_loss")
            elif signals[symbol] != pos["direction"]:
                book.fill(day, symbol, opening[symbol], "trend_exit")
        halted = (daily_start - book.wallet >= initial * limits["daily_loss_limit_pct_of_account"]
                  or weekly_start - book.wallet >= initial * limits["weekly_loss_limit_pct_of_account"])
        if not halted and len(book.trades) == prior_count:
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

        # Daily OHLC does not reveal the order of intraday extrema. Assume
        # maintenance breaches occur before all non-midnight settlements.
        book.liquidate(day, today, at_open=False)
        for event in events:
            if event[0] > 0:
                book.settle(day, event, opening)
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
    return {"metrics": metrics, "trades": book.trades, "equity": rows,
            "positions": book.positions, "funding": book.funding}
