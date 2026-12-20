"""Daily orders. Paper proposals never feed the order gateway."""
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, localcontext
import math
import time

from scripts import live_ledger as ledger, project_config, us_close
from scripts.live_ledger import amount, require
from scripts.market_rules import load_rules as load_market_rules, storage_market, valid_symbols
from scripts.markets import LEGACY_PERPS, MARKETS
from scripts.market_data import InsufficientHistory, MarketUnavailable, load_bars, public_get
from scripts.networks import validate_network
from scripts.spot_preview import size_order
from scripts.strategy import decide, warmup_days
from scripts.terminal import action_label, error_text, highlight, market_label, network_label, pad_cell, paint


def utcnow():
    return datetime.now(timezone.utc)


# Share one submission lock across all products but avoid scheduling simultaneous wake-ups.
DAILY_MINUTE = {"spot": 1, "linear": 3}
POLL_SECONDS = 5 * 60


class ExpiredCycle(ValueError):
    """The next Demo check can start from fresh prices and a new UTC day."""


def check_day(today):
    if utcnow().date() != today:
        raise ExpiredCycle("UTC 日期已变更，已停止本轮交易。")


# Keep strategy reasons and rejected plan notes stable in records and model inputs.
_REASONS = {
    "momentum": "动量买入",
    "stop_loss": "触发止损",
    "trailing_stop": "触发移动止损",
    "trend_exit": "趋势结束，退出",
    "take_profit": "触发止盈",
    "Pair is not in auto.json.": "不在自动交易白名单中",
    "Already attempted this symbol today.": "今日已尝试交易该标的",
    "Daily order count reached.": "已达到每日订单数量上限",
    "Order or daily USDT limit exceeded.": "超出单笔或每日 USDT 限额",
    "Insufficient strategy cash.": "策略可用资金不足",
}


def reason_text(reason):
    return _REASONS[reason] if reason in _REASONS else error_text(reason)


def show_skipped(label, symbol, error):
    detail = error_text(error).removeprefix(symbol + " ")
    print(f"{paint(label, 'warning')} {paint(symbol, 'symbol')} | {detail}")


def settings(state, market="spot", *, migrate=False):
    market = storage_market(market)
    path = state / "auto.json"
    require(project_config.available(path), f"缺少 {path}，请运行 python friestrader.py init。")
    cfg = project_config.section(path)
    limits = {"allocation_usdt", "max_order_usdt", "max_daily_usdt", "max_spread_bps"}
    fields = limits | {"network", "enabled", "symbols", "max_orders_per_day"}
    if market != "spot":
        fields |= {"market", "leverage"}
        require(isinstance(cfg, dict) and cfg.get("market") == market
                and type(cfg.get("leverage")) is int and 1 <= cfg["leverage"] <= 3,
                "请检查 linear.auto 中的永续市场和杠杆，杠杆须为 1 至 3 的整数。")
    require(isinstance(cfg, dict) and set(cfg) == fields and type(cfg["enabled"]) is bool,
            f"请检查 {market}.auto 的字段、网络和 enabled 开关。")
    if cfg["network"] == "testnet":
        require(migrate is True, f"{path} 仍使用旧测试网，请运行 python friestrader.py init 迁移到 Demo 模拟盘。")
        cfg.update(network="demo", enabled=False)
    validate_network(cfg["network"])
    # Resolve the empty-array opt-in on every read, including pre-submit and daily checks.
    # Keep the source in the snapshot so switching modes also stops an in-flight cycle.
    cfg["inherit_symbols"] = cfg["symbols"] == []
    if cfg["inherit_symbols"]:
        rules = load_market_rules(state / "risk_rules.json", market)
        cfg["symbols"] = rules["universe"]["symbols"].copy()
    require(valid_symbols(cfg["symbols"]), f"请在 {market}.auto.symbols 中填写不重复的 USDT 交易对，或用 [] 跟随全部自选。")
    require(type(cfg["max_orders_per_day"]) is int and cfg["max_orders_per_day"] > 0,
            "每日订单上限 max_orders_per_day 必须为正整数。")
    for name in limits:
        value = cfg[name]
        require(type(value) in (int, float) and math.isfinite(value) and value > 0, f"{name} 必须为正数。")
        cfg[name] = Decimal(str(value))
    require(cfg["max_order_usdt"] <= cfg["max_daily_usdt"] <= cfg["allocation_usdt"]
            and cfg["max_spread_bps"] < 10000, "请检查单笔限额、每日限额和最大价差。")
    return cfg


def market_item(path, symbol, network):
    result = public_get("/v5/market/" + path, {"category": "spot", "symbol": symbol}, network=network)
    items = result.get("list")
    require(result.get("category") == "spot" and isinstance(items, list) and len(items) == 1
            and isinstance(items[0], dict) and items[0].get("symbol") == symbol,
            f"{symbol} 的 Bybit 现货 {path} 数据无效。")
    return items[0]


def quote(symbol, held, cfg):
    item = market_item("tickers", symbol, cfg["network"])
    bid, ask = amount(item.get("bid1Price")), amount(item.get("ask1Price"))
    require(bid <= ask and (ask - bid) * 10000 <= bid * cfg["max_spread_bps"],
            f"{symbol} 买卖价倒挂或价差过大。")
    return bid if held else ask


def prepare(signal, instrument, price, holdings, book, day):
    symbol, side = signal["symbol"], signal["side"]
    require(instrument.get("symbol") == symbol and (side == "sell") == (symbol in holdings),
            "交易信号与交易对或策略持仓不符。")
    if side == "buy":
        size = {"amount": Decimal(str(signal["amount"]))}
    else:
        held = holdings[symbol]["quantity"]
        # Do not lose one lot to a float round trip on a full exit.
        quantity = held if not signal["tiers"] else min(held, Decimal(str(signal["quantity"])))
        size = {"quantity": format(quantity, "f")}
    order = size_order(instrument, side, format(price, "f"), **size, limit=True)
    lot = instrument["lotSizeFilter"]
    amount(lot.get("quotePrecision"))
    return dict(date=day, symbol=symbol, side=side.title(), price=order["price"], qty=order["quantity"],
                base_step=lot["basePrecision"], quote_step=lot["quotePrecision"], reason=signal["reason"],
                tiers=signal["tiers"], orderLinkId=ledger.link_id(book["keyId"], day, symbol))


def check_limits(book, row, cfg, cash, planned, *, repeat=False):
    require(row["symbol"] in cfg["symbols"], "Pair is not in auto.json.")
    attempts = [r for r in book["orders"] if r["date"] == row["date"]] + planned
    prior = [r for r in attempts if r["symbol"] == row["symbol"]]
    if prior:
        require(repeat and len(prior) == 1 and row.get("reduceOnly") is True
                and prior[0].get("reduceOnly") is False, "Already attempted this symbol today.")
        row["orderLinkId"] = ledger.attempt_id(book, row, prior[0])
    require(len(attempts) < cfg["max_orders_per_day"], "Daily order count reached.")
    notional = amount(row["price"]) * amount(row["qty"])
    used = sum(amount(r["price"]) * amount(r["qty"]) for r in attempts)
    require(notional <= cfg["max_order_usdt"] and used + notional <= cfg["max_daily_usdt"],
            "Order or daily USDT limit exceeded.")
    if row["side"] == "Buy" and "reduceOnly" not in row:
        require(notional <= cash, "Insufficient strategy cash.")
    return notional


def check_active(state, cfg, rules, load_rules, network, today):
    require(cfg["enabled"] and network == cfg["network"], "spot.auto 未启用下单或网络不匹配。")
    require(not (state / "AUTO_STOP").exists(), "检测到 AUTO_STOP，已禁止下单。")
    require(settings(state) == cfg and load_rules(state / "risk_rules.json") == rules,
            "配置已变更，已停止本轮交易。")
    check_day(today)


def show_cycle_header(network, day, private, market, leverage=None):
    network_tag = network_label(f"[{network.upper()}]")
    mode = paint("提交订单", "warning") if private else paint("公开预览", "info")
    multiplier = "" if leverage is None else " " + highlight(f"{leverage}倍", "leverage")
    print(f"{network_tag} {day} UTC | {mode} | {market_label(market)}{multiplier} 限价 IOC", flush=True)


def order_values(row, value, *, widths=(0, 0, 0)):
    quantity = highlight(str(row["qty"]), "quantity")
    price = highlight(str(row["price"]), "price")
    notional = highlight(f"{value:f} USDT", "amount")
    qty, limit, total = (pad_cell(text, width, right=True)
                         for text, width in zip((quantity, price, notional), widths))
    return f"{qty} @ {limit} | {total}"


def ready_for_cycle(book, today, *, repeat):
    """The daily marker never replaces per-order deduplication in the Demo loop."""
    last = book["last_cycle"]
    require(not last or date.fromisoformat(last) <= today, "账本日期晚于今天。")
    if last == today.isoformat() and not repeat:
        print(paint("今日已处理", "info"), "按 UTC 日期计算，本轮不再下单。")
        return False
    return True


def cycle(state, cfg, rules, load_rules, network, *, repeat=False):
    require(not repeat or network == "demo", "轮询仅支持 --submit demo。")
    today = utcnow().date()
    day = today.isoformat()
    private = network is not None
    if private:
        check_active(state, cfg, rules, load_rules, network, today)
    network = validate_network(cfg["network"])
    symbols = cfg["symbols"]
    require(set(symbols) <= set(rules["universe"]["symbols"]), "自动交易白名单只能包含 spot.risk_rules 中的自选交易对。")
    strategy_rules = {**rules, "universe": {**rules["universe"], "symbols": symbols}}
    days = warmup_days(strategy_rules)
    path = state / f"auto-{network}.json"
    book = ledger.load_book(path, network, cfg["allocation_usdt"], private=private)
    show_cycle_header(network, day, private, "spot")
    if private:
        ledger.sync(path, book)
        check_day(today)
        if not ready_for_cycle(book, today, repeat=repeat):
            return
    cash, holdings, daily, weekly = ledger.portfolio(book, today)
    require(set(holdings) <= set(symbols), "无法从白名单移除仍有持仓的交易对。")
    # The US equity screen cannot change spot signals. Do not delay existing exits.
    us_close.start(state, today)
    bars = {}
    for symbol in symbols:
        first = today - timedelta(days=days)
        if symbol in holdings:
            first = min(first, date.fromisoformat(holdings[symbol]["entry_date"]))
        try:
            bars.update(load_bars([symbol], first.isoformat(), (today - timedelta(days=1)).isoformat(),
                                  network=network))
        except InsufficientHistory as exc:
            if symbol in holdings:
                raise
            show_skipped("跳过未持仓交易对", symbol, exc)
    require(bars, "所有交易对的日线数据均不足，本轮不下单。")
    symbols = list(bars)
    strategy_rules["universe"]["symbols"] = symbols
    started = time.monotonic()
    prices = {s: quote(s, s in holdings, cfg) for s in symbols}
    positions = {s: dict(p, quantity=float(p["quantity"]), average_cost=float(p["average_cost"]))
                 for s, p in holdings.items()}
    signals = decide(strategy_rules, bars, positions, float(cash), {s: float(v) for s, v in prices.items()},
                     float(daily), float(weekly), float(cfg["allocation_usdt"]))
    if not signals:
        print(paint("没有符合条件的订单。", "info"))
    planned = []
    for signal in signals:
        symbol = signal["symbol"]
        instrument = market_item("instruments-info", symbol, network)
        try:
            row = prepare(signal, instrument, prices[symbol], holdings, book, day)
            value = check_limits(book, row, cfg, cash, planned)
        except ValueError as exc:
            print(f"{paint(symbol, 'symbol')} {action_label(signal['side'])} {paint('跳过', 'warning')} "
                  f"| {reason_text(signal['reason'])} | {reason_text(str(exc))}")
            continue
        print(f"{paint(symbol, 'symbol')} {action_label(row['side'])} {order_values(row, value)} "
              f"| {reason_text(row['reason'])}", flush=True)
        if not private:
            planned.append(row)
            if row["side"] == "Buy":
                cash -= value
            continue
        ledger.check_funds(book, row)
        # Keep the original limit; a changed market can only improve the fill or cancel it.
        latest = quote(symbol, symbol in holdings, cfg)
        if (latest > prices[symbol] if row["side"] == "Buy" else latest < prices[symbol]):
            print(f"{paint(symbol, 'symbol')} {action_label(signal['side'])} {paint('跳过', 'warning')} "
                  "| 最新报价超出 IOC 限价。")
            continue
        require(abs(latest - prices[symbol]) * 10000 <= prices[symbol] * cfg["max_spread_bps"],
                f"{symbol} 复核期间价格变化过大，已停止后续下单。")
        if time.monotonic() - started >= 60:
            raise ExpiredCycle("策略报价已过期，已停止后续下单。")
        check_active(state, cfg, rules, load_rules, network, today)
        # Keep the daily marker and reserve each intent before the POST, even on timeout.
        book["last_cycle"] = day
        ledger.submit(path, book, row)
        check_day(today)
        cash, holdings, _, _ = ledger.portfolio(book, today)
    if private and book["last_cycle"] != day:
        check_active(state, cfg, rules, load_rules, network, today)
        book["last_cycle"] = day
        ledger.save(path, book)
    elif not private:
        print(paint("仅预览，", "info") + "未访问私人账户，也未下单。")


def run_cycles(args, root, state, market, load_rules, run_lock, execute):
    repeat = getattr(args, "continuous", False)
    cfg = rules = None
    rules_path = state / "risk_rules.json"

    def stopped():
        if ((root / "AUTO_STOP").exists() or settings(state, market) != cfg
                or load_rules(rules_path) != rules):
            print(paint("已停止", "warning"), "检测到 AUTO_STOP 或配置变更。")
            return True
        return False

    if repeat:
        print(paint("Demo 持续模拟", "heading"), "| 每 5 分钟检查一次 | 按 Ctrl+C 停止", flush=True)
        anchor = time.monotonic()
    pending = None
    while True:
        with run_lock():
            if cfg is None:
                cfg = settings(state, market)
                rules = load_rules(rules_path)
            elif stopped():
                return
            try:
                options = dict(defer=True, pending=pending) if market == "linear" else {}
                pending = execute(state, cfg, rules, load_rules, args.submit, repeat=repeat, **options)
            except (MarketUnavailable, ledger.ReadUnavailable, ExpiredCycle) as exc:
                # Never catch uncertain POSTs, failed settlement or account/config errors.
                if not repeat:
                    raise
                pending = None
                print(paint("本轮中止", "warning"), error_text(exc), "下轮重新检查。", flush=True)

        if pending is not None:
            # Re-enter through every account and settings check after releasing the lock.
            pending[1].result()
            continue
        if repeat:
            # Anchor to start times. Slow cycles skip missed slots, never batch old orders.
            now = time.monotonic()
            delay = POLL_SECONDS - (now - anchor) % POLL_SECONDS
            due = now + delay
            wake = utcnow() + timedelta(seconds=delay)
        elif args.daily:
            wake = (utcnow() + timedelta(days=1)).replace(
                hour=0, minute=DAILY_MINUTE[market], second=0, microsecond=0)
        else:
            return
        print(f"{paint('下次运行', 'info')} {wake.isoformat(timespec='seconds')} | "
              "按 Ctrl+C 或创建 .friestrader/AUTO_STOP 即可停止。", flush=True)
        report_day = utcnow().date()
        while True:
            remaining = due - time.monotonic() if repeat else (wake - utcnow()).total_seconds()
            if remaining <= 0:
                break
            if stopped():
                return
            now = utcnow()
            if now.date() != report_day:
                report_day = now.date()
                us_close.start(root, report_day)
            midnight = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
            time.sleep(min(remaining, 30, (midnight - now).total_seconds()))


def run(args, state, load_rules, run_lock):
    inspect = getattr(args, "check_positions", None)
    adjust = getattr(args, "sync_leverage", None)
    for network in (args.submit, args.sync, inspect, adjust):
        if network is not None:
            validate_network(network)
    market = getattr(args, "market", "spot")
    require(market in MARKETS, "请使用 --market spot 或 --market linear。")
    root = state
    execute, reconstruct = cycle, ledger.portfolio
    if market == "linear":
        from scripts.perp_trade import cycle as execute, portfolio as reconstruct
        state = root / market

    def rules_for_market(path):
        return load_rules(path) if market == "spot" else load_rules(path, market)

    if getattr(args, "continuous", False):
        require(args.submit == "demo" and not (args.daily or args.sync or inspect or adjust),
                "--continuous 仅可配合 --submit demo 使用，不能与 --daily 同用。")
    require(not args.daily or args.submit, "使用 --daily 时，须通过 --submit 明确指定网络。")
    require(state.is_dir(), "请先运行 python friestrader.py init，再使用 auto。")
    with localcontext() as ctx:
        ctx.prec = 128
        if inspect or adjust:
            from scripts.perp_trade import review_positions
            require(market == "linear" and not args.submit and not args.sync and not (inspect and adjust),
                    "仓位检查和杠杆同步须单独使用 --market linear。")
            with run_lock():
                cfg = settings(state, market)
                rules = rules_for_market(state / "risk_rules.json")
                review_positions(state, cfg, rules, rules_for_market, inspect or adjust, apply=bool(adjust))
            return
        if args.sync:
            with run_lock():
                # A single read-only sync can reconcile earlier fills under their original order IDs.
                filename = f"auto-{args.sync}.json"
                paths = {market: state / filename}
                if market == "linear":
                    paths.update({storage_market(old): root / storage_market(old) / filename
                                  for old in LEGACY_PERPS})
                existing = {name: path for name, path in paths.items() if path.is_file()}
                require(existing, "当前网络没有可同步的交易账本。")
                for identity, path in existing.items():
                    book = ledger.load_book(path, args.sync, private=True, market=identity)
                    ledger.sync(path, book)
                    if market == "linear":
                        from scripts import perp_closes
                        from scripts.perp_trade import sync_funding
                        if len(existing) != 1 or not perp_closes.reconcile(path, book):
                            sync_funding(path, book)
                    reconstruct(book, utcnow().date())
                print(paint("对账完成，", "success") + "未提交新订单。")
            return
        run_cycles(args, root, state, market, rules_for_market, run_lock, execute)
