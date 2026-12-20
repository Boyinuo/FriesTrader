"""Daily signals for USDT linear perpetuals, using completed UTC candles only."""
from math import isfinite
from statistics import fmean


FAST = 5
WARMUP = 20
MARGIN_FRACTION = 0.05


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
