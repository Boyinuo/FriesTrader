"""Daily, long-only technical signals shared by historical replay and spot execution.

Callers supply completed, chronological UTC candles and separately observed execution
prices. Nothing in this module can read model output, balances or credentials.
"""
from datetime import date
import math
import re
from statistics import fmean, stdev


DEFAULT_TECHNICAL_POSITION = 0.06


def _number(value, name, *, low=None, high=None, positive=False):
    if (type(value) not in (float, int) or not math.isfinite(value)
            or (positive and value <= 0) or (low is not None and value < low)
            or (high is not None and value > high)):
        raise ValueError(f"策略参数 {name} 取值无效")
    return value


def _window(section, key):
    n = section[key]
    if type(n) is not int or n < 1:
        raise ValueError(f"策略参数 {key} 须为正整数")
    return n


def warmup_days(rules):
    """Validate active risk controls before requesting candles or handling funds."""
    try:
        universe = rules["universe"]
        symbols = universe["symbols"]
        if (not isinstance(symbols, list) or not symbols
                or not all(isinstance(s, str) and re.fullmatch(r"[A-Z0-9]+USDT", s) for s in symbols)
                or len(set(symbols)) != len(symbols)):
            raise ValueError("请填写不重复的 USDT 现货交易对")
        ext = rules["entry_extension"]
        if type(universe["trend_filter_enabled"]) is not bool or type(ext["enabled"]) is not bool:
            raise ValueError("趋势过滤和入场偏离开关须为布尔值")
        days = 364  # 52 full weeks, also covers 60-day momentum and 30-day volume.
        if universe["trend_filter_enabled"]:
            days = max(days, _window(universe, "trend_filter_lookback_trading_days"))
        if ext["enabled"]:
            days = max(days, _window(ext, "lookback_trading_days"))
        stop = rules["stop_loss"]
        if stop["mode"] == "fixed":
            _number(stop["hard_stop_pct"], "hard_stop_pct", positive=True, high=1)
        elif stop["mode"] == "volatility_scaled":
            days = max(days, _window(stop, "volatility_lookback_trading_days"))
            _number(stop["volatility_stdev_multiplier"], "volatility_stdev_multiplier", positive=True)
            _number(stop["min_stop_pct"], "min_stop_pct", positive=True, high=1)
            _number(stop["max_stop_pct"], "max_stop_pct", low=stop["min_stop_pct"], high=1)
            _number(stop["fallback_stop_pct"], "fallback_stop_pct", positive=True, high=1)
        else:
            raise ValueError("无法识别 stop_loss.mode 指定的止损方式")
        tiers = rules["take_profit"]["tiers"]
        if not isinstance(tiers, list):
            raise ValueError("止盈档位无效")
        seen = set()
        for tier in tiers:
            gain = _number(tier["gain_pct"], "gain_pct", positive=True)
            _number(tier["sell_fraction_of_position"], "sell_fraction_of_position", positive=True, high=1)
            if gain in seen:
                raise ValueError("止盈档位重复")
            seen.add(gain)
        sizing, signals = rules["position_sizing"], rules["signal_thresholds"]
        _window(sizing, "max_concurrent_positions")
        _number(sizing.get("technical_position_pct", DEFAULT_TECHNICAL_POSITION),
                "technical_position_pct", low=0, high=1)
        _number(sizing["max_position_pct_of_account"], "max_position_pct_of_account", low=0, high=1)
        _number(sizing["min_cash_buffer_pct"], "min_cash_buffer_pct", low=0, high=1)
        _number(universe["min_turnover_24h_usdt"], "min_turnover_24h_usdt", low=0)
        _number(signals["price_move_60d_pct"], "price_move_60d_pct", low=0)
        _number(signals["volume_spike_multiple"], "volume_spike_multiple", positive=True)
        _number(signals["pct_from_52wk_extreme"], "pct_from_52wk_extreme", low=0, high=1)
        _number(rules["entry_price_gap"]["max_pct"], "entry_price_gap.max_pct", low=0)
        if ext["enabled"]:
            _number(ext["max_extension_pct"], "max_extension_pct", low=0)
        for key in ("daily_loss_limit_pct_of_account", "weekly_loss_limit_pct_of_account"):
            _number(rules["loss_limits"][key], key, low=0, high=1)
        return days
    except (KeyError, TypeError, OverflowError) as exc:
        raise ValueError("日线策略配置缺失或无效") from exc


def _below_trend(universe, history):
    if not universe["trend_filter_enabled"]:
        return False
    n = universe["trend_filter_lookback_trading_days"]
    return len(history) >= n and history[-1]["close"] < fmean(b["close"] for b in history[-n:])


def _stop_fraction(stop, history):
    if stop["mode"] == "fixed":
        return stop["hard_stop_pct"]
    closes = [b["close"] for b in history[-stop["volatility_lookback_trading_days"]:]]
    if len(closes) < 10:
        return stop["fallback_stop_pct"]
    volatility = stdev((b - a) / a for a, b in zip(closes, closes[1:]))
    return max(stop["min_stop_pct"], min(stop["max_stop_pct"], volatility * stop["volatility_stdev_multiplier"]))


def _exit(rules, history, pos, price):
    cost = _number(pos["average_cost"], "average_cost", positive=True)
    qty = _number(pos["quantity"], "quantity", positive=True)
    entry = date.fromisoformat(pos["entry_date"]).isoformat()
    fired = pos["fired"]
    if not isinstance(fired, list):
        raise ValueError("已触发的止盈档位记录无效")
    for tier in fired:
        _number(tier, "fired", positive=True)
    reference = cost
    if fired:
        if (not history or history[0]["date"] > entry) and "high_water" not in pos:
            raise ValueError("移动止损需要开仓以来的最高价记录或已保存的 high_water")
        peak = _number(pos.get("high_water", cost), "high_water", positive=True)
        reference = max(peak, max((b["high"] for b in history if b["date"] >= entry), default=cost))
    if price < reference and (reference - price) / reference >= _stop_fraction(rules["stop_loss"], history):
        return {"quantity": qty, "reason": "trailing_stop" if fired else "stop_loss", "tiers": []}
    if _below_trend(rules["universe"], history):
        return {"quantity": qty, "reason": "trend_exit", "tiers": []}
    new_tiers = []
    remaining = qty
    for tier in sorted(rules["take_profit"]["tiers"], key=lambda t: t["gain_pct"]):
        gain = tier["gain_pct"]
        if gain not in fired and (price - cost) / cost >= gain:
            remaining *= 1 - tier["sell_fraction_of_position"]
            new_tiers.append(gain)
            if not remaining:
                break
    if new_tiers:
        return {"quantity": qty - remaining, "reason": "take_profit", "tiers": new_tiers}
    return None


def _entry_score(rules, history, price):
    universe, thresholds = rules["universe"], rules["signal_thresholds"]
    last = history[-1]
    if last["turnover"] < universe["min_turnover_24h_usdt"] or _below_trend(universe, history):
        return None
    close, prior = last["close"], history[-61]["close"]
    momentum = (close - prior) / prior
    if momentum <= 0 or (price - close) / close > rules["entry_price_gap"]["max_pct"]:
        return None
    ext = rules["entry_extension"]
    if ext["enabled"]:
        mean = fmean(b["close"] for b in history[-ext["lookback_trading_days"]:])
        if (price - mean) / mean > ext["max_extension_pct"]:
            return None
    avg_volume = fmean(b["volume"] for b in history[-31:-1])
    high = max(b["high"] for b in history[-364:])
    if (momentum >= thresholds["price_move_60d_pct"]
            or (avg_volume > 0 and last["volume"] / avg_volume >= thresholds["volume_spike_multiple"])
            or (high - close) / high <= thresholds["pct_from_52wk_extreme"]):
        return momentum
    return None


def decide(rules, bars, positions, cash, prices, daily_pnl, weekly_pnl, deposits):
    """Generate at most one unrounded instruction per pair, never mutate the portfolio."""
    needed = warmup_days(rules)
    symbols = rules["universe"]["symbols"]
    _number(cash, "cash", low=0)
    _number(deposits, "deposits", positive=True)
    _number(daily_pnl, "daily_pnl")
    _number(weekly_pnl, "weekly_pnl")
    if not set(positions).issubset(symbols):
        raise ValueError("持仓中有交易对不在自选列表内")
    for symbol in symbols:
        if symbol not in bars or symbol not in prices:
            raise ValueError(f"{symbol} 缺少行情数据")
        _number(prices[symbol], "price", positive=True)

    exits = []
    for symbol in sorted(positions):
        sell = _exit(rules, bars[symbol], positions[symbol], prices[symbol])
        if sell:
            exits.append({"symbol": symbol, "side": "sell", **sell})
    # Never rely on unsettled proceeds or guess the P&L of an outstanding sale.
    limits = rules["loss_limits"]
    if (exits or -daily_pnl / deposits >= limits["daily_loss_limit_pct_of_account"]
            or -weekly_pnl / deposits >= limits["weekly_loss_limit_pct_of_account"]):
        return exits

    sizing = rules["position_sizing"]
    slots = sizing["max_concurrent_positions"] - len(positions)
    value = cash + sum(p["quantity"] * prices[s] for s, p in positions.items())
    available = cash - value * sizing["min_cash_buffer_pct"]
    target = sizing.get("technical_position_pct", DEFAULT_TECHNICAL_POSITION)
    amount = math.floor(value * min(target, sizing["max_position_pct_of_account"]) * 100) / 100
    if slots <= 0 or amount <= 0 or amount > available:
        return []
    ranked = []
    for symbol in symbols:
        if symbol in positions or len(bars[symbol]) < needed:
            continue
        score = _entry_score(rules, bars[symbol], prices[symbol])
        if score is not None:
            ranked.append((-score, symbol))
    orders = []
    for _, symbol in sorted(ranked)[:slots]:
        if available < amount:
            break
        orders.append({"symbol": symbol, "side": "buy", "reason": "momentum",
                       "amount": amount, "tiers": []})
        available -= amount
    return orders
