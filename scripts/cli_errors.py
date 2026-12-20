"""Chinese explanations for machine responses and built-in Python errors."""
from decimal import DecimalException
import json
import re
import subprocess


# The gateway and standalone spot calculator expose a JSON interface used by other tools.
_MESSAGES = {
    "Check config.json credentials, private key and explicit BYBIT_NETWORK=demo":
        "请检查根目录 config.json 的格式、credentials.demo.trading 中的密钥、私钥路径和 BYBIT_NETWORK=demo",
    "Check config.json credentials, private key and explicit BYBIT_NETWORK=mainnet":
        "请检查根目录 config.json 的格式、credentials.mainnet.trading 中的密钥、私钥路径和 BYBIT_NETWORK=mainnet",
    "Check .env.trading.demo credentials, private key and explicit BYBIT_NETWORK=demo":
        "请核对 .env.trading.demo 的模拟盘交易密钥、私钥路径和 BYBIT_NETWORK=demo",
    "Check .env.trading credentials, private key and explicit BYBIT_NETWORK=mainnet":
        "请核对 .env.trading 的实盘交易密钥、私钥路径和 BYBIT_NETWORK=mainnet",
    "Incomplete demo USDT wallet data": "模拟盘 USDT 钱包数据不完整，已停止买入",
    "Demo USDT borrowing or interest detected": "模拟盘存在 USDT 借款或利息，已停止买入",
    "Insufficient available demo USDT": "模拟盘可用自有 USDT 不足",
    "Invalid trading gateway request": "交易网关请求无效",
    "Invalid trading amount": "交易金额无效",
    "Invalid Bybit response": "Bybit 响应无效",
    "Missing or inconsistent trading authorization, pending intent or limits": "交易授权、待提交订单或限额校验失败",
    "Bybit HTTP request failed": "Bybit 请求失败",
    "Trading key changed or missing": "交易密钥缺失或已更换",
    "TLS verification is required": "请开启 TLS 证书校验",
    "Expected one matching one-way linear position": "未找到匹配的单向永续仓位",
    "Invalid linear position: positionIdx": "非单向持仓模式（positionIdx 应为 0）",
    "Invalid linear position: size": "仓位数量 size 无效",
    "Invalid linear position: leverage": "账户杠杆 leverage 缺失或无效",
    "Invalid linear position: side": "仓位方向 side 与持仓数量不符",
    "Invalid linear position: avgPrice": "开仓均价 avgPrice 与持仓数量不符",
    "Invalid linear position: liqPrice": "强平价 liqPrice 无效",
    "Invalid linear position: isReduceOnly": "合约仅允许减仓或 isReduceOnly 标志异常",
    "Invalid linear position: positionStatus": "仓位状态 positionStatus 异常，已停止操作",
    "Invalid linear position: openOrders": "挂单查询结果异常，无法确认空闲状态",
    "Demo leverage requires flat position without orders": "仅可同步空仓、无挂单且未受限的 Demo 合约",
    "Demo leverage authorization failed": "杠杆同步授权失效，请检查开关、白名单、账本和停止标记",
    "Demo leverage not confirmed": "未确认目标杠杆已生效",
    "Only regular cross margin is supported for new positions": "开仓仅支持普通全仓模式",
    "Missing unified account available balance": "未获取到统一账户可用余额",
    "Invalid funding page": "资金费流水列表缺失或格式无效",
    "Invalid funding cursor": "资金费分页游标缺失或格式无效",
    "Invalid funding symbol": "资金费流水缺少合约代码",
    "Invalid funding settlement": "资金费结算记录无效",
    "Conflicting funding settlements": "资金费结算记录冲突",
    "Repeated funding cursor": "资金费分页游标重复",
    "Invalid USDT perpetual instrument": "USDT 永续合约无效",
    "Perpetual instrument or market mismatch": "永续合约与市场不匹配",
    "Invalid perpetual order size or price": "永续订单数量或价格无效",
    "Leverage outside contract limits": "杠杆超出合约限制",
    "Existing open orders or unexpected account leverage": "已有挂单或账户杠杆不符",
    "Exchange position differs from confirmed ledger fills": "交易所持仓与账本成交记录不符",
    "Invalid position reduction": "减仓方向或数量不符",
    "Opening orders require an empty position": "已有持仓，无法开新仓",
    "Insufficient available margin": "可用保证金不足",
    "Expected a single JSON request on stdin": "交易网关只接受一条 JSON 请求",
    "Trading gateway request failed": "交易网关请求失败",
    "Expected a single getInstrumentsInfo instrument object": "请提供单个交易对的规格",
    "Only spot instruments are supported": "仅支持现货",
    "Expected status Trading and quoteCoin USDT": "仅支持可交易的 USDT 交易对",
    "Invalid USDT pair symbol or baseCoin": "USDT 交易对或基础币种无效",
    "Missing priceFilter or lotSizeFilter": "缺少价格或数量限制",
    "Buys require --amount and sells require --quantity": "买入需指定 --amount，卖出需指定 --quantity",
    "Quoted price is off tickSize": "报价不符合价格步长",
    "Quantity rounds down to zero at basePrecision": "数量按步长取整后为零",
    "Rounded notional is below minOrderAmt": "取整后低于最低下单金额",
    "day is out of range for month": "日期超出当月范围",
    "month must be in 1..12": "月份应为 1 至 12",
}


def describe(exc):
    if isinstance(exc, json.JSONDecodeError):
        return f"JSON 格式错误（第 {exc.lineno} 行，第 {exc.colno} 列）"
    if isinstance(exc, UnicodeError):
        return "文本编码错误，请使用 UTF-8"
    if isinstance(exc, subprocess.TimeoutExpired):
        return f"外部程序超时（{exc.timeout} 秒）"
    if isinstance(exc, subprocess.SubprocessError):
        return "外部程序运行失败"
    if isinstance(exc, (DecimalException, OverflowError)):
        return "数值或精度超出范围"
    if isinstance(exc, OSError):
        if isinstance(exc, TimeoutError):
            return "请求超时"
        label = {PermissionError: "无访问权限", FileNotFoundError: "找不到文件",
                 FileExistsError: "文件已存在", NotADirectoryError: "目录无效",
                 IsADirectoryError: "需要文件路径"}.get(type(exc), "系统读写失败")
        detail = exc.filename or (f"错误码 {exc.errno}" if exc.errno else str(exc))
        return f"{label} {detail}".rstrip()
    message = str(exc)
    if message.startswith("Invalid isoformat string:"):
        return "日期格式无效，请使用 YYYY-MM-DD"
    if match := re.fullmatch(r"Bybit retCode (-?\d+)", message):
        return f"Bybit 错误码 {match[1]}"
    if match := re.fullmatch(r"(\w+) must be a positive finite decimal", message):
        return f"{match[1]} 必须为有限正数"
    if match := re.fullmatch(r"Quantity exceeds (\w+)", message):
        return f"数量超过上限 {match[1]}"
    return _MESSAGES.get(message, message)
