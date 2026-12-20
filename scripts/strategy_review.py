"""Read-only comparison of two exported USDT perpetual backtests."""
import csv
from datetime import date, timedelta
from itertools import groupby
import json
import math
from pathlib import Path
from statistics import fmean

from scripts.backtest_engine import _summary
from scripts.market_rules import valid_symbols
from scripts.terminal import action_label, highlight, paint, signed_value


def _rows(folder, filename):
    with (folder / filename).open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream, strict=True)
        if not reader.fieldnames or len(set(reader.fieldnames)) != len(reader.fieldnames):
            raise ValueError(f"{filename} 表头无效")
        for row in reader:
            if None in row or None in row.values():
                raise ValueError(f"{filename} 行列不完整")
            yield row


def _number(value):
    number = float(value)
    if isinstance(value, bool) or not math.isfinite(number):
        raise ValueError("回测数据须为有限数值")
    return number


def _settings(folder, expected):
    s = json.loads((folder / "summary.json").read_text(encoding="utf-8-sig"))
    p = s["parameters"]
    if s.get("market") != "linear" or p["market"] != "linear":
        raise ValueError("仅支持 USDT 永续回测对照")
    rules = p["rules"]
    if rules.get("strategy", {}).get("mode", "legacy") != expected:
        raise ValueError("请依次提供原版（legacy）和增强版（enhanced）的回测目录")
    if p.get("ai_report_used"):
        raise ValueError("仅支持未使用 AI 日报的历史回测")
    if p.get("intraday_stops") or p["settlement_price_proxy"] != "daily_open":
        raise ValueError("请使用按日检查止损和估算资金费的回测，关闭 --intraday-stops")
    if (p["source"] not in ("demo", "csv", "bybit")
            or p["funding_source"] != ("historical" if p["source"] == "bybit" else "assumed_zero")
            or not valid_symbols(p["symbols"]) or set(p["symbols"]) != set(rules["universe"]["symbols"])
            or s["leverage"] != p["leverage"] or _number(s["initial_cash"]) <= 0):
        raise ValueError("回测行情来源、资金费、标的、杠杆或初始资金配置无效")
    return s


def _inputs(folder, s):
    """Ignore only extra enhanced warm-up days and position-dependent funding fields."""
    p = s["parameters"]
    first, last = date.fromisoformat(s["start"]), date.fromisoformat(s["end"])
    start = first - timedelta(days=p["slow_days"])
    candles = {}
    for row in _rows(folder, "candles.csv"):
        day = date.fromisoformat(row["date"])
        if day < start:
            continue
        key = row["symbol"], day
        if row["market"] != "linear" or key in candles or key[0] not in p["symbols"] or day > last:
            raise ValueError("回测日线重复或标的、日期无效")
        candles[key] = tuple(_number(row[k]) for k in ("open", "high", "low", "close", "volume", "turnover"))
    for symbol in p["symbols"]:
        days = p.get("warmup_days_by_symbol", {}).get(symbol, p["warmup_days"])
        if any((symbol, first + timedelta(days=i)) not in candles
               for i in range(-min(days, p["slow_days"]), (last - first).days + 1)):
            raise ValueError("回测日线缺失")
    funding, payments = [], []
    for r in _rows(folder, "funding.csv"):
        funding.append((r["date"], r["symbol"], int(r["timestamp_ms"]),
                        _number(r["rate"]), _number(r["price_proxy"])))
        payments.append(_number(r["funding_pnl"]))
    if (bool(funding) != (p["funding_source"] == "historical")
            or not math.isclose(math.fsum(payments), _number(s["funding_pnl"]), abs_tol=1e-10)):
        raise ValueError("资金费明细与行情来源不符")
    return candles, funding


def _quarters(equity, initial):
    def quarter(row):
        day = date.fromisoformat(row["date"])
        return f"{day.year}-Q{(day.month - 1) // 3 + 1}"

    for name, rows in groupby(equity, quarter):
        peak, drawdown = initial, 0
        for count, row in enumerate(rows, 1):
            value = row["equity"]
            peak = max(peak, value)
            drawdown = min(drawdown, value / peak - 1)
        yield name, count, value / initial - 1, drawdown
        initial = value


def _metrics(folder, s):
    first, last = date.fromisoformat(s["start"]), date.fromisoformat(s["end"])
    initial = peak = s["initial_cash"]
    equity = []
    for i, row in enumerate(_rows(folder, "equity.csv")):
        value = _number(row["equity"])
        exposure = _number(row["exposure"])
        if value <= 0 or exposure < 0 or row["date"] != (first + timedelta(days=i)).isoformat():
            raise ValueError("每日权益无效或日期不连续")
        peak = max(value, peak)
        equity.append(dict(date=row["date"], equity=value, benchmark=_number(row["benchmark"]),
                           drawdown=value / peak - 1, exposure=exposure))
    if not equity or len(equity) != (last - first).days + 1:
        raise ValueError("每日权益未覆盖回测区间")
    trades = list(_rows(folder, "trades.csv"))
    for row in trades:
        if (row["action"] not in ("open", "close") or row["direction"] not in ("long", "short")
                or row["symbol"] not in s["parameters"]["symbols"]
                or not first <= date.fromisoformat(row["date"]) <= last):
            raise ValueError("成交记录与回测参数不符")
        for key in ("fee", "slippage_cost", "notional", "realized_pnl"):
            row[key] = _number(row[key])
            if key != "realized_pnl" and row[key] < 0:
                raise ValueError("手续费、滑点成本和成交额不能为负")
    # Use the replay engine's exact Sharpe, win-rate and profit/loss definitions.
    metrics = _summary(equity, trades, initial, s["open_positions"])
    metrics["close_count"] = metrics.pop("sell_count")
    metrics["slippage_cost"] = math.fsum(r["slippage_cost"] for r in trades)
    metrics["realized_pnl"] = math.fsum(r["realized_pnl"] for r in trades if r["action"] == "close")
    for side in ("long", "short"):
        metrics[side + "_entries"] = sum(t["direction"] == side and t["action"] == "open" for t in trades)
    for key, value in metrics.items():
        if key not in ("start", "end") and value != s[key] and (
                value is None or s[key] is None or not math.isclose(value, _number(s[key]), abs_tol=1e-10)):
            raise ValueError(f"回测摘要与权益或成交明细不符（{key}）")
    metrics["funding_pnl"] = _number(s["funding_pnl"])
    metrics["cost"] = metrics["fees"] + metrics["slippage_cost"] - metrics["funding_pnl"]
    metrics["turnover"] = math.fsum(t["notional"] for t in trades) / fmean(r["equity"] for r in equity)
    metrics["exposure"] = fmean(r["exposure"] / r["equity"] for r in equity)
    for side in ("long", "short"):
        closes = [t["realized_pnl"] for t in trades if t["action"] == "close" and t["direction"] == side]
        metrics[side + "_closes"] = len(closes)
        metrics[side + "_pnl"] = math.fsum(closes)
        metrics[side + "_wins"] = sum(x > 0 for x in closes) / len(closes) if closes else None
    return metrics, list(_quarters(equity, initial))


def _metric_value(key, text, value, *, delta=False):
    """Colour the change by its meaning. Larger costs and deeper losses are adverse."""
    if value is None:
        return highlight(text, "neutral")
    if key in ("fees", "slippage_cost", "cost"):
        return signed_value(text, -value) if delta else highlight(text, "cost")
    if key in ("total_return", "max_drawdown", "sharpe") or key.endswith("_pnl"):
        return signed_value(text, value)
    if delta and (key in ("win_rate", "profit_loss_ratio") or key.endswith("_wins")):
        return signed_value(text, value)
    return text


def _render(first, second, left, right, *, terminal):
    a, q1 = left
    b, q2 = right
    p = first["parameters"]
    q = second["parameters"]
    caps = q["limits_cfg"]
    source = {"demo": "虚构行情", "csv": "本地 CSV", "bybit": "Bybit 主网公开行情"}[p["source"]]

    def title(text):
        return paint(text, "heading") if terminal else text

    symbols = " / ".join(p["symbols"])
    if terminal:
        symbols = paint(symbols, "symbol")
    lines = [title("# USDT 永续策略回测对照"), "",
             f"{first['start']} 至 {first['end']}（UTC） · {source} · {symbols}",
             f"初始资金 {first['initial_cash']:,.2f} USDT，杠杆 {p['leverage']} 倍，"
             f"单边手续费 {p['fee_bps']:g} 基点，滑点 {p['slippage_bps']:g} 基点。",
             "", f"增强版每笔风险预算为权益的 {q['rules']['strategy']['risk_fraction']:.2%}，"
             f"单笔上限 {caps['max_order_usdt']:g} USDT，每日上限 {caps['max_daily_usdt']:g} USDT、"
             f"{caps['max_orders_per_day']:g} 笔。限额阻止退出 {second['blocked_exits']} 次，"
             f"部分减仓 {second['partial_exits']} 次。", "",
             title("| 指标 | 原版 legacy | 增强版 enhanced | 增强版减原版 |"), "|---|---:|---:|---:|"]

    def metric(key, label, fmt=",.2f"):
        x, y = a[key], b[key]
        pair = ["—" if v is None else format(v, fmt) for v in (x, y)]
        delta = "—"
        change = y - x if x is not None and y is not None else None
        if change is not None:
            delta = f"{100 * change:+.2f} 个百分点" if fmt == ".2%" else format(change, "+" + fmt)
        if terminal:
            pair = [_metric_value(key, text, value) for text, value in zip(pair, (x, y))]
            delta = _metric_value(key, delta, change, delta=True)
        lines.append(f"| {label} | {pair[0]} | {pair[1]} | {delta} |")

    metric("total_return", "累计净收益率", ".2%")
    metric("realized_pnl", "平仓净盈亏")
    metric("max_drawdown", "最大回撤", ".2%")
    metric("sharpe", "年化夏普比率")
    metric("win_rate", "平仓胜率", ".2%")
    metric("profit_loss_ratio", "平均盈亏比")
    metric("trade_count", "成交笔数", "d")
    metric("exposure", "日均持仓总额占权益比例", ".2%")
    metric("turnover", "双边换手倍数")
    metric("fees", "手续费")
    metric("slippage_cost", "滑点成本")
    metric("funding_pnl", "资金费净收入")
    metric("cost", "交易净成本")
    for side, label in (("long", "多仓"), ("short", "空仓")):
        if terminal:
            label = action_label(side, label)
        metric(side + "_entries", label + "开仓笔数", "d")
        metric(side + "_closes", label + "平仓笔数", "d")
        metric(side + "_wins", label + "平仓胜率", ".2%")
        metric(side + "_pnl", label + "平仓净盈亏")
    lines.extend(["", title("## 自然季度表现"), "",
                  title("| 季度 | 天数 | 原版净收益率 | 增强版净收益率 | 收益差（百分点） | 原版最大回撤 | 增强版最大回撤 |"),
                  "|---|---:|---:|---:|---:|---:|---:|"])
    for (name, count, r1, d1), (_, _, r2, d2) in zip(q1, q2):
        cells = [f"{r1:.2%}", f"{r2:.2%}", f"{(r2-r1)*100:+.2f}", f"{d1:.2%}", f"{d2:.2%}"]
        if terminal:
            cells = [signed_value(text, value) for text, value in zip(cells, (r1, r2, r2-r1, d1, d2))]
        lines.append(f"| {name} | {count} | {' | '.join(cells)} |")
    lines.extend(["", "金额单位为 USDT。净收益含未平仓估值、手续费、滑点和资金费，交易净成本为手续费与滑点之和减资金费净收入。"
                  "双边换手倍数为开平仓总成交额除以日均收盘权益。部分平仓按成交笔数统计，缺少样本的指标以“—”表示。",
                  "", "季度以期初权益重新计算收益和回撤，首尾季度可能不足整季。增强版另含小时线确认、风险预算和交易额度限制。"
                  "对照反映整套策略差异，未使用实时 AI 日报。历史和虚构结果均不能保证未来收益。"])
    return "\n".join(lines)


def compare(baseline: Path, candidate: Path, *, terminal=False) -> str:
    """Return plain Markdown unless the caller explicitly requests terminal display."""
    try:
        a, b = _settings(baseline, "legacy"), _settings(candidate, "enhanced")
        p, q = a["parameters"], b["parameters"]
        for left, right, keys in (
                (a, b, ("start", "end", "initial_cash", "leverage")),
                (p, q, ("source", "funding_source", "fee_bps", "slippage_bps", "maintenance_margin_rate",
                        "margin_fraction", "fast_days", "slow_days")),
                (p["rules"], q["rules"], ("position_sizing", "stop_loss", "loss_limits"))):
            for key in keys:
                if left[key] != right[key]:
                    raise ValueError(f"两份回测参数不一致（{key}）")
        if set(p["symbols"]) != set(q["symbols"]):
            raise ValueError("两份回测标的不一致")
        if _inputs(baseline, a) != _inputs(candidate, b):
            raise ValueError("回测日线或资金费数据不一致")
        return _render(a, b, _metrics(baseline, a), _metrics(candidate, b), terminal=terminal)
    except (OSError, csv.Error, KeyError, TypeError, AttributeError, OverflowError) as exc:
        raise ValueError(f"请提供完整的永续回测报告目录（{exc}）") from exc
