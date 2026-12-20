#!/usr/bin/env python3
# Part of FriesTrader (https://github.com/YizhiSong/FriesTrader)
# Copyright (c) 2026 Yizhi Song, MIT License -- see LICENSE
"""从标准输入读取已按优先级排序的候选 JSON 数组，依次计算开仓或加仓金额、剩余现金和持仓数量。
每项包含 symbol、group 和 conviction。新仓用 new，已有持仓用 held 并填写 current_position_value。
金额单位为 USDT，比例按小数填写。"""
import json
import sys

if __package__:
    from .terminal import TerminalParser
else:
    # Isolated scripts (-I) cannot import siblings from sys.path.
    from pathlib import Path
    from runpy import run_path
    TerminalParser = run_path(str(Path(__file__).resolve().with_name("terminal.py")))["TerminalParser"]


def parse_pct_map(s):
    out = {}
    for part in s.split(","):
        tier, pct = part.split(":")
        out[tier] = float(pct)
    return out


def main():
    p = TerminalParser(description=__doc__)
    p.add_argument("--total-value", type=float, required=True, metavar="金额", help="账户总值")
    p.add_argument("--cash-start", type=float, required=True, metavar="金额",
                   help="本轮模拟下单前的可用现金")
    p.add_argument("--concurrent-positions-start", type=int, required=True, metavar="数量",
                   help="本轮开始时的持仓数，拟卖出仓位仍占名额")
    p.add_argument("--entries-halted", action="store_true",
                   help="触及亏损上限或止盈止损检查失败时，暂停本轮买入")
    p.add_argument("--max-position-pct", type=float, required=True, metavar="比例",
                   help="单笔持仓占账户总值的上限")
    p.add_argument("--max-concurrent-positions", type=int, required=True, metavar="数量",
                   help="可同时持有的最大仓位数")
    p.add_argument("--min-cash-buffer-pct", type=float, required=True, metavar="比例",
                   help="最低现金储备占账户总值的比例")
    p.add_argument("--min-top-up-usd", type=float, required=True, metavar="金额", help="最低加仓金额")
    p.add_argument("--min-top-up-pct-of-target", type=float, required=True, metavar="比例",
                   help="最低加仓金额占目标仓位的比例")
    p.add_argument("--conviction-pct", type=parse_pct_map, required=True, metavar="分配表",
                   help="各信心等级的目标仓位比例，如 high:0.20,medium:0.12,low:0.06")
    args = p.parse_args()

    try:
        candidates = json.load(sys.stdin)
    except json.JSONDecodeError as e:
        print(json.dumps({"error": f"invalid candidates JSON on stdin: {e}"}), file=sys.stderr)
        sys.exit(1)

    cash_remaining = args.cash_start
    concurrent_positions_after = args.concurrent_positions_start
    min_cash_buffer = args.min_cash_buffer_pct * args.total_value

    results = []

    for c in candidates:
        symbol = c["symbol"]
        group = c["group"]
        conviction = c["conviction"]
        conviction_pct = args.conviction_pct[conviction]

        if args.entries_halted:
            halted_result = {
                "symbol": symbol, "group": group, "conviction": conviction,
                "passed": False,
                "reason": "loss limit halt — daily/weekly drawdown breached",
            }
            if group == "held":
                halted_result["position_action"] = "top_up"
            results.append(halted_result)
            continue

        if group == "new":
            dollar_amount = round(conviction_pct * args.total_value, 2)
            candidate_concurrent_after = concurrent_positions_after + 1
            candidate_cash_after = cash_remaining - dollar_amount

            reasons = []
            if conviction_pct > args.max_position_pct:
                reasons.append(f"position size {conviction_pct:.4%} exceeds max_position_pct_of_account {args.max_position_pct:.4%}")
            if candidate_concurrent_after > args.max_concurrent_positions:
                reasons.append(
                    f"concurrent_positions_after ({candidate_concurrent_after}) exceeds "
                    f"max_concurrent_positions ({args.max_concurrent_positions}) — cap filled by "
                    f"higher-priority candidates this cycle"
                )
            if candidate_cash_after < min_cash_buffer:
                reasons.append(
                    f"cash_remaining after trade ({candidate_cash_after:.2f} USDT) would fall below "
                    f"min_cash_buffer_pct ({min_cash_buffer:.2f} USDT) of total_value"
                )

            if reasons:
                results.append({
                    "symbol": symbol, "group": group, "conviction": conviction,
                    "passed": False, "reason": "; ".join(reasons),
                    "dollar_amount": dollar_amount,
                })
                continue

            cash_remaining = candidate_cash_after
            concurrent_positions_after = candidate_concurrent_after
            results.append({
                "symbol": symbol, "group": group, "conviction": conviction,
                "passed": True,
                "dollar_amount": dollar_amount,
                "concurrent_positions_after": concurrent_positions_after,
                "cash_remaining_after": round(cash_remaining, 2),
                "cash_buffer_after_pct": round(cash_remaining / args.total_value, 6),
            })

        elif group == "held":
            current_position_value = c["current_position_value"]
            target_size = conviction_pct * args.total_value
            headroom = target_size - current_position_value

            if headroom <= 0:
                results.append({
                    "symbol": symbol, "group": group, "conviction": conviction,
                    "passed": False, "position_action": "top_up",
                    "reason": "already at or above target size for its conviction tier — no top-up",
                    "current_position_value": round(current_position_value, 2),
                    "target_size": round(target_size, 2),
                    "headroom": round(headroom, 2),
                })
                continue

            ceiling_room = args.max_position_pct * args.total_value - current_position_value
            top_up_amount = round(min(headroom, ceiling_room), 2)
            min_top_up_threshold = round(max(1.00, args.min_top_up_usd,
                                              args.min_top_up_pct_of_target * target_size), 2)

            if top_up_amount < min_top_up_threshold:
                results.append({
                    "symbol": symbol, "group": group, "conviction": conviction,
                    "passed": False, "position_action": "top_up",
                    "reason": (
                        f"top-up amount {top_up_amount:.2f} USDT is below the min top-up threshold "
                        f"{min_top_up_threshold:.2f} USDT (1.00 USDT policy floor vs. min_top_up_usd "
                        f"{args.min_top_up_usd:.2f} USDT vs. min_top_up_pct_of_target "
                        f"{args.min_top_up_pct_of_target:.0%} of target {target_size:.2f} USDT, "
                        f"whichever is highest) — no order attempted"
                    ),
                    "current_position_value": round(current_position_value, 2),
                    "target_size": round(target_size, 2),
                    "headroom": round(headroom, 2),
                })
                continue

            candidate_cash_after = cash_remaining - top_up_amount
            if candidate_cash_after < min_cash_buffer:
                results.append({
                    "symbol": symbol, "group": group, "conviction": conviction,
                    "passed": False, "position_action": "top_up",
                    "reason": (
                        f"cash_remaining after trade ({candidate_cash_after:.2f} USDT) would fall below "
                        f"min_cash_buffer_pct ({min_cash_buffer:.2f} USDT) of total_value"
                    ),
                    "current_position_value": round(current_position_value, 2),
                    "target_size": round(target_size, 2),
                    "headroom": round(headroom, 2),
                })
                continue

            cash_remaining = candidate_cash_after
            results.append({
                "symbol": symbol, "group": group, "conviction": conviction,
                "passed": True, "position_action": "top_up",
                "current_position_value": round(current_position_value, 2),
                "target_size": round(target_size, 2),
                "headroom": round(headroom, 2),
                "dollar_amount": top_up_amount,
                "cash_remaining_after": round(cash_remaining, 2),
                "cash_buffer_after_pct": round(cash_remaining / args.total_value, 6),
            })

        else:
            print(json.dumps({"error": f"unknown group '{group}' for symbol {symbol}"}), file=sys.stderr)
            sys.exit(1)

    print(json.dumps({
        "results": results,
        "cash_remaining_final": round(cash_remaining, 2),
        "concurrent_positions_after_final": concurrent_positions_after,
    }))


if __name__ == "__main__":
    main()
