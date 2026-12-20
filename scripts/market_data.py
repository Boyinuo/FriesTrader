"""Closed UTC daily and hourly bars and historical Bybit perpetual funding events."""
from bisect import bisect_left
import csv
from datetime import date, datetime, timedelta, timezone
from http.client import HTTPException
import json
import math
from pathlib import Path
import re
import time
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from scripts import markets
from scripts.networks import PUBLIC_HOSTS, validate_network


_EPOCH = date(1970, 1, 1)
_DAY_MS = 86_400_000
_HOUR_MS = 3_600_000
_FIELDS = ("open", "high", "low", "close", "volume", "turnover")
_FIELD_LABELS = ("开盘价", "最高价", "最低价", "收盘价", "成交量", "成交额")
_SYMBOL = re.compile(r"[A-Z0-9]+USDT")


class MarketUnavailable(ValueError):
    """A temporary public GET failure. No order is ever sent by this client."""


class MissingMarketData(ValueError):
    """No candle or latest trade was reported for an otherwise valid market."""


class InsufficientHistory(ValueError):
    """Only a shorter, more recent history is available for a requested symbol."""

    def __init__(self, message, *, first_available=None):
        super().__init__(message)
        self.first_available = first_available


def public_get(path, params, *, network="mainnet"):
    """Issue an unsigned market GET. Never send API credentials or log raw responses."""
    if not re.fullmatch(r"/v5/market/(?:[a-z-]+|funding/history)", path):
        raise ValueError("仅支持 Bybit 公开行情接口。")
    host = PUBLIC_HOSTS[validate_network(network)]
    request = Request(f"https://{host}{path}?{urlencode(params)}", headers={"Accept": "application/json"})
    for attempt in range(3):
        try:
            with urlopen(request, timeout=15) as response:
                raw = response.read(4_000_001)
            break
        except HTTPError as exc:
            # HTTPError also inherits OSError. Never retry a status response.
            error = MarketUnavailable if exc.code in (408, 429, 500, 502, 503, 504) else ValueError
            raise error(f"Bybit {path} 请求失败，HTTP {exc.code}") from None
        except (OSError, HTTPException):
            if attempt == 2:
                raise MarketUnavailable(f"Bybit {path} 行情请求失败，请检查网络连接") from None
            time.sleep(0.25 * 2 ** attempt)
    if len(raw) > 4_000_000:
        raise ValueError(f"Bybit {path} 返回数据过大")
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        raise ValueError(f"Bybit {path} 返回的 JSON 无效") from None
    if not isinstance(data, dict) or type(data.get("retCode")) is not int:
        raise ValueError(f"Bybit {path} 返回码无效")
    if data["retCode"] != 0:
        raise ValueError(f"Bybit {path} 请求失败，错误码 {data['retCode']}")
    if not isinstance(data.get("result"), dict):
        raise ValueError(f"Bybit {path} 返回数据无效")
    if path == "/v5/market/tickers":
        now = datetime.now(timezone.utc).timestamp() * 1000
        if type(data.get("time")) is not int or abs(now - data["time"]) > 5000:
            raise ValueError("Bybit 报价已过期或本机时间不同步")
    # The exchange clock also protects against a local clock ahead of UTC midnight.
    if path == "/v5/market/kline" and params.get("interval") in ("D", "60") and "end" in params:
        if type(data.get("time")) is not int or data["time"] <= params["end"]:
            unit = "日线" if params["interval"] == "D" else "小时线"
            raise ValueError(f"Bybit 尚未确认该 UTC {unit}收盘")
    return data["result"]


def _date(value):
    try:
        parsed = date.fromisoformat(value)
    except (TypeError, ValueError):
        parsed = None
    if parsed is None or parsed.isoformat() != value:
        raise ValueError("请按 YYYY-MM-DD 填写有效的 UTC 日期")
    return parsed


def _ohlcv(symbol, label, values):
    if len(values) != len(_FIELDS):
        raise ValueError(f"{symbol} {label}字段数量错误")
    bar = {}
    for key, name, raw in zip(_FIELDS, _FIELD_LABELS, values):
        if raw is None or (isinstance(raw, str) and not raw.strip()):
            raise ValueError(f"{symbol} {label}{name}数据缺失")
        try:
            if not isinstance(raw, str) or "_" in raw:
                raise ValueError
            value = float(raw)
            if not math.isfinite(value) or value < 0 or (not value and key not in ("volume", "turnover")):
                raise ValueError
        except ValueError:
            raise ValueError(f"{symbol} {label}{name}数据无效") from None
        bar[key] = value
    if not (bar["low"] <= min(bar["open"], bar["close"]) and max(bar["open"], bar["close"]) <= bar["high"]):
        raise ValueError(f"{symbol} {label}开盘价或收盘价超出高低价范围")
    return bar


def _bar(symbol, day, values):
    return {"date": day.isoformat(), **_ohlcv(symbol, f"{day} 日线", values)}


def _from_csv(path, symbols, first, last, market, required):
    by_day = {symbol: {} for symbol in symbols}
    legacy_classes = {}
    try:
        with Path(path).open(encoding="utf-8-sig", newline="") as stream:
            rows = csv.DictReader(stream, strict=True)
            columns = ("symbol", "date", *_FIELDS)
            if market != "spot" or "market" in (rows.fieldnames or []):
                columns = ("market", *columns)
            if sorted(rows.fieldnames or []) != sorted(columns):
                raise ValueError("CSV 需包含以下列 " + ",".join(columns))
            for row in rows:
                symbol = row["symbol"]
                if None in row or None in row.values() or not _SYMBOL.fullmatch(symbol):
                    raise ValueError(f"CSV 第 {rows.line_num} 行数据、市场或交易对代码无效")
                # A unified replay can consume old exports. A legacy replay still
                # requires its exact class, which a generic linear row cannot prove.
                label = markets.normalize_market(row.get("market", "spot"))
                product = markets.category(label) if market == "linear" else label
                day = _date(row["date"])
                if product != market or symbol not in by_day or not first <= day <= last:
                    continue
                if day in by_day[symbol]:
                    raise ValueError(f"{symbol} {day} CSV 日线重复")
                if label in markets.LEGACY_PERPS and legacy_classes.setdefault(symbol, label) != label:
                    raise ValueError(f"{symbol} 在 CSV 中的合约类别冲突")
                by_day[symbol][day] = _bar(symbol, day, [row[k] for k in _FIELDS])
    except (csv.Error, OSError, UnicodeError):
        raise ValueError("无法读取日线，请检查 CSV 格式和 UTF-8 编码") from None
    result = {symbol: [] for symbol in symbols}
    for symbol, rows in by_day.items():
        start = min(rows) if market != "spot" and rows else first
        if start > required:
            available = start.isoformat()
            raise InsufficientHistory(
                f"{symbol} 的 {market} CSV 从 {available} 开始，缺少 {first} 起的历史数据",
                first_available=available)
        for offset in range((last - start).days + 1):
            day = start + timedelta(days=offset)
            if day not in rows:
                raise ValueError(f"{symbol} {day} 缺少 CSV 日线，请检查回测和预热数据")
            result[symbol].append(rows[day])
    return result


def _check_listing(symbol, item, first):
    # A reused symbol may have older candles belonging to a previous instrument.
    stamp = item.get("launchTime")
    if stamp is None:
        return
    if not isinstance(stamp, str) or not re.fullmatch("[0-9]{1,14}", stamp):
        raise ValueError(f"{symbol} 的上市时间无效")
    available = _EPOCH + timedelta(days=int(stamp) // _DAY_MS)
    if first < available:
        raise InsufficientHistory(f"{symbol} 于 {available} 上市，缺少此前的日线",
                                  first_available=available.isoformat())


def _kline_page(symbol, product, network, interval, end_ms, limit):
    step = _DAY_MS if interval == "D" else _HOUR_MS
    result = public_get("/v5/market/kline", {
        "category": product, "symbol": symbol, "interval": interval, "limit": limit,
        "start": end_ms + 1 - limit * step, "end": end_ms,
    }, network=network)
    if result.get("category") != product or result.get("symbol") != symbol:
        raise ValueError(f"{symbol} 返回的市场或交易对不符")
    rows = result.get("list")
    if not isinstance(rows, list) or len(rows) > limit:
        raise ValueError(f"{symbol} K 线数据无效")
    return rows


def _from_bybit(symbol, first, last, network, market):
    product = markets.category(market)
    if product == "linear":
        item = markets.instrument(market, symbol, network=network)
        _check_listing(symbol, item, first)
    # Bybit returns newest first, up to 1,000 bars. A short page can still
    # have older history, so stop only on reaching the requested start.
    bars = []
    cursor = last
    while cursor >= first:
        limit = min(1000, (cursor - first).days + 1)
        end_ms = ((cursor - _EPOCH).days + 1) * _DAY_MS - 1
        rows = _kline_page(symbol, product, network, "D", end_ms, limit)
        if bars and rows == []:
            raise InsufficientHistory(
                f"{symbol} 从 {bars[-1]['date']} 起仅有 {len(bars)} 天日线，无法追溯到 {first}",
                first_available=bars[-1]["date"])
        if rows == []:
            raise MissingMarketData(f"{symbol} {cursor} 缺少日线")
        # A gap is skippable only if the entire page is otherwise valid.
        # Duplicate, malformed or unsorted rows must still stop the run.
        start_ms = end_ms + 1 - limit * _DAY_MS
        missing = None
        for row in rows:
            if (not isinstance(row, list) or len(row) != 7 or not isinstance(row[0], str)
                    or not re.fullmatch(r"0|[1-9][0-9]{0,13}", row[0])):
                raise ValueError(f"{symbol} {cursor} 日线格式错误")
            stamp = int(row[0])
            if stamp % _DAY_MS or not start_ms <= stamp <= (cursor - _EPOCH).days * _DAY_MS:
                raise ValueError(f"{symbol} {cursor} 日线时间无效、重复或顺序错误")
            day = _EPOCH + timedelta(days=stamp // _DAY_MS)
            if day != cursor and missing is None:
                missing = cursor
            bars.append(_bar(symbol, day, row[1:]))
            cursor = day - timedelta(days=1)
        if missing is not None:
            raise MissingMarketData(f"{symbol} {missing} 缺少日线")
    bars.reverse()
    return bars


def _request_range(symbols, start, end):
    first, last = _date(start), _date(end)
    if not _EPOCH <= first <= last < datetime.now(timezone.utc).date():
        raise ValueError("起始日期须在 1970 年或之后，结束日期须不早于起始日期且早于今天（UTC）")
    symbols = list(symbols)
    if (not symbols or any(not isinstance(s, str) or not _SYMBOL.fullmatch(s) for s in symbols)
            or len(set(symbols)) != len(symbols)):
        raise ValueError("请填写不重复的大写 USDT 交易对，如 BTCUSDT")
    return symbols, first, last


def load_bars(symbols, start, end, *, csv_path=None, network="mainnet", market="spot", required_from=None):
    """Load daily bars, optionally allowing a shorter pre-listing warm-up per perpetual."""
    validate_network(network)
    market = markets.normalize_market(market)
    symbols, first, last = _request_range(symbols, start, end)
    required = first if required_from is None else _date(required_from)
    if not first <= required <= last or (market == "spot" and required != first):
        raise ValueError("预热期必须位于永续回测开始前")
    if csv_path is not None:
        return _from_csv(csv_path, symbols, first, last, market, required)

    def history(symbol):
        since = first
        while True:
            try:
                return _from_bybit(symbol, since, last, network, market)
            except InsufficientHistory as exc:
                if not exc.first_available:
                    raise
                available = _date(exc.first_available)
                if not since < available <= required:
                    raise
                since = available

    return {symbol: history(symbol) for symbol in symbols}


def _hour_stamp(symbol, value):
    if (not isinstance(value, str) or not re.fullmatch(r"0|[1-9][0-9]{0,13}", value)
            or int(value) % _HOUR_MS):
        raise ValueError(f"{symbol} 小时线时间必须是 UTC 整点的毫秒时间戳")
    return int(value)


def _hour_bar(symbol, stamp, values):
    return {"time_ms": stamp, **_ohlcv(symbol, f"{stamp} 小时线", values)}


def load_hourly(symbol, start, end, *, network="mainnet"):
    """Fetch all closed USDT perpetual trade candles for the inclusive UTC dates."""
    validate_network(network)
    _, first, last = _request_range([symbol], start, end)
    start_ms = (first - _EPOCH).days * _DAY_MS
    stop_ms = ((last - _EPOCH).days + 1) * _DAY_MS
    return _fetch_hours(symbol, start_ms, stop_ms, network)


def _fetch_hours(symbol, start_ms, stop_ms, network):
    """Read a continuous range of complete 1h candles, excluding stop_ms."""
    item = markets.instrument("linear", symbol, network=network)
    _check_listing(symbol, item, _EPOCH + timedelta(days=start_ms // _DAY_MS))
    cursor = stop_ms
    bars = []
    while cursor > start_ms:
        limit = min(1000, (cursor - start_ms) // _HOUR_MS)
        rows = _kline_page(symbol, "linear", network, "60", cursor - 1, limit)
        if not rows:
            raise MissingMarketData(f"{symbol} {cursor - _HOUR_MS} 缺少小时线")
        for row in rows:
            if not isinstance(row, list) or len(row) != 7:
                raise ValueError(f"{symbol} 小时线格式错误")
            stamp = _hour_stamp(symbol, row[0])
            if stamp >= cursor or stamp < start_ms:
                raise ValueError(f"{symbol} 小时线越界、重复或顺序错误")
            if stamp != cursor - _HOUR_MS:
                raise MissingMarketData(f"{symbol} {cursor - _HOUR_MS} 缺少小时线")
            bars.append(_hour_bar(symbol, stamp, row[1:]))
            cursor = stamp
    bars.reverse()
    return bars


def load_recent_windows(symbol, now, count=60, *, network="mainnet"):
    """Use a single rolling 1h history for the last closed 4h and 1h windows."""
    validate_network(network)
    if not isinstance(now, datetime) or now.utcoffset() != timedelta(0):
        raise ValueError("小时线决策时点须为带时区的 UTC 时间")
    if type(count) is not int or count <= 0:
        raise ValueError("小时线窗口大小必须是正整数")
    if not isinstance(symbol, str) or not _SYMBOL.fullmatch(symbol):
        raise ValueError("请填写大写 USDT 交易对，如 BTCUSDT")
    cutoff = (now.date() - _EPOCH).days * _DAY_MS + now.hour * _HOUR_MS
    # The current 4h block contains 0 to 3 completed 1h candles. Use them
    # for hourly momentum without leaking the unfinished 4h close.
    start_ms = cutoff - (4 * count + now.hour % 4) * _HOUR_MS
    if start_ms < 0:
        raise ValueError("小时线起始日期须在 1970 年或之后")
    hours = _fetch_hours(symbol, start_ms, cutoff, network)
    return _aggregate_four(hours[:4 * count]), hours[-count:]


def load_hourly_csv(path, symbols, start, end):
    """Read a strictly continuous perpetual hourly history without network access."""
    symbols, first, last = _request_range(symbols, start, end)
    start_ms = (first - _EPOCH).days * _DAY_MS
    stop_ms = ((last - _EPOCH).days + 1) * _DAY_MS
    columns = ("symbol", "time_ms", *_FIELDS)
    result = {symbol: [] for symbol in symbols}
    try:
        with Path(path).open(encoding="utf-8-sig", newline="") as stream:
            rows = csv.DictReader(stream, strict=True)
            if sorted(rows.fieldnames or []) != sorted(columns):
                raise ValueError("小时线 CSV 需包含以下列 " + ",".join(columns))
            for row in rows:
                symbol = row["symbol"]
                if None in row or None in row.values() or not _SYMBOL.fullmatch(symbol):
                    raise ValueError(f"小时线 CSV 第 {rows.line_num} 行数据或合约代码无效")
                stamp = _hour_stamp(symbol, row["time_ms"])
                if symbol in result and start_ms <= stamp < stop_ms:
                    result[symbol].append(_hour_bar(symbol, stamp, [row[k] for k in _FIELDS]))
    except (csv.Error, OSError, UnicodeError):
        raise ValueError("无法读取小时线，请检查 CSV 格式和 UTF-8 编码") from None
    for symbol, bars in result.items():
        bars.sort(key=lambda b: b["time_ms"])
        cursor = start_ms
        for bar in bars:
            if bar["time_ms"] < cursor:
                raise ValueError(f"{symbol} {bar['time_ms']} CSV 小时线重复")
            if bar["time_ms"] > cursor:
                raise MissingMarketData(f"{symbol} {cursor} 缺少 CSV 小时线")
            cursor += _HOUR_MS
        if cursor != stop_ms:
            raise MissingMarketData(f"{symbol} {cursor} 缺少 CSV 小时线")
    return result


def intraday_windows(hourly, day, count=60):
    """Return up to count closed 4h and 1h candles before the UTC decision day.

    The input must be ordered as returned by the hourly loaders. Search only
    timestamps to locate midnight, then read prices strictly before it.
    """
    if type(count) is not int or count <= 0:
        raise ValueError("小时线窗口大小必须是正整数")
    cutoff = (_date(day) - _EPOCH).days * _DAY_MS
    end = bisect_left(hourly, cutoff, key=lambda bar: bar["time_ms"])
    hours = hourly[max(0, end - 4 * count):end]
    for i, bar in enumerate(hours):
        if bar["time_ms"] != cutoff - (len(hours) - i) * _HOUR_MS:
            raise MissingMarketData(f"{day} 之前的小时线不连续或未更新")
    return _aggregate_four(hours), hours[-count:]


def _aggregate_four(hours):
    """Aggregate data ending at a UTC 4h boundary, skipping incomplete prefixes."""
    # A short history can begin mid-block. Aggregate only UTC-aligned groups.
    four = []
    for i in range(len(hours) % 4, len(hours), 4):
        block = hours[i:i + 4]
        four.append(dict(time_ms=block[0]["time_ms"], open=block[0]["open"],
                         high=max(b["high"] for b in block), low=min(b["low"] for b in block),
                         close=block[-1]["close"], volume=math.fsum(b["volume"] for b in block),
                         turnover=math.fsum(b["turnover"] for b in block)))
    return four


def _funding_events(symbol, first, last, network, market):
    item = (markets.perpetual_instrument(symbol, network=network) if market is None
            else markets.instrument(market, symbol, network=network))
    _check_listing(symbol, item, first)
    start_ms = (first - _EPOCH).days * _DAY_MS
    end_ms = ((last - _EPOCH).days + 1) * _DAY_MS - 1
    events = {}
    # Funding intervals can change. Advance by settlement time, never by
    # the current fundingInterval, and include both UTC day boundaries.
    cursor = end_ms
    while cursor >= start_ms:
        result = public_get("/v5/market/funding/history", {
            "category": "linear", "symbol": symbol, "limit": 200,
            "startTime": start_ms, "endTime": cursor,
        }, network=network)
        rows = result.get("list")
        if result.get("category") != "linear" or not isinstance(rows, list) or len(rows) > 200:
            raise ValueError(f"{symbol} 历史资金费率数据无效")
        if not rows:
            break
        oldest = cursor + 1
        for row in rows:
            if not isinstance(row, dict) or row.get("symbol") != symbol:
                raise ValueError(f"{symbol} 资金费率返回的合约代码不符")
            stamp, rate = row.get("fundingRateTimestamp"), row.get("fundingRate")
            if (not isinstance(stamp, str) or not re.fullmatch("[0-9]{1,14}", stamp)
                    or not isinstance(rate, str) or "_" in rate):
                raise ValueError(f"{symbol} 资金费结算记录无效")
            ms = int(stamp)
            try:
                value = float(rate)
            except ValueError:
                raise ValueError(f"{symbol} 资金费率无效") from None
            if not math.isfinite(value) or not start_ms <= ms <= end_ms:
                raise ValueError(f"{symbol} 资金费率无效或结算时间超出查询范围")
            if ms in events:
                if events[ms] != value:
                    raise ValueError(f"{symbol} 在时间戳 {ms} 的资金费率冲突")
                continue
            if ms > cursor:
                raise ValueError(f"{symbol} 资金费结算记录超出本页时间范围")
            events[ms] = value
            oldest = min(oldest, ms)
        if oldest > cursor:
            raise ValueError(f"{symbol} 资金费历史分页停滞，无法读取更早记录")
        cursor = oldest - 1
        if len(rows) < 200:
            break
    if not events:
        raise InsufficientHistory(f"{symbol} 从 {first} 至 {last} 缺少历史资金费率")
    by_day = {}
    for ms, rate in sorted(events.items()):
        day = (_EPOCH + timedelta(days=ms // _DAY_MS)).isoformat()
        by_day.setdefault(day, []).append((ms, rate))
    return by_day


def load_funding(symbols, start, end, *, network="mainnet", market=None):
    """Return sorted UTC settlements for supported perpetuals, optionally restricted by class."""
    validate_network(network)
    if market is not None and markets.category(market) != "linear":
        raise ValueError("仅永续合约支持查询历史资金费率")
    symbols, first, last = _request_range(symbols, start, end)
    return {symbol: _funding_events(symbol, first, last, network, market) for symbol in symbols}
