"""One-time import of split perpetual settings. Never move order history or grant submission."""
from decimal import Decimal

from scripts.auto_trade import settings
from scripts.market_rules import load_rules, storage_market
from scripts.markets import LEGACY_PERPS


def _union(lists):
    return list(dict.fromkeys(symbol for symbols in lists for symbol in symbols))


def _merge_rules(rules, sources):
    rules["universe"]["symbols"] = _union(r["universe"]["symbols"] for r in sources)
    rules["execution"]["leverage"] = min(r["execution"]["leverage"] for r in sources)
    for section in ("position_sizing", "stop_loss", "loss_limits"):
        for key in rules[section]:
            combine = max if key == "min_cash_buffer_pct" else min
            rules[section][key] = combine(r[section][key] for r in sources)


def _merge_auto(auto, profiles):
    # Only inherit future additions when every old list opted into inheritance.
    auto["symbols"] = ([] if all(p["inherit_symbols"] for p in profiles)
                       else _union(p["symbols"] for p in profiles))
    networks = {p["network"] for p in profiles}
    auto["network"] = networks.pop() if len(networks) == 1 else "demo"
    for key in ("leverage", "allocation_usdt", "max_order_usdt", "max_daily_usdt",
                "max_orders_per_day", "max_spread_bps"):
        value = min(p[key] for p in profiles)
        if isinstance(value, Decimal):
            value = int(value) if value == value.to_integral_value() else float(value)
        auto[key] = value


def initial_files(root, defaults, load_account, template):
    """Return missing files only. Once initialized, old directories are no longer inputs."""
    folder = root / "linear"
    rules, auto = defaults
    files = {"risk_rules.json": rules, "auto.json": auto, "paper_account.json": template}
    missing = {name: value for name, value in files.items() if not (folder / name).exists()}
    if not missing:
        return {}
    if "risk_rules.json" not in missing:
        if "auto.json" in missing:
            auto["symbols"] = load_rules(folder / "risk_rules.json", "linear")["universe"]["symbols"].copy()
        return missing
    if "auto.json" not in missing:
        raise ValueError("已有 linear/auto.json，请先恢复 linear/risk_rules.json")

    sources, profiles, accounts = [], [], []
    for market in LEGACY_PERPS:
        old = root / storage_market(market)
        if (old / "risk_rules.json").is_file():
            source = load_rules(old / "risk_rules.json", market)
            sources.append(source)
            if (old / "auto.json").is_file():
                profile = settings(old, market, migrate=True)
                if not set(profile["symbols"]) <= set(source["universe"]["symbols"]):
                    raise ValueError(f"{market} 自动交易白名单中有交易对不在原自选列表内")
                profiles.append(profile)
        elif (old / "auto.json").is_file():
            raise ValueError(f"请先恢复 {old.name}/risk_rules.json，再导入自动交易配置")
        if "paper_account.json" in missing and (old / "paper_account.json").is_file():
            account = load_account(market)
            if account != template and account not in accounts:
                accounts.append(account)
    if sources:
        _merge_rules(rules, sources)
        auto["symbols"] = rules["universe"]["symbols"].copy()
    if profiles:
        _merge_auto(auto, profiles)
        if len(profiles) < len(sources):
            auto["symbols"] = _union(p["symbols"] for p in profiles)
    if len(accounts) > 1:
        raise ValueError("原模拟账户的余额或持仓不同，请核对并保存到 "
                         ".friestrader/linear/paper_account.json，再运行 init")
    if accounts:
        missing["paper_account.json"] = accounts[0]
    return missing
