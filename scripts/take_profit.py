#!/usr/bin/env python3
# Part of FriesTrader (https://github.com/YizhiSong/FriesTrader)
# Copyright (c) 2026 Yizhi Song, MIT License -- see LICENSE
"""按收益率从低到高检查止盈档位，跳过本次持仓已触发的档位。
同一轮触发多档时，每档均按上次卖出后的剩余数量计算。"""
import json
import sys

if __package__:
    from .terminal import TerminalParser
else:
    # Isolated scripts (-I) cannot import siblings from sys.path.
    from pathlib import Path
    from runpy import run_path
    TerminalParser = run_path(str(Path(__file__).resolve().with_name("terminal.py")))["TerminalParser"]


def parse_tiers(s):
    tiers = []
    for part in s.split(","):
        gain_pct_str, sell_fraction_str = part.split(":")
        tiers.append({"gain_pct": float(gain_pct_str), "sell_fraction": float(sell_fraction_str)})
    tiers.sort(key=lambda t: t["gain_pct"])
    return tiers


def parse_float_set(s):
    if not s:
        return set()
    return {float(x) for x in s.split(",")}


def main():
    p = TerminalParser(description=__doc__)
    p.add_argument("--average-cost", type=float, required=True, metavar="价格", help="持仓平均成本")
    p.add_argument("--current-price", type=float, required=True, metavar="价格", help="当前价格")
    p.add_argument("--quantity", type=float, required=True, metavar="数量", help="本轮计算前的持仓数量")
    p.add_argument("--tiers", type=parse_tiers, required=True, metavar="档位",
                   help="每档用英文冒号分隔收益率和卖出比例，如 0.15:0.25,0.30:0.25,0.50:0.25")
    p.add_argument("--already-fired", type=parse_float_set, default=set(), metavar="收益率",
                   help="本次持仓已触发的各档收益率，用英文逗号分隔，如 0.15,0.30")
    args = p.parse_args()

    if args.average_cost <= 0:
        print(json.dumps({"error": "average_cost must be positive"}), file=sys.stderr)
        sys.exit(1)

    gain_pct = (args.current_price - args.average_cost) / args.average_cost

    tiers_status = []
    fired_this_cycle = []
    running_qty = args.quantity

    for tier in args.tiers:
        already_fired = any(abs(tier["gain_pct"] - f) < 1e-9 for f in args.already_fired)
        if already_fired:
            tiers_status.append({"gain_pct": tier["gain_pct"], "fired": True})
            continue
        if gain_pct >= tier["gain_pct"]:
            quantity_before = running_qty
            quantity_sold = quantity_before * tier["sell_fraction"]
            running_qty -= quantity_sold
            fired_this_cycle.append({
                "tier_gain_pct": tier["gain_pct"],
                "sell_fraction": tier["sell_fraction"],
                "quantity_before": round(quantity_before, 6),
                "quantity_sold": round(quantity_sold, 6),
            })
            tiers_status.append({"gain_pct": tier["gain_pct"], "fired": True})
        else:
            tiers_status.append({"gain_pct": tier["gain_pct"], "fired": False})

    triggered = len(fired_this_cycle) > 0

    print(json.dumps({
        "gain_pct": round(gain_pct, 6),
        "tiers_status": tiers_status,
        "fired_this_cycle": fired_this_cycle,
        "triggered": triggered,
        "action": "sell_partial_position" if triggered else "hold_monitor",
    }))


if __name__ == "__main__":
    main()
