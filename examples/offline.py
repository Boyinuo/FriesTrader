"""使用虚构的 Bybit USDT 现货交易对离线演示七项风控计算。"""
import json
from pathlib import Path
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[1]
if __name__ == "__main__" and sys.pycache_prefix is None and not sys.dont_write_bytecode:
    sys.pycache_prefix = str(ROOT / ".cache" / "python")
if not __package__ and str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.terminal import TerminalParser, error_text, highlight, paint, signed_value


_GATE_REASONS = {
    "entry_price_gap": "入场价差超限", "entry_extension": "入场价偏离均线过多",
    "wash_sale_avoidance": "仍在亏损卖出后的等待期", "sell_reentry_lock": "卖出后暂不可买回",
    "earnings_blackout": "处于财报禁买期", "earnings_since_thesis": "提案后已发布新财报",
}
_SIZE_REASONS = {
    "position size": "单笔仓位超限", "concurrent_positions_after": "持仓数量已达上限",
    "cash_remaining": "交易后可用现金不足", "already at": "已有持仓达到目标",
    "top-up amount": "加仓金额低于最低要求", "loss limit": "亏损已达上限",
}


def sizing_reason(reason):
    # The standalone calculator's JSON is also used outside the CLI.
    return "、".join(next((label for key, label in _SIZE_REASONS.items() if part.startswith(key)),
                         "未通过仓位检查") for part in reason.split("; "))


def run(name, data=None, **options):
    cmd = [sys.executable, "-B", "-X", "utf8", str(ROOT / "scripts" / (name + ".py"))]
    for key, value in options.items():
        if value is False:
            continue
        cmd.append("--" + key.replace("_", "-"))
        if value is not True:
            cmd.append(str(value))
    result = subprocess.run(cmd, input=json.dumps(data), capture_output=True, encoding="utf-8")
    if result.returncode:
        raise SystemExit(paint(f"{name}.py 运行失败", "error", file=sys.stderr)
                         + "，请检查 templates/risk_rules.json 中的风控参数")
    return json.loads(result.stdout)


def buy_example(cfg, ask, held):
    gate = run(
        "entry_gate", fresh_ask=ask, thesis_price=40,
        entry_price_gap_max_pct=cfg["entry_price_gap"]["max_pct"],
        daily_closes=",".join(["40"] * cfg["entry_extension"]["lookback_trading_days"]),
        max_extension_pct=cfg["entry_extension"]["max_extension_pct"],
        today="2026-07-10",
    )
    case = {"ask": ask, "held_usdt": held, "entry_gate": gate}
    if not gate["passed"]:
        return case

    candidate = dict(symbol="DEMOUSDT", group="held" if held else "new",
                     conviction="high", risk_flags=[], pct_below_52wk_high=0.08)
    if held:
        candidate["current_position_value"] = held
    case["rank_candidates"] = run("rank_candidates", [candidate])
    sizing = cfg["position_sizing"]
    case["position_sizing"] = run(
        "position_sizing", case["rank_candidates"], total_value=500, cash_start=500 - held,
        concurrent_positions_start=int(bool(held)),
        max_position_pct=sizing["max_position_pct_of_account"],
        max_concurrent_positions=sizing["max_concurrent_positions"],
        min_cash_buffer_pct=sizing["min_cash_buffer_pct"],
        min_top_up_usd=sizing["min_top_up_usd"],
        min_top_up_pct_of_target=sizing["min_top_up_pct_of_target"],
        conviction_pct="high:0.20,medium:0.12,low:0.06",  # Phase B, Step 7
    )
    return case


def examples():
    cfg = json.loads((ROOT / "templates" / "risk_rules.json").read_text(encoding="utf-8-sig"))
    execution = cfg.get("execution", {})
    if (execution.get("mode"), execution.get("category"), execution.get("quote_coin")) != ("dry_run", "spot", "USDT"):
        raise SystemExit(paint("离线演示", "error", file=sys.stderr) + "只接受 dry_run 模式下的 USDT 现货配置。")
    stop, trim, loss = cfg["stop_loss"], cfg["conviction_trim"], cfg["loss_limits"]
    tiers = ",".join(f"{t['gain_pct']}:{t['sell_fraction_of_position']}" for t in cfg["take_profit"]["tiers"])
    return {
        "mode": "dry_run",
        "category": "spot",
        "quote_coin": "USDT",
        "buys": [buy_example(cfg, ask, held) for ask, held in [(40.6, 0), (40.6, 70), (42, 0)]],
        "take_profit": run("take_profit", average_cost=100, current_price=135, quantity=100, tiers=tiers),
        "stop_loss": run(
            "stop_loss", average_cost=100, current_price=128, mode=stop["mode"],
            hard_stop_pct=stop["hard_stop_pct"], volatility_multiplier=stop["volatility_stdev_multiplier"],
            min_stop_pct=stop["min_stop_pct"], max_stop_pct=stop["max_stop_pct"],
            fallback_stop_pct=stop["fallback_stop_pct"], take_profit_tier_fired=True,
            daily_highs="120,140", daily_closes=",".join(["125", "126"] * 10),
        ),
        "conviction_trim": run(
            "conviction_trim", conviction="medium", current_position_value=80, target_size=60,
            overweight_trigger_pct=trim["overweight_trigger_pct"], prior_consecutive_overweight_cycles=2,
            min_overweight_conviction_cycles=trim["min_overweight_conviction_cycles"],
        ),
        "pnl_pct": run(
            "pnl_pct", daily_realized_usd=-25, weekly_realized_usd=-25, net_deposits_usd=500,
            daily_limit_pct=loss["daily_loss_limit_pct_of_account"],
            weekly_limit_pct=loss["weekly_loss_limit_pct_of_account"],
        ),
    }


def main():
    parser = TerminalParser(description=__doc__)
    parser.add_argument("--json", action="store_true", help="以 JSON 格式输出全部计算结果")
    args = parser.parse_args()
    try:
        report = examples()
    except (ValueError, OSError, KeyError, TypeError, AttributeError) as exc:
        detail = error_text(exc) if isinstance(exc, (ValueError, OSError)) else "请检查 templates/risk_rules.json 的配置项"
        raise SystemExit(paint("离线演示失败", "error", file=sys.stderr) + "，" + detail) from None
    if args.json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
        return

    print(f"{paint('FriesTrader 离线演示', 'heading')} | 虚构现货交易对 {paint('DEMOUSDT', 'symbol')} | "
          f"{paint('模拟模式', 'info')} | 各案例相互独立")
    print(f"\n{paint('1. 高信心提案', 'heading')}，提案价 {highlight('40 USDT', 'price')}，"
          f"模拟账户总值 {highlight('500 USDT', 'amount')}")
    for case in report["buys"]:
        ask = highlight(f"{case['ask']:.2f} USDT", "ask")
        note = f"   {paint('卖一价')} {ask}，已有持仓 {case['held_usdt']} USDT"
        if not case["entry_gate"]["passed"]:
            reasons = (_GATE_REASONS.get(key, "未通过入场检查") for key in case["entry_gate"]["blocking_conditions"])
            print(note, "->", paint("跳过买入", "warning") + "，" + "、".join(reasons))
            continue
        plan = case["position_sizing"]["results"][0]
        if plan["passed"]:
            action = "拟加仓" if case["held_usdt"] else "拟新建仓"
            print(note, "->", paint(action, "success"), highlight(f"{plan['dollar_amount']:.2f} USDT", "amount"))
        else:
            print(note, "->", paint("跳过买入", "warning") + "，" + sizing_reason(plan["reason"]))

    print(f"\n{paint('2. 分档止盈', 'heading')}，成本 100 USDT，现价 135 USDT，持有 100 DEMO")
    for tier in report["take_profit"]["fired_this_cycle"]:
        sold = highlight(f"{tier['quantity_sold']:g} DEMO", "quantity")
        print(f"   {paint('达到')} {tier['tier_gain_pct']:.0%} 档，按剩余 {tier['quantity_before']:g} DEMO 计算，"
              f"{paint('拟卖出', 'error')} {sold}")
    print(f"\n{paint('3. 止盈后的移动止损', 'heading')}，成本 100 USDT，最高 140 USDT，现价 128 USDT")
    stop = report["stop_loss"]
    # The stop calculator reports a fall as a positive magnitude.
    drawdown = signed_value(f"{stop['drawdown_pct']:.2%}", -stop["drawdown_pct"])
    threshold = highlight(f"{stop['stop_pct_used']:.2%}", "risk")
    action = {"sell_full_position": "拟全部卖出", "hold_monitor": "继续持有观察"}.get(stop["action"], "动作未知")
    print(f"   {paint('回撤')} {drawdown}，{paint('止损阈值', 'warning')} {threshold}，"
          f"{paint('动作')} {action}")
    print(f"\n{paint('4. 中等信心', 'heading')}，目标 60 USDT，现持有 80 USDT，仓位已连续两轮超过目标")
    trim = report["conviction_trim"]["trim_dollar_amount"] or 0
    print("   " + paint("拟减仓金额"), highlight(f"{trim} USDT", "amount"))
    print(f"\n{paint('5. 净入金', 'heading')} 500 USDT，今天及本周累计已实现亏损均为 25 USDT")
    pnl = report["pnl_pct"]
    daily = signed_value(f"{pnl['daily_pnl_pct']:.1%}", pnl["daily_pnl_pct"])
    print(f"   {paint('今日已实现损益占比')} {daily}，{paint('暂停新开仓和加仓', 'warning')}",
          "是" if pnl["entries_halted"] else "否")


if __name__ == "__main__":
    if not sys.stdout.isatty():
        sys.stdout.reconfigure(encoding="utf-8")
    main()
