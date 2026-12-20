"""Validated research universe and stable on-disk identity shared by the CLI and auto."""
import re

from scripts import project_config
from scripts.markets import category, normalize_market


SYMBOL = re.compile(r"[A-Z0-9]{1,32}USDT")


def storage_market(market):
    """Keep legacy directories, order link IDs and reconciliation in a single namespace."""
    market = normalize_market(market)
    return "stock-perp" if market == "tradfi-perp" else market


def valid_symbols(symbols):
    return (isinstance(symbols, list) and bool(symbols)
            and all(isinstance(s, str) and SYMBOL.fullmatch(s) for s in symbols)
            and len(symbols) == len(set(symbols)))


def load_rules(path, market="spot"):
    if not project_config.available(path):
        raise ValueError("缺少本地配置，请先运行 python friestrader.py init")
    cfg = project_config.section(path)
    execution = cfg.get("execution") if isinstance(cfg, dict) else None
    if not isinstance(execution, dict) or execution.get("mode") != "dry_run":
        raise ValueError("请将 execution.mode 设为 dry_run，只有 auto 命令可以下单")
    if (execution.get("category") != category(market) or execution.get("quote_coin") != "USDT"
            or execution.get("market", "spot") != storage_market(market)):
        raise ValueError(f"请检查 Bybit {market} 市场和 USDT 计价配置")
    if not isinstance(cfg.get("universe"), dict) or not valid_symbols(cfg["universe"].get("symbols")):
        raise ValueError("universe.symbols 至少要有一个大写 USDT 交易对，且不能重复")
    if market != "spot":
        from scripts.perp_backtest import validate_controls
        validate_controls(cfg)
        if type(execution.get("leverage")) is not int or not 1 <= execution["leverage"] <= 3:
            raise ValueError("模拟杠杆须为 1 至 3 的整数")
    return cfg
