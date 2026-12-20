#!/usr/bin/env python3
"""按持仓信心等级和连续超配轮数，计算单笔持仓是否需要减仓及拟减仓金额。"""
import json
import sys

if __package__:
    from .terminal import TerminalParser
else:
    # Isolated scripts (-I) cannot import siblings from sys.path.
    from pathlib import Path
    from runpy import run_path
    TerminalParser = run_path(str(Path(__file__).resolve().with_name("terminal.py")))["TerminalParser"]


def main():
    p = TerminalParser(description=__doc__)
    p.add_argument("--conviction", required=True, choices=["low", "medium", "high"],
                   help="当前信心等级，依次为低、中、高")
    p.add_argument("--current-position-value", type=float, required=True, metavar="金额", help="当前持仓市值（USDT）")
    p.add_argument("--target-size", type=float, required=True, metavar="金额", help="目标持仓市值（USDT）")
    p.add_argument("--overweight-trigger-pct", type=float, required=True, metavar="比例",
                   help="持仓超过目标的比例阈值，按小数填写")
    p.add_argument("--prior-consecutive-overweight-cycles", type=int, required=True, metavar="轮数",
                   help="从交易日志倒推，信心为低或中且超出阈值的连续轮数，不含本轮")
    p.add_argument("--min-overweight-conviction-cycles", type=int, required=True, metavar="轮数",
                   help="触发减仓所需的最少连续轮数")
    args = p.parse_args()

    if args.target_size <= 0:
        print(json.dumps({"error": "target_size must be positive"}), file=sys.stderr)
        sys.exit(1)

    overweight_pct = (args.current_position_value - args.target_size) / args.target_size
    is_overweight = overweight_pct > args.overweight_trigger_pct
    qualifies_this_cycle = args.conviction != "high" and is_overweight
    consecutive_cycles = (args.prior_consecutive_overweight_cycles + 1) if qualifies_this_cycle else 0
    triggered = qualifies_this_cycle and consecutive_cycles >= args.min_overweight_conviction_cycles
    trim_dollar_amount = round(args.current_position_value - args.target_size, 2) if triggered else None

    print(json.dumps({
        "overweight_pct": round(overweight_pct, 6),
        "qualifies_this_cycle": qualifies_this_cycle,
        "consecutive_cycles": consecutive_cycles,
        "triggered": triggered,
        "trim_dollar_amount": trim_dollar_amount,
        "action": "sell_partial_position" if triggered else "hold_monitor",
    }))


if __name__ == "__main__":
    main()
