"""Single local configuration. Only return the requested section to consumers."""
import json
import math
import os
import re

from scripts.networks import NETWORKS


BACKTEST = dict(cash=10000, fee_bps=10, slippage_bps=5, leverage=1)
_ROLES = ("readonly", "trading")
_KEYS = ("BYBIT_API_KEY", "BYBIT_API_SECRET", "BYBIT_API_PRIVATE_KEY_PATH")
_MARKET_KEYS = {"risk_rules", "auto", "paper_account"}


def _unique(items):
    result = {}
    for key, value in items:
        if key in result:
            raise ValueError("配置中存在重复的 JSON 字段")
        result[key] = value
    return result


def _invalid_constant(_):
    raise ValueError("配置中的数值必须是有限数")


def _finite(text):
    value = float(text)
    if not math.isfinite(value):
        _invalid_constant(text)
    return value


def read_json(path):
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"), object_pairs_hook=_unique,
                          parse_constant=_invalid_constant, parse_float=_finite)
    except json.JSONDecodeError as exc:
        raise ValueError(f"{path.name} 格式错误（第 {exc.lineno} 行，第 {exc.colno} 列）") from None
    except (UnicodeError, RecursionError):
        raise ValueError(f"{path.name} 必须是有效的 UTF-8 JSON 文件") from None


def active(state):
    """Once migrated, a missing file must never reactivate stale permissions."""
    path = state.parent / "config.json"
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise ValueError("项目根目录的 config.json 必须是普通文件")
    if path.is_file():
        return True
    if (state / "config.required").exists():
        raise ValueError("缺少已启用的 config.json，请恢复该文件。不会回退到旧配置。")
    return False


def _check_public_fields(value):
    # Rules and paper snapshots may be used in model input and local reports.
    if isinstance(value, dict):
        for name, child in value.items():
            if name.upper().startswith("BYBIT_") or name.lower() == "credentials":
                raise ValueError("请仅在 config.json 的 credentials 分组中填写凭据")
            _check_public_fields(child)
    elif isinstance(value, list):
        for item in value:
            _check_public_fields(item)


def load(state):
    data = read_json(state.parent / "config.json")
    if (not isinstance(data, dict) or type(data.get("version")) is not int or data["version"] != 1
            or set(data) != {"version", "credentials", "spot", "linear", "backtest"}):
        raise ValueError("请检查 config.json 的 version、credentials、spot、linear 和 backtest 字段")
    for market in ("spot", "linear"):
        group = data[market]
        if (not isinstance(group, dict) or set(group) != _MARKET_KEYS
                or not all(isinstance(group[key], dict) for key in _MARKET_KEYS)):
            raise ValueError(f"请检查 config.json 中 {market} 的 risk_rules、auto 和 paper_account")
        _check_public_fields(group)
    return data


def _market_path(path):
    folder = path.parent
    state, market = (folder.parent, "linear") if folder.name == "linear" else (folder, "spot")
    # A template such as templates/risk_rules.json must never resolve to private settings.
    if state.name == ".friestrader" or (state / "config.required").is_file():
        if active(state):
            return state, market
    return None


def available(path):
    return _market_path(path) is not None or path.is_file()


def section(path):
    """Re-read before each authorization, even while a continuous task is running."""
    location = _market_path(path)
    if location is not None:
        state, market = location
        return load(state)[market][path.stem]
    return read_json(path)


def backtest_defaults(state):
    if not active(state):
        return BACKTEST.copy()
    params = load(state)["backtest"]
    if (not isinstance(params, dict) or set(params) != set(BACKTEST)
            or not all(type(v) in (int, float) and math.isfinite(v) for v in params.values())
            or params["cash"] <= 0 or type(params["leverage"]) is not int or not 1 <= params["leverage"] <= 3
            or not all(0 <= params[k] < 10000 for k in ("fee_bps", "slippage_bps"))):
        raise ValueError("请检查 config.json 中 backtest 的 cash、fee_bps、slippage_bps 和 leverage")
    return params.copy()


def _legacy_credentials(path, network, role):
    """Read literal values only. Never evaluate a dotenv file or inherit shell keys."""
    values = {}
    if path.is_file():
        invalid = f"请检查 {path.name} 的凭据格式和网络声明，未导入密钥"
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            match = re.fullmatch(r"""([A-Za-z_]\w*)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s#'"]*))\s*(?:#.*)?""", line)
            if not match:
                raise ValueError(invalid)
            name = match[1]
            if role == "readonly" and not name.upper().startswith("BYBIT_"):
                continue
            if name in values or name not in (*_KEYS, "BYBIT_NETWORK", "BYBIT_TESTNET"):
                raise ValueError(invalid)
            values[name] = next(v for v in match.groups()[1:] if v is not None)
        legacy = network == "mainnet" and role == "readonly"
        if (values.get("BYBIT_NETWORK", "mainnet" if legacy else None) != network
                or ("BYBIT_TESTNET" in values and (not legacy or values["BYBIT_TESTNET"] != "false"))):
            raise ValueError(invalid)
    return {"BYBIT_NETWORK": network, **{name: values.get(name, "") for name in _KEYS}}


def validate_credentials(credentials):
    if not isinstance(credentials, dict) or set(credentials) != set(NETWORKS):
        raise ValueError("config.json 的 credentials 需要分别配置 demo 和 mainnet")
    for network in NETWORKS:
        profiles = credentials[network]
        if not isinstance(profiles, dict) or set(profiles) != set(_ROLES):
            raise ValueError(f"credentials.{network} 需要分别配置 readonly 和 trading")
        for role in _ROLES:
            group = profiles[role]
            error = f"请检查 credentials.{network}.{role} 的网络、API Key、Secret 或私钥路径"
            if (not isinstance(group, dict) or group.get("BYBIT_NETWORK") != network
                    or group.keys() - {*_KEYS, "BYBIT_NETWORK"} or "BYBIT_API_KEY" not in group
                    or not all(isinstance(v, str) and not any(ord(c) < 32 for c in v) for v in group.values())):
                raise ValueError(error)
            key, secret, pem = (group.get(name, "") for name in _KEYS)
            if (not re.fullmatch(r"[!-~]*", key) or not re.fullmatch(r"[!-~]*", secret)
                    or (secret and pem) or (key and not (secret or pem)) or (secret and not key)
                    or (role == "trading" and pem and not key)):
                raise ValueError(error)


def build(state, spot, linear):
    """Populate every tunable default without changing the selected trading mode."""
    from scripts.perp_strategy import DEFAULT_RISK, validate_factors, validate_filters
    from scripts.strategy import DEFAULT_TECHNICAL_POSITION

    credentials = {}
    for network in NETWORKS:
        suffix = ".demo" if network == "demo" else ""
        credentials[network] = {
            role: _legacy_credentials(state.parent / (base + suffix), network, role)
            for role, base in (("readonly", ".env"), ("trading", ".env.trading"))
        }
    validate_credentials(credentials)
    _check_public_fields(spot)
    _check_public_fields(linear)
    rules = spot["risk_rules"]
    if "Edit the local .friestrader copy" in str(rules.get("_comment", "")):
        rules["_comment"] = "现货研究和策略参数。金额单位为 USDT，交易日按 UTC 自然日计算。"
    if "auto.json and .env.trading" in str(rules["execution"].get("note", "")):
        rules["execution"]["note"] = "研究模式保持 dry_run。现货下单开关和限额由 spot.auto 控制。"
    rules["position_sizing"].setdefault("technical_position_pct", DEFAULT_TECHNICAL_POSITION)
    strategy = linear["risk_rules"].setdefault("strategy", {})
    strategy.setdefault("mode", "legacy")
    strategy.setdefault("risk_fraction", DEFAULT_RISK)
    strategy["filters"] = validate_filters(strategy.get("filters"))
    strategy["factors"] = validate_factors(strategy.get("factors"))
    return dict(version=1, credentials=credentials, spot=spot, linear=linear, backtest=BACKTEST.copy())


def create(state, data):
    path = state.parent / "config.json"
    raw = (json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode("utf-8")
    with open(path, "xb", opener=lambda name, flags: os.open(name, flags, 0o600)) as out:
        out.write(raw)
    (state / "config.required").touch()
