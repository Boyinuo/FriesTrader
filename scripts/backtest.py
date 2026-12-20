"""Run a daily replay and export a self-contained Chinese report and its inputs."""
import csv
from datetime import date, datetime, timedelta, timezone
from html import escape
import json
import math
from pathlib import Path
import sys
import tempfile

from scripts.backtest_engine import simulate
from scripts.market_data import load_bars, load_hourly, load_hourly_csv
from scripts.markets import normalize_market
from scripts.perp_backtest import (DAY_MS, EPOCH, HOUR_MS, MAINTENANCE,
                                   replay_limits, validate_controls)
from scripts.perp_strategy import (DAILY_HISTORY, DEFAULT_RISK, FAST, INTRADAY_HISTORY, MARGIN_FRACTION,
                                   WARMUP, validate_factors, validate_filters)
from scripts.strategy import warmup_days
from scripts.terminal import highlight, market_label, paint, signed_value


_SOURCES = {"demo": "虚构行情演示", "csv": "本地 CSV", "bybit": "Bybit 主网公开行情"}
_MARKETS = {"spot": "现货", "linear": "USDT 永续"}
_REASONS = {"momentum": "动量入场", "stop_loss": "止损", "trailing_stop": "移动止损",
            "trend_exit": "跌破趋势均线", "take_profit": "分档止盈"}


def _period(args):
    if args.demo and args.start is None and args.end is None:
        return date(2025, 1, 1), date(2025, 12, 31)
    if not args.start or not args.end:
        raise ValueError("请同时指定 --start 和 --end（YYYY-MM-DD），或使用 --demo")
    try:
        first, last = date.fromisoformat(args.start), date.fromisoformat(args.end)
    except ValueError:
        raise ValueError("请按 YYYY-MM-DD 填写有效的 --start 和 --end 日期") from None
    if (first.isoformat() != args.start or last.isoformat() != args.end
            or not first <= last < datetime.now(timezone.utc).date()):
        raise ValueError("日期格式为 YYYY-MM-DD，结束日期须不早于起始日期且早于今天（UTC）")
    return first, last


def _synthetic(symbols, start, end):
    """Build the same fictional candle for a pair and date on every run."""
    def level(n):
        return round(100 * math.exp(0.23 * math.sin(n / 25) + 0.035 * math.sin(n / 3)), 8)

    result = {}
    for symbol in symbols:
        phase = sum(i * ord(c) for i, c in enumerate(symbol, 1)) % 151
        series = []
        for offset in range((end - start).days + 1):
            day = start + timedelta(days=offset)
            t = (day - date(2025, 1, 1)).days + phase
            op, close = level(t - 1), level(t)
            volume = round(200_000 * (1 + 0.1 * math.sin(t / 5)), 4)
            series.append({"date": day.isoformat(), "open": op, "high": max(op, close) * 1.01,
                           "low": min(op, close) * 0.99, "close": close, "volume": volume,
                           "turnover": volume * (op + close) / 2})
        result[symbol] = series
    return result


def _synthetic_hours(bars, start):
    """A reproducible fictional path matching every synthetic daily OHLCV."""
    result = {}
    for symbol, daily in bars.items():
        hours = []
        for row in daily:
            day = date.fromisoformat(row["date"])
            if day < start:
                continue
            midnight = (day - EPOCH).days * DAY_MS
            op = row["open"]
            for i in range(24):
                close = row["open"] + (row["close"] - row["open"]) * ((i + 1) / 24)
                hours.append(dict(time_ms=midnight + i * HOUR_MS, open=op, close=close,
                                  high=row["high"] if i == 17 else max(op, close),
                                  low=row["low"] if i == 6 else min(op, close),
                                  volume=row["volume"] / 24, turnover=row["turnover"] / 24))
                op = close
        result[symbol] = hours
    return result


def _pct(value):
    return "—" if value is None else f"{value:.2%}"


def _chart(rows, initial):
    """Aligned price and drawdown panels, including the starting capital at t=0."""
    left, span = 105, 896
    strategy = [initial] + [r["equity"] for r in rows]
    benchmark = [initial] + [r["benchmark"] for r in rows]
    drawdown = [0] + [r["drawdown"] for r in rows]
    bottom, top = min(min(strategy), min(benchmark)), max(max(strategy), max(benchmark))
    pad = max((top - bottom) * 0.08, initial * 0.001)
    low, high = bottom - pad, top + pad
    depth = max(0.001, -min(drawdown))

    def x(i):
        return left + span * i / len(rows)

    def line(values, y, color, style=""):
        points = " ".join(f"{x(i):.2f},{y(v):.2f}" for i, v in enumerate(values))
        return (f'<polyline points="{points}" fill="none" stroke="{color}" stroke-width="2.5" '
                f'stroke-linejoin="round" {style}/>')

    def y(value):
        return 18 + 216 * (high - value) / (high - low)

    def d(value):
        return 282 - 76 * value / depth

    def grid(height, label):
        return (f'<path d="M{left} {height}h{span}" stroke="#e1e8e4"/>'
                f'<text x="94" y="{height + 5}" text-anchor="end">{label}</text>')

    svg = ['<svg viewBox="0 0 1020 405" role="img" aria-label="每日收盘权益、等权持有基准与策略回撤">'
           '<g fill="#536960" font-size="14">']
    for i in range(5):
        value = low + (high - low) * i / 4
        svg.append(grid(234 - 54 * i, f"{value:,.2f}" if abs(value) < 1e6 else f"{value:.4g}"))
    svg.extend([line(benchmark, y, "#af7921", 'stroke-dasharray="7 5"'),
                line(strategy, y, "#007555"), grid(282, "0%"), grid(358, _pct(-depth)),
                '<text x="105" y="270" fill="#ac3e37">策略回撤</text>'])
    area = " ".join(f"{x(i):.2f},{d(v):.2f}" for i, v in enumerate(drawdown))
    svg.append(f'<polygon points="{area} {x(len(rows))},282" fill="#fbe1db"/>')
    svg.append(line(drawdown, d, "#bd4d3f"))
    ticks = min(5, len(rows) - 1)
    for i in range(ticks + 1):
        index = round(i * (len(rows) - 1) / max(1, ticks))
        anchor = "end" if i == ticks else "start" if i == 0 else "middle"
        svg.append(f'<text x="{x(index + 1)}" y="390" text-anchor="{anchor}">{rows[index]["date"]}</text>')
    return "".join(svg) + "</g></svg>"


def _trade_row(trade):
    buy = trade["side"] == "buy"
    side, color = ("买入", "green") if buy else ("卖出", "red")
    reason = _REASONS.get(trade["reason"], escape(trade["reason"]))
    tiers = " / ".join(_pct(x) for x in trade.get("tiers", []))
    opening = trade.get("action") == "open" if "action" in trade else buy
    extra = ""
    if "action" in trade:
        side = ("开" if opening else "平") + ("多" if trade["direction"] == "long" else "空")
        reason = {"trend": "均线入场", "trend_exit": "方向改变", "stop_loss": "止损",
                  "liquidation": "估算强平"}[trade["reason"]]
        extra = f'<td>{trade["margin"]:,.2f}</td><td>{trade["funding_pnl"]:+,.4f}</td>'
    pnl = "—" if opening else f'{trade["realized_pnl"]:+,.2f}'
    when = trade["date"] + (f' {trade["hour_utc"]:02}:00' if "hour_utc" in trade else "")
    return f"""<tr><td>{when}</td><td>{escape(trade['symbol'])}</td>
    <td class="{color}">{side}</td><td>{reason} {tiers}</td><td>{trade['price']:,.8g}</td>
    <td>{trade['quantity']:.8g}</td><td>{trade['notional']:,.2f}</td>
    <td>{trade['fee']:,.4f}</td>{extra}<td>{pnl}</td></tr>"""


_CSS = """
*{box-sizing:border-box}body{margin:0;background:#f3f6f3;color:#172f2a;
font:15px/1.6 "Segoe UI","Microsoft YaHei",sans-serif;font-variant-numeric:tabular-nums}
main{max-width:1160px;margin:auto;padding:32px 22px}header,.row{display:flex;align-items:center;
justify-content:space-between;gap:12px;flex-wrap:wrap}header{font-weight:650;letter-spacing:.06em}
header b{background:#153f34;color:white;padding:5px 10px;border-radius:6px}header span{color:#715114}
h1{margin:25px 0 0;font-size:30px}h2{margin:0;font-size:19px}p{margin:6px 0;color:#536960}
section{background:white;border:1px solid #dce5de;border-radius:12px;padding:22px;margin:18px 0}
.stats{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:16px}
.stats div{color:#536960;font-size:14px}.stats strong{display:block;color:#172f2a;
font-size:clamp(18px,2.45vw,30px);overflow-wrap:anywhere;font-weight:600}
.stats strong.green,.green{color:#007555}.stats strong.red,.red{color:#ac3e37}
.minor{border-top:1px solid #e1e8e4;margin-top:18px;padding-top:16px}.minor strong{font-size:19px}
.scroll{overflow:auto}svg{display:block;width:100%;min-width:680px;margin-top:12px}
.legend{font-size:14px;color:#97631b}.legend span{margin-right:18px}
table{width:100%;border-collapse:collapse;text-align:right;white-space:nowrap;font-size:14px}
td,th{padding:10px 8px;border-bottom:1px solid #e1e8e4}th{background:#f3f6f3}
td:nth-child(-n+4),th:nth-child(-n+4){text-align:left}a{color:#00684e;text-underline-offset:4px}
footer{font-size:14px}footer a{margin-right:18px}footer p{margin-top:14px}
@media(max-width:720px){.stats{grid-template-columns:1fr 1fr}main,section{padding:14px}h1{font-size:24px}}
@media print{body{background:white}main{padding:0}section{break-inside:avoid}tr{break-inside:avoid}
table{font-size:10px}td,th{padding:5px 2px}svg{min-width:0}.scroll{overflow:visible}}
"""


def _report(summary, rows, trades):
    s, p = summary, summary["parameters"]
    source = _SOURCES[p["source"]]
    perp = p["market"] != "spot"
    title = _MARKETS[p["market"]] + (f' · {p["leverage"]} 倍逐仓' if perp else "")
    warmup_note = f"从 {p['candles_start']} 开始预热 {p['warmup_days']} 天。"
    if "warmup_days_by_symbol" in p:
        lengths = p["warmup_days_by_symbol"].values()
        warmup_note = f"各合约按可用历史分别预热 {min(lengths)} 至 {max(lengths)} 天。"
    comparison = "等权价格指数" if perp else "等权买入持有"
    enhanced = perp and p["rules"].get("strategy", {}).get("mode") == "enhanced"
    intraday = p.get("intraday_stops", False)
    interval = "小时" if intraday else "日"
    stop_note = "止损按 UTC 整点成交价开盘值复核，可能漏过小时内的价格变动。" if intraday else "未模拟盘中止损。"
    fill_note = "按小时开盘价模拟盘中退出。" if intraday else ""
    close_label = "平仓" if perp else "卖出"
    close_count = s["close_count"] if perp else s["sell_count"]
    extra_cols = "<th>初始保证金</th><th>持仓资金费净额</th>" if perp else ""
    extra_link = '<a href="funding.csv">资金费明细</a>' if perp else ""
    details = ""
    benchmark = "基准在首日开盘等额买入全部交易对，按相同买入成本持有至期末。"
    accounting = "卖出胜率和平均盈亏比按单笔卖出计算，分档止盈分别计数。"
    if perp:
        rates = (f"资金费采用 Bybit 历史结算费率，按对应{interval}线开盘价估算结算名义额。"
                 if p["source"] == "bybit" else "离线行情没有资金费率，本次假设资金费为零。")
        benchmark = "基准按首日开盘等额分配，跟踪不加杠杆的合约价格，忽略费用和资金费。"
        accounting = "平仓胜率含多空两向。已实现盈亏计入双边手续费与持仓资金费。滑点已反映在成交价中。"
        if enhanced:
            cap = p["limits_cfg"]
            extra_link += '<a href="hourly.csv">小时线</a><a href="signals.csv">技术信号</a>'
            title += " · 增强"
            filters = p["rules"]["strategy"]["filters"]
            factors = p["rules"]["strategy"]["factors"]
            strategy_note = f"""<p>新仓以已收盘日线判断方向，要求 ADX ≥ {filters['min_adx']:g}、量比 ≥ {filters['min_volume_ratio']:g}、ATR 占比小于 {_pct(filters['max_atr_pct'])}，且 4 小时趋势与 1 小时动量同向。按技术评分绝对值排序，不使用 AI 日报或事后新闻。</p>
<p>按每日更新的 {factors['atr_stop_multiplier']:g} 倍 ATR 计算止损距离，下限为 {_pct(factors['min_stop_pct'])}，最终受 {_pct(p['rules']['stop_loss']['hard_stop_pct'])} 硬止损约束。单笔价格风险预算为权益的 {_pct(p['rules']['strategy']['risk_fraction'])}，初始保证金上限为权益的 {_pct(p['margin_fraction'])}。跳空、滑点及退出限制可能使实际损失超过预算。日线方向变化时优先退出，本轮不反手。</p>
<p>单笔上限 {cap['max_order_usdt']:g} USDT，每日共 {cap['max_orders_per_day']:g} 笔、{cap['max_daily_usdt']:g} USDT。每笔开仓预留一笔同额减仓，当日同一合约最多尝试减仓一次。限额拦截退出 {s['blocked_exits']} 次，限额导致部分减仓 {s['partial_exits']} 次。</p>"""
        else:
            strategy_note = f"""<p>使用前 {WARMUP} 根已收盘日线。{FAST} 日均价和最新收盘价同在 {WARMUP} 日均价上方做多，同在下方做空，其他情况空仓。
方向改变或开盘逆向变动达到 {_pct(p['rules']['stop_loss']['hard_stop_pct'])} 时平仓，当轮不反手。每仓初始保证金按权益的 {_pct(p['margin_fraction'])} 计算，受可用余额和持仓上限约束。历史不足 {WARMUP} 根时保持空仓。基准策略未模拟自动交易的单笔和每日订单限额。</p>"""
        details = f"""<section><h2>合约损益与保证金 · USDT</h2>
<div class="stats minor"><div>平仓净收益<strong>{s['realized_pnl']:+,.2f}</strong></div>
<div>未平仓价差盈亏<strong>{s['unrealized_pnl']:+,.2f}</strong></div>
<div>资金费净额<strong>{s['funding_pnl']:+,.4f}</strong></div>
<div>滑点成本<strong>{s['slippage_cost']:,.4f}</strong></div></div>
<p>开多 {s['long_entries']} 次，开空 {s['short_entries']} 次，估算强平 {s['liquidations']} 次。
期末占用保证金 {s['final_margin']:,.2f}，收盘时最高占用 {s['peak_margin']:,.2f}。</p>
{strategy_note}
<p>{rates}正费率下多头支付、空头收取，表中正数为收入。UTC 零点先结算旧仓，再执行开盘交易。</p>
<p>按名义额的 {_pct(MAINTENANCE)} 估算维持保证金。每根{interval}线的最不利价格触及强平线时，假设先强平再处理该时段开盘后的资金费。
跳空按开盘价估算，平仓损失以逐仓保证金为限，开仓费与资金费另计。未模拟全仓、实际标记价格、风险分档或强平清算费用。</p></section>"""
    profit_color = "green" if s["total_return"] >= 0 else "red"
    sharpe, ratio = (f"{s[k]:.2f}" if s[k] is not None else "—" for k in ("sharpe", "profit_loss_ratio"))
    trade_rows = "".join(map(_trade_row, trades)) or f'<tr><td colspan="{11 if perp else 9}">本期未触发交易</td></tr>'
    return f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>FriesTrader · {title} · {source} · {s['start']} 至 {s['end']}</title><style>{_CSS}</style></head>
<body><main><header><b>FriesTrader</b><span>{source} · 模拟成交</span></header>
<h1>{title}日线策略回测</h1>
<p>{s['start']} 至 {s['end']} · {len(rows)} 个 UTC 自然日 · {escape(' / '.join(p['symbols']))}</p>
<section><div class="stats">
<div>期末权益 · USDT<strong>{s['final_equity']:,.2f}</strong></div>
<div>累计收益率<strong class="{profit_color}">{_pct(s['total_return'])}</strong></div>
<div>{comparison}收益率<strong>{_pct(s['benchmark_return'])}</strong></div>
<div>最大回撤<strong class="red">{_pct(s['max_drawdown'])}</strong></div></div>
<div class="stats minor"><div>年化收益率<strong>{_pct(s['annualized_return'])}</strong></div>
<div>夏普比率<strong>{sharpe}</strong></div><div>{close_label}胜率<strong>{_pct(s['win_rate'])}</strong></div>
<div>平均盈亏比<strong>{ratio}</strong></div></div></section>
<section><div class="row"><h2>每日权益 · USDT</h2>
<div class="legend"><span class="green">━ 日线策略</span>┄ {comparison}</div></div>
<div class="scroll">{_chart(rows, s['initial_cash'])}</div>
<p>初始资金 {s['initial_cash']:,.2f} USDT。{benchmark}</p>
<p>单边手续费 {_pct(p['fee_bps']/10000)}，单边滑点 {_pct(p['slippage_bps']/10000)}。累计手续费 {s['fees']:,.2f} USDT。</p></section>
{details}
<section><div class="row"><h2>模拟成交明细</h2>
<p>共 {s['trade_count']} 笔 · {close_label} {close_count} 笔 · 期末持仓 {s['open_positions']} 种</p></div>
<div class="scroll"><table><thead><tr><th>日期 · UTC</th><th>交易对</th><th>方向</th><th>触发原因</th>
<th>成交价</th><th>数量</th><th>成交额</th><th>手续费</th>{extra_cols}<th>已实现盈亏</th></tr></thead>
<tbody>{trade_rows}</tbody></table></div><p>金额单位为 USDT。{accounting}缺少样本时显示“—”。</p></section>
<footer><a href="summary.json">指标与参数</a><a href="candles.csv">完整日线</a>
<a href="equity.csv">每日权益</a><a href="trades.csv">成交明细</a>{extra_link}
<p>{warmup_note}开盘决策只使用往日已收盘行情和当日开盘价，按开盘价计入滑点和手续费。{fill_note}期末持仓按收盘价估值。回撤根据每日收盘权益高点计算。</p>
<p>年化按 365 天复利折算，短期结果可能被放大。夏普比率使用日收益率和零无风险利率。{stop_note}未模拟盘口深度、最小下单额或挂单部分成交。历史或虚构结果无法保证未来收益。</p>
</footer></main></body></html>"""


def _csv(path, fields, rows):
    with path.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields.split())
        writer.writeheader()
        writer.writerows(rows)


def run(args, rules, output_root):
    first, last = _period(args)
    if not math.isfinite(args.cash) or args.cash <= 0:
        raise ValueError("--cash 须为有限正数")
    if not all(0 <= bps < 10_000 for bps in (args.fee_bps, args.slippage_bps)):
        raise ValueError("--fee-bps 和 --slippage-bps 须大于等于 0 且小于 10000")
    symbols = args.symbols if args.symbols is not None else rules["universe"]["symbols"]
    rules = {**rules, "universe": {**rules["universe"], "symbols": symbols}}
    market = normalize_market(getattr(args, "market", "spot"))
    leverage = getattr(args, "leverage", 1)
    if market not in _MARKETS or type(leverage) is not int or not 1 <= leverage <= 3:
        raise ValueError("市场或杠杆设置无效，USDT 永续支持 1 至 3 倍杠杆")
    perp = market != "spot"
    if not perp and leverage != 1:
        raise ValueError("现货回测只支持 --leverage 1")
    mode = getattr(args, "strategy", None)
    intraday = getattr(args, "intraday_stops", False)
    hourly_csv = getattr(args, "hourly_csv", None)
    if not perp and (mode is not None or intraday or hourly_csv is not None):
        raise ValueError("仅永续回测支持 --strategy、--hourly-csv 和 --intraday-stops")
    enhanced = False
    if perp:
        if mode is not None:
            rules["strategy"] = {**rules.get("strategy", {}), "mode": mode}
        validate_controls(rules, market)
        enhanced = rules.get("strategy", {}).get("mode") == "enhanced"
    if not enhanced and (intraday or hourly_csv is not None):
        raise ValueError("--hourly-csv 和 --intraday-stops 仅支持 --strategy enhanced")
    if hourly_csv is not None and (args.csv is None or args.demo):
        raise ValueError("--hourly-csv 只能与 --csv 同用")
    if enhanced and args.csv is not None and hourly_csv is None:
        raise ValueError("增强 CSV 回测还需 --hourly-csv 指定 UTC 小时线")
    if enhanced:
        strategy = {"risk_fraction": DEFAULT_RISK, **rules["strategy"]}
        overrides = {key: getattr(args, key) for key in validate_filters()
                     if getattr(args, key, None) is not None}
        filters = validate_filters(strategy.get("filters"))
        strategy["filters"] = validate_filters({**filters, **overrides})
        strategy["factors"] = validate_factors(strategy.get("factors"))
        rules["strategy"] = strategy
        limits_cfg = replay_limits(getattr(args, "limits_cfg", None))
    else:
        if any(getattr(args, key, None) is not None for key in validate_filters()):
            raise ValueError("技术过滤参数仅支持增强永续回测")
        limits_cfg = None
    warmup = (DAILY_HISTORY if enhanced else WARMUP) if perp else warmup_days(rules)
    if warmup > (first - date(1970, 1, 1)).days:
        raise ValueError(f"--start 之前的历史数据不足 {warmup} 天，无法预热")
    since = first - timedelta(days=warmup)
    source = "demo" if args.demo else "csv" if args.csv is not None else "bybit"
    funding = None
    if args.demo:
        bars = _synthetic(symbols, since, last)
    elif perp:
        bars = load_bars(symbols, since.isoformat(), last.isoformat(), csv_path=args.csv,
                         market=market, required_from=first.isoformat())
        since = min(date.fromisoformat(bars[s][0]["date"]) for s in symbols)
        warmup = (first - since).days
        if source == "bybit":
            from scripts.market_data import load_funding
            funding = load_funding(symbols, first.isoformat(), last.isoformat(), market=market)
            if any(not funding.get(symbol) for symbol in symbols):
                raise ValueError("缺少历史资金费率，无法完成在线回测")
    else:
        bars = load_bars(symbols, since.isoformat(), last.isoformat(), csv_path=args.csv)
    hourly = None
    if enhanced:
        hour_start = first - timedelta(days=math.ceil(INTRADAY_HISTORY * 4 / 24))
        if args.demo:
            hourly = _synthetic_hours(bars, hour_start)
        elif hourly_csv is not None:
            hourly = load_hourly_csv(hourly_csv, symbols, hour_start.isoformat(), last.isoformat())
        else:
            hourly = {s: load_hourly(s, hour_start.isoformat(), last.isoformat()) for s in symbols}
    result = simulate(rules, bars, first.isoformat(), last.isoformat(), args.cash,
                      args.fee_bps / 10_000, args.slippage_bps / 10_000,
                      market=market, leverage=leverage, funding=funding, hourly=hourly,
                      limits_cfg=limits_cfg, intraday_stops=intraday)
    summary, rows, trades = result["summary"], result["equity"], result["trades"]
    summary["parameters"] = {
        "market": market, "leverage": leverage, "source": source, "symbols": symbols,
        "fee_bps": args.fee_bps, "slippage_bps": args.slippage_bps,
        "warmup_days": warmup, "candles_start": since.isoformat(), "rules": rules,
    }
    if perp:
        warmups = {s: (first - date.fromisoformat(bars[s][0]["date"])).days for s in symbols}
        if len(set(warmups.values())) > 1:
            summary["parameters"]["warmup_days_by_symbol"] = warmups
        summary["parameters"].update(
            funding_source="historical" if funding is not None else "assumed_zero",
            settlement_price_proxy="hourly_open" if intraday else "daily_open", maintenance_margin_rate=MAINTENANCE,
            margin_fraction=min(MARGIN_FRACTION, rules["position_sizing"]["max_position_pct_of_account"]),
            fast_days=FAST, slow_days=WARMUP,
        )
        if enhanced:
            summary["parameters"].update(intraday_stops=intraday, hourly_start=hour_start.isoformat(),
                                         limits_cfg=limits_cfg, ai_report_used=False)
        summary["positions"] = result["positions"]
    parent = output_root / "backtests" / market
    parent.mkdir(parents=True, exist_ok=True)
    target = parent / datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S-%fZ")
    # Publish only complete runs. No existing reports or paper state are overwritten.
    with tempfile.TemporaryDirectory(dir=parent) as staging:
        folder = Path(staging)
        (folder / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, allow_nan=False, indent=2)
                                             + "\n", encoding="utf-8")
        if perp:
            _csv(folder / "equity.csv", "date cash wallet margin equity unrealized_pnl exposure "
                 "drawdown benchmark entries_halted", rows)
            time_column = "hour_utc " if intraday else ""
            _csv(folder / "trades.csv", "date " + time_column + "symbol action direction side reason price quantity notional "
                 "margin fee slippage_cost price_pnl funding_pnl loss_cap_credit realized_pnl", trades)
            _csv(folder / "funding.csv", "date timestamp_ms symbol rate price_proxy signed_quantity funding_pnl",
                 result["funding"])
            if enhanced:
                _csv(folder / "hourly.csv", "symbol time_ms open high low close volume turnover",
                     ({"symbol": s, **bar} for s in symbols for bar in hourly[s]))
                _csv(folder / "signals.csv", "date symbol direction score entry regime atr adx stop_fraction reason "
                     "rsi14 macd macd_signal macd_histogram bb_upper bb_middle bb_lower volume_ratio trend_4h momentum_1h",
                     result["signals"])
        else:
            _csv(folder / "equity.csv", "date cash equity drawdown benchmark", rows)
            _csv(folder / "trades.csv", "date symbol side reason price quantity notional fee realized_pnl tiers", trades)
        extra = {"market": market} if perp else {}
        _csv(folder / "candles.csv", ("market " if perp else "") + "symbol date open high low close volume turnover",
             ({**extra, "symbol": symbol, **bar} for symbol in symbols for bar in bars[symbol]))
        (folder / "report.html").write_text(_report(summary, rows, trades), encoding="utf-8")
        folder.rename(target)
    if not sys.stdout.isatty() and hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    def percentage(metric):
        value = summary[metric]
        return signed_value(_pct(value), value)

    print(f"{paint(_SOURCES[source], 'heading')} | {market_label(market, _MARKETS[market])} | "
          f"{first} 至 {last} UTC | {paint('模拟成交')} {summary['trade_count']} 笔")
    benchmark_label = "等权价格指数" if perp else "等权持有"
    equity = highlight(f"{summary['final_equity']:,.2f} USDT", "amount")
    print(f"{paint('期末权益')} {equity} | {paint('收益率')} {percentage('total_return')} | "
          f"{paint(benchmark_label, 'info')} {percentage('benchmark_return')} | "
          f"{paint('最大回撤', 'warning')} {percentage('max_drawdown')}")
    if perp:
        if enhanced:
            cadence = "整点复核止损" if intraday else "每日开盘复核止损"
            blocked, partial = summary["blocked_exits"], summary["partial_exits"]
            print(f"{paint('增强策略', 'heading')} | {paint(cadence, 'info')} | {paint('未使用 AI 日报', 'secondary')} "
                  f"| {paint('限额阻止退出', 'warning')} {highlight(f'{blocked} 次', 'risk' if blocked else 'neutral')} "
                  f"| {paint('部分减仓', 'warning')} {highlight(f'{partial} 次', 'cost' if partial else 'neutral')}")
        rates = "历史费率估算" if funding is not None else "离线假设为零"
        net = signed_value(f"{summary['funding_pnl']:+,.4f} USDT", summary["funding_pnl"])
        multiple = highlight(f"{leverage} 倍", "leverage")
        print(f"{multiple}{paint('逐仓', 'info')} | {paint('开多', 'success')} {summary['long_entries']} 次，"
              f"{paint('开空', 'error')} {summary['short_entries']} 次 | "
              f"{paint('估算强平', 'warning')} {summary['liquidations']} 次 | "
              f"{paint('资金费净额')} {net}（{rates}）")
    print(f"{paint('回测报告', 'success')} {target / 'report.html'}")
    return target
