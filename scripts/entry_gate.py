#!/usr/bin/env python3
"""检查单个候选交易对能否开仓或加仓。依次核对入场价格、卖出后买回限制和财报日期。
持仓名额与资金由 position_sizing.py 统一分配。日期按 YYYY-MM-DD 填写，比例按小数填写。"""
import datetime
import json
import sys

if __package__:
    from .terminal import TerminalParser
else:
    # Isolated scripts (-I) cannot import siblings from sys.path.
    from pathlib import Path
    from runpy import run_path
    TerminalParser = run_path(str(Path(__file__).resolve().with_name("terminal.py")))["TerminalParser"]


def parse_date(s):
    return datetime.date.fromisoformat(s)


def main():
    p = TerminalParser(description=__doc__)
    p.add_argument("--fresh-ask", type=float, required=True, metavar="价格", help="最新卖一价")
    p.add_argument("--thesis-price", type=float, required=True, metavar="价格", help="提案时的参考价格")
    p.add_argument("--entry-price-gap-max-pct", type=float, required=True, metavar="比例",
                   help="卖一价高于提案价的比例上限")
    p.add_argument("--daily-closes", required=True, metavar="收盘价序列",
                   help="计算均线所用的每日收盘价，用英文逗号分隔")
    p.add_argument("--max-extension-pct", type=float, required=True, metavar="比例",
                   help="卖一价高于均线的比例上限")
    p.add_argument("--wash-sale-enabled", action="store_true", help="检查近期亏损卖出后的买回限制")
    p.add_argument("--wash-sale-lookback-days", type=int, default=0, metavar="天数", help="回查亏损卖出记录的天数")
    p.add_argument("--loss-sale-dates", default="", metavar="日期列表",
                   help="所有关联账户中该交易对的亏损卖出日期，用英文逗号分隔")
    p.add_argument("--today", required=True, type=parse_date, metavar="日期", help="本轮检查日期")
    p.add_argument("--last-sell-reason",
                   choices=["stop_loss", "take_profit", "conviction_trim", "exit_existing"],
                   help="上次卖出原因，依次为止损、止盈、信心调整减仓、退出持仓")
    p.add_argument("--last-sell-price", type=float, metavar="价格", help="上次卖出价格")
    p.add_argument("--last-sell-date", type=parse_date, metavar="日期", help="上次卖出日期")
    p.add_argument("--last-sell-was-gain", choices=["true", "false"],
                   help="指定卖出原因时必填，盈利选 true，亏损选 false")
    p.add_argument("--reentry-lock-max-trading-days", type=int, metavar="天数",
                   help="盈利卖出后限制买回的最长交易日数")
    p.add_argument("--trading-days-since-sell", type=int, metavar="天数", help="上次卖出后经过的交易日数")
    p.add_argument("--earnings-blackout-trading-days", type=int, metavar="天数",
                   help="财报发布前禁止买入的交易日数，不启用时省略")
    p.add_argument("--trading-days-until-earnings", type=int, metavar="天数",
                   help="距下一份财报的交易日数，今天发布填 0，未安排时省略")
    p.add_argument("--thesis-date", metavar="日期", help="提案日期，未启用财报限制时省略")
    p.add_argument("--last-report-date", metavar="日期", help="最近一次财报发布日期，无记录时省略")
    p.add_argument("--last-report-timing", choices=["am", "pm"],
                   help="最近一次财报发布时段，盘前填 am，盘后填 pm，未知时省略")
    args = p.parse_args()
    result = {}

    gap_pct = (args.fresh_ask - args.thesis_price) / args.thesis_price
    result["entry_price_gap"] = {
        "gap_pct": round(gap_pct, 6),
        "blocked": gap_pct > args.entry_price_gap_max_pct,
    }

    closes = [float(c) for c in args.daily_closes.split(",") if c.strip()]
    if not closes:
        print(json.dumps({"error": "daily-closes must be non-empty"}), file=sys.stderr)
        sys.exit(1)
    moving_avg = sum(closes) / len(closes)
    extension_pct = (args.fresh_ask - moving_avg) / moving_avg
    result["entry_extension"] = {
        "moving_avg": round(moving_avg, 4),
        "extension_pct": round(extension_pct, 6),
        "blocked": extension_pct > args.max_extension_pct,
    }

    wash_sale_blocked = False
    matching_loss_sale_date = None
    if args.wash_sale_enabled:
        for d in (parse_date(s) for s in args.loss_sale_dates.split(",") if s.strip()):
            if (args.today - d).days <= args.wash_sale_lookback_days:
                wash_sale_blocked = True
                matching_loss_sale_date = d.isoformat()
                break
    result["wash_sale_avoidance"] = {
        "enabled": args.wash_sale_enabled,
        "blocked": wash_sale_blocked,
        "matching_loss_sale_date": matching_loss_sale_date,
    }

    reentry_locked = False
    reentry_detail = None
    if args.last_sell_reason:
        if args.last_sell_price is None or args.last_sell_date is None:
            print(json.dumps({"error": "--last-sell-price and --last-sell-date required "
                                        "with --last-sell-reason"}), file=sys.stderr)
            sys.exit(1)
        if args.last_sell_was_gain is None:
            print(json.dumps({"error": "--last-sell-was-gain required with "
                                        "--last-sell-reason"}), file=sys.stderr)
            sys.exit(1)
        price_locked = args.fresh_ask > args.last_sell_price
        if args.last_sell_was_gain == "false":
            reentry_locked = price_locked
        else:
            if args.reentry_lock_max_trading_days is None or args.trading_days_since_sell is None:
                print(json.dumps({"error": "--reentry-lock-max-trading-days and "
                                            "--trading-days-since-sell required for a "
                                            "gain-closed sell"}), file=sys.stderr)
                sys.exit(1)
            time_cleared = args.trading_days_since_sell >= args.reentry_lock_max_trading_days
            reentry_locked = price_locked and not time_cleared
        reentry_detail = {
            "reason": args.last_sell_reason,
            "sell_price": args.last_sell_price,
            "sell_date": args.last_sell_date.isoformat(),
            "last_sell_was_gain": args.last_sell_was_gain,
            "price_condition_locked": price_locked,
            "trading_days_since_sell": args.trading_days_since_sell,
            "reentry_lock_max_trading_days": args.reentry_lock_max_trading_days,
        }
    result["sell_reentry_lock"] = {"blocked": reentry_locked, "detail": reentry_detail}

    earnings_blocked = (args.earnings_blackout_trading_days is not None
                        and args.trading_days_until_earnings is not None
                        and 0 <= args.trading_days_until_earnings <= args.earnings_blackout_trading_days)
    result["earnings_blackout"] = {
        "blocked": earnings_blocked,
        "trading_days_until_earnings": args.trading_days_until_earnings,
        "blackout_trading_days": args.earnings_blackout_trading_days,
    }

    # Same-day reports count as after the thesis unless known to be pre-market.
    since_thesis = bool(args.thesis_date and args.last_report_date
                        and (args.last_report_date > args.thesis_date
                             or (args.last_report_date == args.thesis_date
                                 and args.last_report_timing != "am")))
    result["earnings_since_thesis"] = {
        "blocked": since_thesis,
        "thesis_date": args.thesis_date,
        "last_report_date": args.last_report_date,
        "last_report_timing": args.last_report_timing,
    }

    blocking = [name for name in
                ("entry_price_gap", "entry_extension", "wash_sale_avoidance", "sell_reentry_lock",
                 "earnings_blackout", "earnings_since_thesis")
                if result[name]["blocked"]]
    result["passed"] = len(blocking) == 0
    result["blocking_conditions"] = blocking
    result["action"] = "buy_ok" if result["passed"] else "skip_buy"

    print(json.dumps(result))


if __name__ == "__main__":
    main()
