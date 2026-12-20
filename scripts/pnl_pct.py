#!/usr/bin/env python3
# Part of FriesTrader (https://github.com/YizhiSong/FriesTrader)
# Copyright (c) 2026 Yizhi Song, MIT License -- see LICENSE
"""按模拟账户净入金计算当日及本周损益率，判断是否暂停开仓和加仓。
金额参数沿用 -usd 名称，实际单位均为 USDT。亏损上限按小数填写。"""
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
    p.add_argument("--daily-realized-usd", type=float, required=True, metavar="金额",
                   help="当日已实现损益，对应 daily_realized_usdt")
    p.add_argument("--weekly-realized-usd", type=float, required=True, metavar="金额",
                   help="本周已实现损益，对应 weekly_realized_usdt")
    p.add_argument("--net-deposits-usd", type=float, required=True, metavar="金额",
                   help="账户净入金，对应 net_deposits_usdt")
    p.add_argument("--daily-limit-pct", type=float, required=True, metavar="比例",
                   help="每日亏损上限占净入金的比例")
    p.add_argument("--weekly-limit-pct", type=float, required=True, metavar="比例",
                   help="每周亏损上限占净入金的比例")
    args = p.parse_args()

    if args.net_deposits_usd <= 0:
        print(json.dumps({"error": "net_deposits_usd must be positive"}), file=sys.stderr)
        sys.exit(1)

    daily_pnl_pct = args.daily_realized_usd / args.net_deposits_usd
    weekly_pnl_pct = args.weekly_realized_usd / args.net_deposits_usd

    daily_breach = (-daily_pnl_pct) >= args.daily_limit_pct
    weekly_breach = (-weekly_pnl_pct) >= args.weekly_limit_pct

    reasons = []
    if daily_breach:
        reasons.append(f"daily drawdown {(-daily_pnl_pct):.4%} >= daily limit {args.daily_limit_pct:.4%}")
    if weekly_breach:
        reasons.append(f"weekly drawdown {(-weekly_pnl_pct):.4%} >= weekly limit {args.weekly_limit_pct:.4%}")

    print(json.dumps({
        "daily_pnl_pct": round(daily_pnl_pct, 6),
        "weekly_pnl_pct": round(weekly_pnl_pct, 6),
        "entries_halted": daily_breach or weekly_breach,
        "halt_reason": "; ".join(reasons) if reasons else None,
    }))


if __name__ == "__main__":
    main()
