#!/usr/bin/env python3
# Part of FriesTrader (https://github.com/YizhiSong/FriesTrader)
# Copyright (c) 2026 Yizhi Song, MIT License -- see LICENSE
"""计算持仓的止损参考价、止损比例和触发结果。波动率模式使用日收益率的样本标准差。
比例按小数填写，价格序列用英文逗号分隔。"""
import json
import statistics
import sys

if __package__:
    from .terminal import TerminalParser
else:
    # Isolated scripts (-I) cannot import siblings from sys.path.
    from pathlib import Path
    from runpy import run_path
    TerminalParser = run_path(str(Path(__file__).resolve().with_name("terminal.py")))["TerminalParser"]


def parse_float_list(s):
    if not s:
        return []
    return [float(x) for x in s.split(",")]


def main():
    p = TerminalParser(description=__doc__)
    p.add_argument("--average-cost", type=float, required=True, metavar="价格", help="持仓平均成本")
    p.add_argument("--current-price", type=float, required=True, metavar="价格", help="当前价格")
    p.add_argument("--mode", choices=["fixed", "volatility_scaled"], required=True,
                   help="选择固定止损或按波动率调整止损")
    p.add_argument("--hard-stop-pct", type=float, metavar="比例", help="固定模式必填的止损比例")
    p.add_argument("--volatility-multiplier", type=float, metavar="倍数", help="波动率模式必填的标准差倍数")
    p.add_argument("--min-stop-pct", type=float, metavar="比例", help="波动率模式必填的止损比例下限")
    p.add_argument("--max-stop-pct", type=float, metavar="比例", help="波动率模式必填的止损比例上限")
    p.add_argument("--fallback-stop-pct", type=float, metavar="比例",
                   help="波动率模式必填，历史数据不足时采用的止损比例")
    p.add_argument("--min-bars", type=int, default=10, metavar="天数", help="计算波动率所需的最少日线数，默认 10")
    p.add_argument("--daily-closes", type=parse_float_list, default=[], metavar="收盘价序列",
                   help="波动率模式出现回撤时使用，按时间升序填写截至昨天的复权收盘价，不插值")
    p.add_argument("--take-profit-tier-fired", action="store_true",
                   help="本次持仓期间已触发过止盈档位")
    p.add_argument("--daily-highs", type=parse_float_list, default=[], metavar="最高价序列",
                   help="开仓日至昨天的每日最高价，已触发止盈时必填")
    p.add_argument("--trailing-high-since", default=None, metavar="日期",
                   help="本次持仓的开仓日期，仅供记录")
    args = p.parse_args()

    if args.mode == "fixed" and args.hard_stop_pct is None:
        print(json.dumps({"error": "--hard-stop-pct is required when --mode fixed"}), file=sys.stderr)
        sys.exit(1)
    if args.mode == "volatility_scaled" and None in (
        args.volatility_multiplier, args.min_stop_pct, args.max_stop_pct, args.fallback_stop_pct,
    ):
        print(json.dumps({"error": "--volatility-multiplier/--min-stop-pct/--max-stop-pct/"
                                    "--fallback-stop-pct are all required when --mode volatility_scaled"}),
              file=sys.stderr)
        sys.exit(1)
    if args.take_profit_tier_fired and not args.daily_highs:
        print(json.dumps({"error": "--daily-highs is required when --take-profit-tier-fired is set"}),
              file=sys.stderr)
        sys.exit(1)

    # Reference price
    if args.take_profit_tier_fired:
        stop_reference_basis = "trailing_high"
        stop_reference_price = max(args.daily_highs + [args.current_price])
    else:
        stop_reference_basis = "average_cost"
        stop_reference_price = args.average_cost

    drawdown_pct = (stop_reference_price - args.current_price) / stop_reference_price

    result = {
        "stop_reference_basis": stop_reference_basis,
        "stop_reference_price": round(stop_reference_price, 6),
        "drawdown_pct": round(drawdown_pct, 6),
    }
    if args.trailing_high_since:
        result["trailing_high_since"] = args.trailing_high_since

    stop_pct = None

    if args.mode == "fixed":
        # fixed mode always reports hard_stop_pct, regardless of drawdown sign
        stop_pct = args.hard_stop_pct
        result["stop_pct_used"] = round(stop_pct, 6)
    elif drawdown_pct <= 0:
        # volatility_scaled: skip the stdev computation on a gain, it could never trigger anyway
        result["stop_pct_used"] = None
        result["notes"] = "gain, stop not computed"
    else:  # volatility_scaled, drawdown positive
        if len(args.daily_closes) < args.min_bars:
            stop_pct = args.fallback_stop_pct
            result["stop_pct_used"] = round(stop_pct, 6)
            result["fallback_reason"] = (
                f"only {len(args.daily_closes)} usable bars available, below the {args.min_bars} minimum"
            )
        else:
            closes = args.daily_closes
            returns = [(closes[i] - closes[i - 1]) / closes[i - 1] for i in range(1, len(closes))]
            stdev = statistics.stdev(returns)  # sample stdev, ddof=1
            stop_pct = max(args.min_stop_pct, min(args.max_stop_pct, args.volatility_multiplier * stdev))
            result["stdev_20d"] = round(stdev, 6)
            result["stop_pct_used"] = round(stop_pct, 6)

    triggered = stop_pct is not None and drawdown_pct >= stop_pct
    result["triggered"] = triggered
    result["action"] = "sell_full_position" if triggered else "hold_monitor"

    print(json.dumps(result))


if __name__ == "__main__":
    main()
