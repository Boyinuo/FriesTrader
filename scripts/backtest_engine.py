"""Replay completed UTC daily bars and compute comparable close-to-close metrics."""
from datetime import date, timedelta
import math
from statistics import fmean, stdev

from scripts.markets import category, normalize_market
from scripts.strategy import decide, warmup_days


def _fill(order, day, opening, positions, fee_rate, slippage):
    """Apply one fill. A buy's USDT budget includes the fee; no borrowed cash."""
    symbol, side = order["symbol"], order["side"]
    if side == "buy":
        price = opening * (1 + slippage)
        notional = order["amount"] / (1 + fee_rate)
        fee = notional * fee_rate
        quantity = notional / price
        change = -order["amount"]
        realized = 0.0
        positions[symbol] = {
            "quantity": quantity, "average_cost": order["amount"] / quantity,
            "entry_date": day, "fired": [],
        }
    else:
        pos = positions[symbol]
        price = opening * (1 - slippage)
        quantity = order["quantity"]
        notional = price * quantity
        fee = notional * fee_rate
        change = notional - fee
        realized = change - pos["average_cost"] * quantity
        pos["quantity"] -= quantity
        pos["fired"].extend(order["tiers"])
        if pos["quantity"] <= 0:
            del positions[symbol]
    return change, {
        "date": day, "symbol": symbol, "side": side, "reason": order["reason"],
        "price": price, "quantity": quantity, "notional": notional, "fee": fee,
        "realized_pnl": realized, "tiers": order["tiers"],
    }


def _summary(equity, trades, initial_cash, open_count):
    prior = initial_cash
    returns = []
    for row in equity:
        returns.append((row["equity"] - prior) / prior)
        prior = row["equity"]
    ratio = prior / initial_cash
    try:
        annualized = ratio ** (365 / len(returns)) - 1
    except OverflowError:
        annualized = None
    sigma = stdev(returns) if len(returns) > 1 else 0
    sells = [t["realized_pnl"] for t in trades
             if t.get("action") == "close" or ("action" not in t and t["side"] == "sell")]
    wins = [p for p in sells if p > 0]
    losses = [-p for p in sells if p < 0]
    return {
        "start": equity[0]["date"], "end": equity[-1]["date"],
        "initial_cash": initial_cash, "final_equity": prior,
        "total_return": ratio - 1, "annualized_return": annualized,
        "max_drawdown": min(row["drawdown"] for row in equity),
        "sharpe": fmean(returns) * math.sqrt(365) / sigma if sigma > 1e-14 else None,
        "benchmark_return": equity[-1]["benchmark"] / initial_cash - 1,
        "trade_count": len(trades), "sell_count": len(sells),
        "win_rate": len(wins) / len(sells) if sells else None,
        "profit_loss_ratio": fmean(wins) / fmean(losses) if wins and losses else None,
        "fees": math.fsum(row["fee"] for row in trades), "open_positions": open_count,
    }


def simulate(rules, bars, start, end, initial_cash, fee_rate, slippage, *,
             market="spot", leverage=1, funding=None, hourly=None, limits_cfg=None,
             intraday_stops=False):
    """Replay an inclusive UTC range with the same decide() used by the live runner.

    Daily bars before start are warm-up only. On day T, only prior bars and T's
    open are visible to entry decisions. Optional hourly exits use the next
    observed open, never a hypothetical stop fill. Final holdings are marked.
    """
    first, last = date.fromisoformat(start), date.fromisoformat(end)
    if (last < first or first.isoformat() != start or last.isoformat() != end
            or any(type(x) not in (int, float) or not math.isfinite(x)
                   for x in (initial_cash, fee_rate, slippage))
            or initial_cash <= 0 or not 0 <= fee_rate < 1 or not 0 <= slippage < 1):
        raise ValueError("回测日期、初始资金、费率或滑点无效")
    if type(leverage) is not int or not 1 <= leverage <= 3:
        raise ValueError("杠杆须为 1 至 3 的整数")
    market = normalize_market(market)
    if category(market) == "linear":
        from scripts.perp_backtest import replay
        result = replay(rules, bars, first, last, initial_cash, fee_rate, slippage, leverage, funding,
                        market=market, hourly=hourly, limits_cfg=limits_cfg, intraday_stops=intraday_stops)
        stats = _summary(result["equity"], result["trades"], initial_cash, len(result["positions"]))
        stats["close_count"] = stats.pop("sell_count")
        result["summary"] = {**stats, "market": market, "leverage": leverage, **result.pop("metrics")}
        return result
    if leverage != 1:
        raise ValueError("现货回测只支持 --leverage 1")
    warmup = warmup_days(rules)
    symbols = rules["universe"]["symbols"]
    days = (last - first).days + 1
    offsets, history = {}, {}
    for symbol in symbols:
        series = bars.get(symbol)
        if not series:
            raise ValueError(f"{symbol} 缺少日线")
        offset = (first - date.fromisoformat(series[0]["date"])).days
        if offset < warmup or offset + days > len(series):
            raise ValueError(f"{symbol} 缺少日线，请补齐回测期和之前 {warmup} 天的预热数据")
        for i in range(-warmup, days):
            if series[offset + i]["date"] != (first + timedelta(days=i)).isoformat():
                raise ValueError(f"{symbol} 日线不连续")
        offsets[symbol] = offset
        history[symbol] = series[offset - warmup:offset]

    cash = peak = initial_cash
    equity, trades = [], []
    positions, benchmark = {}, {}
    weekly = 0.0
    for i in range(days):
        current = first + timedelta(days=i)
        day = current.isoformat()
        if current.weekday() == 0:
            weekly = 0.0
        today = {s: bars[s][offsets[s] + i] for s in symbols}
        opening = {s: today[s]["open"] for s in symbols}
        if i == 0:
            # Equal-weight buy and hold uses the same execution costs and dates.
            budget = initial_cash / len(symbols) / (1 + fee_rate)
            benchmark = {s: budget / (opening[s] * (1 + slippage)) for s in symbols}

        # One decision at the start of each UTC day; realized daily P&L starts
        # at zero. decide() never issues entries in the same cycle as exits.
        orders = decide(rules, history, positions, cash, opening, 0.0, weekly, initial_cash)
        for order in orders:
            change, fill = _fill(order, day, opening[order["symbol"]], positions, fee_rate, slippage)
            cash += change
            weekly += fill["realized_pnl"]
            trades.append(fill)

        value = cash + sum(pos["quantity"] * today[s]["close"] for s, pos in positions.items())
        baseline = sum(benchmark[s] * today[s]["close"] for s in symbols)
        peak = max(peak, value)
        equity.append({"date": day, "cash": cash, "equity": value, "drawdown": value / peak - 1,
                       "benchmark": baseline})
        for symbol in symbols:
            history[symbol].append(today[symbol])
    return {"summary": _summary(equity, trades, initial_cash, len(positions)),
            "equity": equity, "trades": trades}
