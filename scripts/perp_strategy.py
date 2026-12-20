"""Linear perpetual signals. Callers supply chronological, completed UTC candles."""
from math import isfinite
from statistics import fmean, pstdev


FAST = 5
WARMUP = 20
MARGIN_FRACTION = 0.05
DEFAULT_RISK = 0.003
DAILY_HISTORY = 60
INTRADAY_HISTORY = 60
_PERIOD = 14
_DEFAULT_FILTERS = {"min_adx": 20, "min_volume_ratio": 0.8, "max_atr_pct": 0.08}
_TECHNICAL_WEIGHTS = dict(daily=25, trend_4h=20, momentum_1h=10, adx=15, volume=10, separation=10)
_DEFAULT_FACTORS = dict(adx_full_score=40, volume_ratio_full_score=1.5, separation_atr_full_score=2,
                        atr_stop_multiplier=2, min_stop_pct=0.01, report_weight_pct=30)


def signal(bars):
    """The fast mean and last close must agree on a side of the slow mean."""
    if len(bars) < WARMUP:
        return "flat"
    closes = [bar["close"] for bar in bars[-WARMUP:]]
    if any(type(x) not in (float, int) or not isfinite(x) or x <= 0 for x in closes):
        raise ValueError("日线收盘价须为有限正数")
    slow, fast = fmean(closes), fmean(closes[-FAST:])
    if min(fast, closes[-1]) > slow:
        return "long"
    if max(fast, closes[-1]) < slow:
        return "short"
    return "flat"


def _number(x):
    try:
        return type(x) in (float, int) and isfinite(x)
    except OverflowError:
        return False


def validate_filters(filters=None):
    """Return independent thresholds for the entry checks only."""
    if filters is None:
        return _DEFAULT_FILTERS.copy()
    if not isinstance(filters, dict) or filters.keys() - _DEFAULT_FILTERS.keys():
        raise ValueError("技术过滤参数仅支持 min_adx、min_volume_ratio、max_atr_pct")
    result = {**_DEFAULT_FILTERS, **filters}
    for key, value in result.items():
        if not _number(value):
            raise ValueError(f"技术过滤参数 {key} 须为有限数值")
    if not 0 <= result["min_adx"] <= 100:
        raise ValueError("min_adx 须介于 0 和 100 之间")
    if result["min_volume_ratio"] < 0:
        raise ValueError("min_volume_ratio 不能为负")
    if not 0 < result["max_atr_pct"] <= 1:
        raise ValueError("max_atr_pct 须大于 0 且不超过 1")
    return result


def validate_factors(factors=None):
    """Resolve partial overrides without sharing a mutable weights mapping."""
    if factors is None:
        factors = {}
    if not isinstance(factors, dict) or factors.keys() - _DEFAULT_FACTORS.keys() - {"weights"}:
        raise ValueError("请检查 strategy.factors 的参数名和格式")
    weights = factors.get("weights", {})
    if not isinstance(weights, dict) or weights.keys() - _TECHNICAL_WEIGHTS.keys():
        raise ValueError("请检查 strategy.factors.weights 的技术因子名称和格式")
    weights = {**_TECHNICAL_WEIGHTS, **weights}
    if not all(_number(w) and 0 <= w <= 100 for w in weights.values()) or not any(weights.values()):
        raise ValueError("strategy.factors.weights 各项须介于 0 和 100 之间，且不能全部为 0")
    result = {**_DEFAULT_FACTORS, **factors, "weights": weights}
    for key in _DEFAULT_FACTORS:
        if not _number(result[key]):
            raise ValueError(f"strategy.factors.{key} 须为有限数值")
    for key in ("volume_ratio_full_score", "separation_atr_full_score", "atr_stop_multiplier"):
        if result[key] <= 0:
            raise ValueError(f"strategy.factors.{key} 须大于 0")
    if not 0 < result["adx_full_score"] <= 100:
        raise ValueError("strategy.factors.adx_full_score 须大于 0 且不超过 100")
    if not 0 < result["min_stop_pct"] <= 1:
        raise ValueError("strategy.factors.min_stop_pct 须大于 0 且不超过 1")
    if not 0 <= result["report_weight_pct"] < 100:
        raise ValueError("strategy.factors.report_weight_pct 须大于等于 0 且小于 100")
    return result


def _ema(values, period):
    """Start at the first full simple average, aligned with index period - 1."""
    result = [fmean(values[:period])]
    alpha = 2 / (period + 1)
    for value in values[period:]:
        result.append(result[-1] + alpha * (value - result[-1]))
    return result


def _observations(closes):
    """Daily context for review only. Each series has its own warm-up."""
    rsi = line = trigger = histogram = upper = middle = lower = None
    if len(closes) > _PERIOD:
        changes = [b - a for a, b in zip(closes, closes[1:])]
        up = fmean(max(0, x) for x in changes[:_PERIOD])
        down = fmean(max(0, -x) for x in changes[:_PERIOD])
        for x in changes[_PERIOD:]:
            up += (max(0, x) - up) / _PERIOD
            down += (max(0, -x) - down) / _PERIOD
        rsi = 100 * up / (up + down) if up + down else 50.0
    if len(closes) >= 26:
        fast, slow = _ema(closes, 12), _ema(closes, 26)
        macd = [f - s for f, s in zip(fast[26-12:], slow)]
        line = macd[-1]
        if len(macd) >= 9:
            trigger = _ema(macd, 9)[-1]
            histogram = line - trigger
    if len(closes) >= 20:
        middle = fmean(closes[-20:])
        width = 2 * pstdev(closes[-20:])
        upper, lower = middle + width, middle - width
    return dict(rsi14=rsi, macd=line, macd_signal=trigger, macd_histogram=histogram,
                bb_upper=upper, bb_middle=middle, bb_lower=lower)


def _wilder(bars):
    """Seed ATR and directional movements with 14 changes, ADX with 14 DXs."""
    trs, plus, minus = [], [], []
    for prev, curr in zip(bars, bars[1:]):
        hi, lo = curr["high"], curr["low"]
        up, down = hi - prev["high"], prev["low"] - lo
        plus.append(up if up > max(0, down) else 0.0)
        minus.append(down if down > max(0, up) else 0.0)
        trs.append(max(hi, prev["close"]) - min(lo, prev["close"]))

    atr, pos, neg = (fmean(series[:_PERIOD]) for series in (trs, plus, minus))
    dx = []
    for i in range(_PERIOD - 1, len(trs)):
        if i >= _PERIOD:
            atr += (trs[i] - atr) / _PERIOD
            pos += (plus[i] - pos) / _PERIOD
            neg += (minus[i] - neg) / _PERIOD
        # The common ATR denominator in +DI and -DI cancels from DX.
        dx.append(100 * abs(pos - neg) / (pos + neg) if pos + neg else 0.0)
    adx = fmean(dx[:_PERIOD])
    for value in dx[_PERIOD:]:
        adx += (value - adx) / _PERIOD
    return atr, adx


def _closes(bars, size):
    subset = (bars or [])[-size:]
    if len(subset) != size or not all(_number(b.get("close")) and b["close"] > 0 for b in subset):
        return []
    return [b["close"] for b in subset]


def _volume_ratio(bars):
    latest = bars[-1].get("volume")
    history = [b.get("volume") for b in bars[-WARMUP-1:-1]]
    if latest is None:
        return None, "最新日线成交量数据缺失"
    if not _number(latest) or latest < 0:
        return None, "最新日线成交量数据无效"
    missing = history.count(None)
    if missing:
        return None, f"前 {WARMUP} 日中有 {missing} 天成交量数据缺失"
    invalid = sum(not _number(v) or v < 0 for v in history)
    if invalid:
        return None, f"前 {WARMUP} 日中有 {invalid} 天成交量数据无效"
    if not any(history):
        return None, f"前 {WARMUP} 日成交量均为 0，请核查数据"
    baseline = fmean(history)
    if not baseline:
        return None, f"前 {WARMUP} 日平均成交量过小，无法计算量比"
    return latest / baseline, ""


def _below_limit(value, limit, places):
    """Avoid displaying a failed check as equality or a small positive value as zero."""
    for digits in range(places, 7):
        rounded = round(value, digits)
        if rounded < limit and (rounded or not value):
            return f"{value:.{digits}f}"
    return str(value)


def analyze(bars, four_hour=None, hourly=None, *, filters=None, factors=None):
    """Preserve the daily exit direction even if extra entry filters are unavailable."""
    thresholds = validate_filters(filters)
    factors = validate_factors(factors)
    bars = bars[-DAILY_HISTORY:]
    direction = signal(bars)
    features = _observations(_closes(bars, len(bars)))
    result = dict(direction=direction, entry=False, score=0, regime="数据不足",
                  reason="日线预热不足", atr=None, adx=None, features=features,
                  close=bars[-1].get("close") if bars else None)
    if len(bars) < 2 * _PERIOD:
        return result
    if not all(all(_number(b.get(k)) for k in ("high", "low", "close"))
               and 0 < b["low"] <= b["close"] <= b["high"] for b in bars):
        result["reason"] = "日线高低收盘价不完整"
        return result

    closes = _closes(bars, WARMUP)
    fast, slow = fmean(closes[-FAST:]), fmean(closes)
    atr, adx = _wilder(bars)
    volatility = atr / closes[-1]
    ratio, volume_issue = _volume_ratio(bars)
    if volume_issue:
        result["volume_issue"] = volume_issue
    trend = signal(four_hour) if _closes(four_hour, WARMUP) else None
    hours = _closes(hourly, 4)
    momentum = hours[-1] / hours[0] - 1 if hours else None
    sign = {"long": 1, "flat": 0, "short": -1}[direction]
    aligned = trend == direction and sign != 0
    timing = momentum is not None and sign * momentum > 0
    separation = abs(fast - slow) / atr if atr else 0.0
    # Score the six confirmations on a common 100-point scale before rounding.
    strength = dict(daily=1, trend_4h=int(aligned), momentum_1h=int(timing),
                    adx=min(adx / factors["adx_full_score"], 1),
                    volume=min((ratio or 0) / factors["volume_ratio_full_score"], 1),
                    separation=min(separation / factors["separation_atr_full_score"], 1))
    weights = factors["weights"]
    total = sum(weights.values())
    points = {key: 100 * weight * strength[key] / total for key, weight in weights.items()}
    features.update(ma5=fast, ma20=slow, separation_atr=separation,
                    atr_pct=volatility, volume_ratio=ratio,
                    trend_4h=trend, momentum_1h=momentum,
                    points={key: round(sign * value, 2) for key, value in points.items()})
    result.update(atr=atr or None, adx=adx, score=sign * round(sum(points.values())))
    if volatility >= thresholds["max_atr_pct"]:
        result.update(regime="极端波动", reason=f"日线 ATR 占收盘价达到 {thresholds['max_atr_pct'] * 100:g}%")
    elif not atr:
        result.update(regime="横盘震荡", reason="日线 ATR 为 0")
    elif adx < thresholds["min_adx"]:
        limit = thresholds["min_adx"]
        result.update(regime="横盘震荡", reason=f"日线 ADX {_below_limit(adx, limit, 1)} 低于 {limit}")
    elif not sign:
        result.update(regime="方向分歧", reason="日线均线与收盘价未确认同一方向")
    else:
        result["regime"] = "上涨趋势" if sign > 0 else "下跌趋势"
        if ratio is None:
            result["reason"] = volume_issue
        elif ratio < thresholds["min_volume_ratio"]:
            limit = thresholds["min_volume_ratio"]
            if bars[-1]["volume"] == 0:
                result["reason"] = f"最新日线成交量为 0，低于前 {WARMUP} 日均量的 {limit} 倍"
            else:
                value = _below_limit(ratio, limit, 2)
                result["reason"] = f"成交量为前 {WARMUP} 日均量的 {value} 倍，低于 {limit} 倍"
        elif trend is None:
            result["reason"] = "4 小时 K 线数据不完整"
        elif not aligned:
            result["reason"] = "4 小时趋势未确认"
        elif momentum is None:
            result["reason"] = "1 小时 K 线数据不完整"
        elif not timing:
            result["reason"] = "1 小时近 3 根动量未确认"
        else:
            result.update(entry=True, reason="日线趋势、成交量与多周期方向一致")
    return result


def blended_score(technical, bias, *, factors=None):
    """Blend signed scores without rounding before candidate ranking."""
    weight = validate_factors(factors)["report_weight_pct"]
    score = ((100 - weight) * technical + weight * bias) / 100
    # Opposing research can weaken a signal but cannot create or reverse one.
    return score if technical * score > 0 else 0


def stop_fraction(analysis, hard_stop, *, factors=None):
    """Scale daily ATR within the configured bounds, never exceeding the hard stop."""
    if not _number(hard_stop) or not 0 < hard_stop <= 1:
        raise ValueError("硬止损比例须大于 0 且不超过 1")
    factors = validate_factors(factors)
    atr, close = analysis.get("atr"), analysis.get("close")
    if not (_number(atr) and atr > 0 and _number(close) and close > 0):
        return hard_stop
    return min(hard_stop, max(factors["min_stop_pct"], factors["atr_stop_multiplier"] * atr / close))


def target_notional(equity, leverage, max_fraction, stop, risk_fraction):
    """Limit exposure by both margin and price risk. Fees and fills are separate."""
    if (not all(map(_number, (equity, leverage, max_fraction, stop, risk_fraction)))
            or not 1 <= leverage <= 3 or not 0 <= max_fraction <= 1
            or not 0 < stop <= 1 or not 0 <= risk_fraction <= 1):
        raise ValueError("仓位或风险预算参数无效")
    capital = max(0.0, equity)
    return min(capital * min(MARGIN_FRACTION, max_fraction) * leverage, capital * risk_fraction / stop)
