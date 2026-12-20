// Private V5 gateway for the deterministic trader only. One JSON request per process.
// No MCP, arbitrary endpoints, redirects, environment credentials or order retries.
import { createHash, createHmac, createPrivateKey, sign } from 'node:crypto';
import { lstatSync, readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { credentialGroup, readConfig } from './bybit_config.mjs';

const root = fileURLToPath(new URL('../', import.meta.url));
const hosts = { demo: 'https://api-demo.bybit.com', mainnet: 'https://api.bybit.com' };
const legacyPerps = ['crypto-perp', 'stock-perp'];
const fields = ['BYBIT_API_KEY', 'BYBIT_API_SECRET', 'BYBIT_API_PRIVATE_KEY_PATH', 'BYBIT_NETWORK'];
const recvWindow = '5000';
const scale = 10n ** 32n;
// Only definitive authentication, validation and order refusals. In particular, duplicate
// client IDs, timeouts, internal errors and malformed responses need reconciliation.
// https://bybit-exchange.github.io/docs/v5/error
const refusals = new Set([
  -2015, 10001, 10002, 10003, 10004, 10005, 10007, 10009, 10010, 10027, 10029,
  170105, 170115, 170116, 170117, 170121, 170124, 170130, 170131, 170132,
  170133, 170134, 170136, 170137, 170140, 170151, 170157, 170193, 170194,
  170210, 170341, 170371, 170372, 170381, 170382,
]);
const linearRefusals = new Set([
  110003, 110004, 110006, 110007, 110012, 110017, 110020, 110032, 110045,
  110051, 110053, 110085, 110090, 110094,
]);

class SafeError extends Error {
  constructor(message, rejected = false) {
    super(message);
    this.rejected = rejected;
  }
}

class ReadUnavailable extends SafeError {}

function check(ok, message = 'Invalid Bybit response') {
  if (!ok) throw new SafeError(message);
}

function legacyCredentials(filename) {
  const settings = Object.create(null);
  const file = readFileSync(resolve(root, filename), 'utf8');
  for (const raw of file.split(/\r?\n/)) {
    const line = raw.trim();
    if (!line || line.startsWith('#')) continue;
    const match = /^([A-Z_]+)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s#'"]*))\s*(?:#.*)?$/.exec(line);
    check(match && fields.includes(match[1]) && !Object.hasOwn(settings, match[1]));
    const [, name, double, single, bare] = match;
    settings[name] = double ?? single ?? bare;
  }
  return settings;
}

function credentials(network) {
  let filename = 'config.json';
  try {
    const config = readConfig();
    if (!config) filename = network === 'demo' ? '.env.trading.demo' : '.env.trading';
    const settings = config ? credentialGroup(config, network, 'trading') : legacyCredentials(filename);
    const { BYBIT_API_KEY: key, BYBIT_API_SECRET: secret, BYBIT_API_PRIVATE_KEY_PATH: pem } = settings;
    check(settings.BYBIT_NETWORK === network);
    check(key && /^[!-~]+$/.test(key) && Boolean(secret) !== Boolean(pem));
    const keyId = createHash('sha256').update(network + ':' + key).digest('hex');
    // An in-flight request must not switch sources or sign with a removed credential.
    const unified = Boolean(config);
    const matches = current => {
      if (!current || !unified) return Boolean(current) === unified;
      const fresh = credentialGroup(current, network, 'trading');
      return fields.every(field => fresh[field] === settings[field]);
    };
    if (secret) {
      check(/^[!-~]+$/.test(secret));
      return { key, keyId, matches, signature: text => createHmac('sha256', secret).update(text).digest('hex') };
    }
    const rsa = createPrivateKey({ key: readFileSync(resolve(root, pem)), format: 'pem' });
    check(rsa.asymmetricKeyType === 'rsa' && rsa.asymmetricKeyDetails.modulusLength >= 2048);
    return { key, keyId, matches, signature: text => sign('sha256', Buffer.from(text), rsa).toString('base64') };
  } catch {
    throw new SafeError(`Check ${filename} credentials, private key and explicit BYBIT_NETWORK=${network}`);
  }
}

function decimal(value, positive = false) {
  return typeof value === 'string' && /^(?:0|[1-9]\d{0,39})(?:\.\d{1,32})?$/.test(value)
    && (!positive || /[1-9]/.test(value));
}

function validSymbol(value) {
  return typeof value === 'string' && /^[A-Z0-9]{1,32}USDT$/.test(value);
}

function validLeverage(value) {
  return Number.isInteger(value) && value >= 1 && value <= 3;
}

function validate(input) {
  const invalid = 'Invalid trading gateway request';
  check(input && typeof input === 'object' && !Array.isArray(input), invalid);
  const { network, op, market, symbol, side, orderLinkId, qty, price, confirm } = input;
  check(['mainnet', 'demo'].includes(network), invalid);
  const allowed = ['network', 'op'];
  if (Object.hasOwn(input, 'market')) {
    // Legacy books retain their original IDs only for settlement and reconciliation.
    check((market === 'linear' && (['position', 'margin', 'funding', 'status', 'create', 'setLeverage'].includes(op)
      || (network === 'demo' && op === 'executions')))
      || (legacyPerps.includes(market) && ['status', 'funding'].includes(op)), invalid);
    allowed.push('market');
  } else {
    check(['identity', 'quota', 'status', 'create'].includes(op), invalid);
  }
  if (op !== 'identity') {
    allowed.push('keyId', 'symbol');
    check(validSymbol(symbol), invalid);
  }
  if (op === 'funding' || op === 'executions') {
    const { startTime, endTime } = input;
    allowed.push('startTime', 'endTime');
    check([startTime, endTime].every(t => Number.isSafeInteger(t) && t >= 1e12 && t < 1e13)
      && startTime <= endTime && endTime - startTime <= 7 * 86400000, invalid);
  }
  if (['quota', 'status', 'create'].includes(op)) {
    allowed.push('side');
    check(['Buy', 'Sell'].includes(side), invalid);
    if (market) {
      allowed.push('reduceOnly');
      check(typeof input.reduceOnly === 'boolean', invalid);
    }
  }
  if (op === 'status' || op === 'create') {
    allowed.push('orderLinkId');
    check(typeof orderLinkId === 'string' && /^ft-[0-9a-f]{32}$/.test(orderLinkId), invalid);
  }
  if (op === 'create') {
    allowed.push('qty', 'price', 'confirm');
    check(confirm === 'SUBMIT_' + network.toUpperCase() && decimal(qty, true) && decimal(price, true), invalid);
  }
  if (op === 'setLeverage') {
    allowed.push('leverage', 'confirm');
    check(network === 'demo' && market === 'linear' && validLeverage(input.leverage)
      && confirm === 'SYNC_DEMO_LEVERAGE', invalid);
  }
  check(Object.keys(input).every(key => allowed.includes(key)), invalid);
}

// Use exact fixed-point arithmetic for the second cap check, including the pending
// request. Multiplying two decimal fields gives a scale of 64 fractional digits.
function units(text, positive = true) {
  check(decimal(text, positive), 'Invalid trading amount');
  const [integer, fraction = ''] = text.split('.');
  return BigInt(integer + fraction.padEnd(32, '0'));
}

function authorizedMarket(auth, market, read, requireUniverse = false) {
  // Re-read one consistent snapshot for every check, including the final pre-POST check.
  const current = readConfig();
  check(auth.matches(current));
  const section = current?.[market ?? 'spot'];
  const cfg = current ? section.auto : JSON.parse(read('auto.json'));
  let { symbols } = cfg;
  check(Array.isArray(symbols));
  if (current || requireUniverse || !symbols.length) {
    const { execution, universe } = current ? section.risk_rules : JSON.parse(read('risk_rules.json'));
    check(execution?.mode === 'dry_run' && execution.quote_coin === 'USDT'
      && execution.category === (market ? 'linear' : 'spot')
      && (market ? execution.market === market : [undefined, 'spot'].includes(execution.market)));
    if (market) check(validLeverage(execution.leverage));
    const watchlist = universe?.symbols;
    check(Array.isArray(watchlist) && watchlist.length && watchlist.every(validSymbol)
      && new Set(watchlist).size === watchlist.length && symbols.every(s => watchlist.includes(s)));
    // Only an explicit [] selects the current market's own watchlist.
    if (!symbols.length) symbols = watchlist;
  }
  check(symbols.every(validSymbol) && new Set(symbols).size === symbols.length);
  return { cfg, symbols };
}

function orderLinkId(parts) {
  return 'ft-' + createHash('sha256').update(parts.join('|')).digest('hex').slice(0, 32);
}

function checkDailyAttempts(attempts, { network, market, keyId }, today) {
  const previous = new Map();
  for (const order of attempts) {
    const { symbol } = order;
    const parts = market ? [keyId, market, today, symbol] : [keyId, today, symbol];
    const first = previous.get(symbol);
    if (first) {
      // Only a filled Demo entry may be followed by one risk-reducing exit.
      // A rejected exit still consumes this slot, since it is itself reduce-only.
      check(network === 'demo' && market === 'linear' && validSymbol(symbol)
        && first.reduceOnly === false && first.orderLinkId === orderLinkId(parts)
        && ['Filled', 'PartiallyFilledCanceled', 'Cancelled'].includes(first.status)
        && first.fill_date === today && ['Buy', 'Sell'].includes(first.side)
        && order.reduceOnly === true && order.side === (first.side === 'Buy' ? 'Sell' : 'Buy')
        && ['stop_loss', 'trend_exit', 'liquidation_buffer'].includes(order.reason));
      const filled = units(first.filled), requested = units(first.qty);
      check(filled <= requested && (first.status === 'Filled') === (filled === requested)
        && units(order.qty) <= filled);
      parts.push('reduceOnly');
    }
    if (first || order === attempts.at(-1)) check(order.orderLinkId === orderLinkId(parts));
    previous.set(symbol, order);
  }
}

function authorizeCreate(input, auth) {
  const { network, symbol, keyId, market } = input;
  const state = resolve(root, '.friestrader');
  const read = name => readFileSync(resolve(state, market ?? '', name), 'utf8').replace(/^\uFEFF/, '');
  const denied = 'Missing or inconsistent trading authorization, pending intent or limits';
  try {
    const { cfg, symbols } = authorizedMarket(auth, market, read);
    const book = JSON.parse(read('auto-' + network + '.json'));
    const today = new Date().toISOString().slice(0, 10);
    check(readFileSync(resolve(state, 'running.lock'), 'utf8').trim() === String(process.ppid), denied);
    check(cfg.enabled === true && cfg.network === network && symbols.includes(symbol), denied);
    check(book.version === 1 && book.keyId === keyId && book.network === network
      && book.last_cycle === today && Array.isArray(book.orders), denied);
    const row = book.orders.at(-1);
    const match = ['symbol', 'side', 'qty', 'price', 'orderLinkId'];
    if (market) {
      // The old and merged books use different order IDs for the same contract.
      // Recheck both before preflight and immediately before allowing the POST.
      for (const other of legacyPerps) {
        check(!lstatSync(resolve(state, other, 'auto-' + network + '.json'), { throwIfNoEntry: false }), denied);
      }
      check(cfg.market === market && book.market === market && validLeverage(cfg.leverage)
        && book.leverage === cfg.leverage, denied);
      match.push('reduceOnly');
    } else {
      check([undefined, 'spot'].includes(cfg.market) && [undefined, 'spot'].includes(book.market), denied);
      check(!Object.hasOwn(book, 'manual_closes'), denied);
    }
    check(row?.date === today && row.status === 'Pending' && !Object.hasOwn(row, 'orderId')
      && match.every(field => row[field] === input[field]), denied);
    check(book.orders.every(other => other === row || other.status !== 'Pending'), denied);
    const attempts = book.orders.filter(other => other.date === today);
    check(Number.isSafeInteger(cfg.max_orders_per_day) && attempts.length <= cfg.max_orders_per_day, denied);
    checkDailyAttempts(attempts, input, today);
    const caps = [cfg.max_order_usdt, cfg.max_daily_usdt, cfg.allocation_usdt];
    check(caps.every(cap => typeof cap === 'number' && Number.isFinite(cap) && cap > 0)
      && caps[0] <= caps[1] && caps[1] <= caps[2] && units(book.allocation) === units(String(caps[2])), denied);
    const notional = order => units(order.price) * units(order.qty);
    check(notional(row) <= units(String(caps[0])) * scale
      && attempts.reduce((sum, order) => sum + notional(order), 0n) <= units(String(caps[1])) * scale, denied);
    const expected = market ? confirmedSize(book, symbol, row) : undefined;
    // Check last, including broken symlinks. Permissions errors must also block.
    check(!lstatSync(resolve(state, 'AUTO_STOP'), { throwIfNoEntry: false }), denied);
    return { leverage: cfg.leverage, expected };
  } catch {
    throw new SafeError(denied);
  }
}

async function request(network, auth, path, params, retries = 2) {
  const order = path === '/v5/order/create';
  const adjust = path === '/v5/position/set-leverage';
  if (adjust) check(network === 'demo' && params.category === 'linear');
  const post = order || adjust;
  const payload = post ? JSON.stringify(params) : new URLSearchParams(params).toString();
  const timestamp = String(Date.now());
  const headers = { 'Content-Type': 'application/json' };
  if (path !== '/v5/market/instruments-info') {
    Object.assign(headers, {
      'X-BAPI-API-KEY': auth.key,
      'X-BAPI-RECV-WINDOW': recvWindow,
      'X-BAPI-TIMESTAMP': timestamp,
      'X-BAPI-SIGN': auth.signature(timestamp + auth.key + recvWindow + payload),
      'X-BAPI-SIGN-TYPE': '2',
    });
  }
  // Read-only preflight failures are safe to classify as unsent. POST timeouts are not.
  if (order) notSent = false;
  let response;
  try {
    response = await fetch(hosts[network] + path + (post || !payload ? '' : '?' + payload), {
      method: post ? 'POST' : 'GET',
      body: post ? payload : undefined,
      redirect: 'error',
      signal: AbortSignal.timeout(8000),
      headers,
    });
  } catch (error) {
    // Re-sign transient Demo position reads. Neither kind of POST may be retried.
    if (!post && network === 'demo') {
      const transient = ['ECONNRESET', 'UND_ERR_SOCKET', 'UND_ERR_CONNECT_TIMEOUT', 'ETIMEDOUT']
        .includes(error.cause?.code);
      if (transient && retries && params.category === 'linear'
          && ['/v5/position/list', '/v5/order/realtime', '/v5/market/instruments-info'].includes(path)) {
        return request(network, auth, path, params, retries - 1);
      }
      if (transient || error.name === 'TimeoutError') throw new ReadUnavailable('Trading gateway request failed');
    }
    throw error;
  }
  if (!post && network === 'demo' && [408, 429, 500, 502, 503, 504].includes(response.status)) {
    throw new ReadUnavailable('Bybit HTTP request failed');
  }
  check(response.ok, 'Bybit HTTP request failed');
  const data = await response.json();
  check(Number.isSafeInteger(data?.retCode) && Math.abs(data.retCode) < 1e8);
  if (data.retCode !== 0) {
    const refused = refusals.has(data.retCode) || (params.category === 'linear' && linearRefusals.has(data.retCode));
    const rejected = order && refused && data.result != null
      && typeof data.result === 'object' && !Array.isArray(data.result) && Object.keys(data.result).length === 0;
    throw new SafeError('Bybit retCode ' + data.retCode, rejected);
  }
  check(data.result && typeof data.result === 'object' && !Array.isArray(data.result));
  return data.result;
}

function validateId(result, orderLinkId) {
  check(result?.orderLinkId === orderLinkId && typeof result.orderId === 'string'
    && /^[a-zA-Z0-9_-]{1,80}$/.test(result.orderId));
}

function preflight(input) {
  validate(input);
  const auth = credentials(input.network);
  check(input.op === 'identity' || auth.keyId === input.keyId, 'Trading key changed or missing');
  check(process.env.NODE_TLS_REJECT_UNAUTHORIZED !== '0', 'TLS verification is required');
  if (input.op === 'create') authorizeCreate(input, auth);
  if (input.op === 'setLeverage') authorizeLeverage(input, auth);
  return auth;
}

async function position(send, symbol, network, requireFlat = false) {
  const result = await send('/v5/position/list');
  check(result.category === 'linear' && Array.isArray(result.list) && result.list.length === 1
    && result.list[0]?.symbol === symbol,
    'Expected one matching one-way linear position');
  const { side, size, avgPrice, leverage, liqPrice, positionIdx, positionStatus: status, isReduceOnly } = result.list[0];
  check(positionIdx === 0, 'Invalid linear position: positionIdx');
  check(decimal(size), 'Invalid linear position: size');
  check(decimal(leverage, true), 'Invalid linear position: leverage');
  const held = decimal(size, true);
  // Demo can report an explicitly blank status for an unused one-way contract.
  // Only normalize that exact flat shape. Unknown or restricted positions remain blocked.
  const demoFlat = network === 'demo' && status === '' && !held;
  check(status === 'Normal' || demoFlat, 'Invalid linear position: positionStatus');
  check(held ? ['Buy', 'Sell'].includes(side) : side === '', 'Invalid linear position: side');
  check(held ? decimal(avgPrice, true) : avgPrice === '' || (!demoFlat && decimal(avgPrice) && !decimal(avgPrice, true)),
    'Invalid linear position: avgPrice');
  check(liqPrice === '' || (!demoFlat && decimal(liqPrice)), 'Invalid linear position: liqPrice');
  const flatError = 'Demo leverage requires flat position without orders';
  if (requireFlat) {
    check(network === 'demo' && !held && isReduceOnly === false && liqPrice === '', flatError);
  }
  if (demoFlat || isReduceOnly !== undefined) {
    check(typeof isReduceOnly === 'boolean' && (held || !isReduceOnly), 'Invalid linear position: isReduceOnly');
  }
  const positionStatus = demoFlat ? 'Normal' : status;
  const orders = await send('/v5/order/realtime', { openOnly: 0, limit: 1 });
  check(orders.category === 'linear' && Array.isArray(orders.list) && orders.list.length <= 1
    && orders.list.every(order => order?.symbol === symbol) && (orders.list.length || !orders.nextPageCursor),
    'Invalid linear position: openOrders');
  if (requireFlat) check(orders.list.length === 0, flatError);
  return { symbol, side, size, avgPrice, leverage, liqPrice, positionIdx, positionStatus,
    openOrders: orders.list.length !== 0 };
}

async function margin(network, auth) {
  const account = await request(network, auth, '/v5/account/info', {});
  check(account.marginMode === 'REGULAR_MARGIN', 'Only regular cross margin is supported for new positions');
  const wallet = await request(network, auth, '/v5/account/wallet-balance', { accountType: 'UNIFIED', coin: 'USDT' });
  check(Array.isArray(wallet.list) && wallet.list.length === 1 && wallet.list[0]?.accountType === 'UNIFIED'
    && decimal(wallet.list[0].totalAvailableBalance), 'Missing unified account available balance');
  return { availableUsd: wallet.list[0].totalAvailableBalance };
}

// Demo has no /v5/order/spot-borrow-check. Report only a conservative USDT cap.
// https://bybit-exchange.github.io/docs/v5/account/wallet-balance
async function demoSpotBudget(auth) {
  const invalid = 'Incomplete demo USDT wallet data';
  const wallet = await request('demo', auth, '/v5/account/wallet-balance', { accountType: 'UNIFIED', coin: 'USDT' });
  check(Array.isArray(wallet.list) && wallet.list.length === 1, invalid);
  const [account] = wallet.list;
  check(account?.accountType === 'UNIFIED' && Array.isArray(account.coin)
    && account.coin.length === 1 && account.coin[0]?.coin === 'USDT', invalid);
  const [coin] = account.coin;
  const debts = [coin.borrowAmount, coin.spotBorrow, coin.accruedInterest];
  const reserved = [coin.locked, coin.totalOrderIM, coin.totalPositionIM, coin.bonus];
  check([...debts, ...reserved, coin.walletBalance, coin.equity, coin.usdValue, account.totalAvailableBalance]
    .every(value => decimal(value)), invalid);
  check(debts.every(value => units(value, false) === 0n), 'Demo USDT borrowing or interest detected');
  const min = (a, b) => a < b ? a : b;
  // Exclude unrealised gains and deduct locks, margin commitments and bonus.
  const owned = min(units(coin.walletBalance, false), units(coin.equity, false));
  const free = owned - reserved.reduce((sum, value) => sum + units(value, false), 0n);
  if (free <= 0n) return 0n;
  // Account availability is in USD. Never use a conversion more favourable
  // than par or the wallet's implied USD value. Integer division rounds down.
  check(decimal(coin.usdValue, true), invalid);
  const usd = units(account.totalAvailableBalance, false);
  return min(free, min(usd, usd * owned / units(coin.usdValue)));
}

// Read a single Demo contract's fills, including non-trade events so reconciliation can reject them.
async function executions({ symbol, startTime, endTime }, send) {
  const params = { startTime, endTime, limit: 100 };
  const cursors = new Set(), fills = [];
  for (;;) {
    const page = await send('/v5/execution/list', params);
    check(page.category === 'linear' && Array.isArray(page.list) && page.list.length <= params.limit,
      'Invalid execution history');
    for (const row of page.list) {
      check(row?.symbol === symbol && typeof row.execTime === 'string' && /^\d{13}$/.test(row.execTime)
        && Number(row.execTime) >= startTime && Number(row.execTime) <= endTime, 'Unexpected execution');
      const { orderId, orderLinkId, execId, execType, createType, side, execTime, execQty, execValue,
        execPrice, execFee, feeCurrency, closedSize } = row;
      fills.push({ symbol, orderId, orderLinkId, execId, execType, createType, side, execTime, execQty,
        execValue, execPrice, execFee, feeCurrency, closedSize });
    }
    if (page.nextPageCursor === '' || (page.list.length === 0 && page.nextPageCursor === null)) break;
    check(typeof page.nextPageCursor === 'string', 'Invalid execution cursor');
    const cursor = decodeURIComponent(page.nextPageCursor);
    check(!cursors.has(cursor) && cursors.size < 16, 'Invalid execution cursor');
    cursors.add(cursor);
    params.cursor = cursor;
  }
  return { fills };
}

async function funding({ network, symbol, startTime, endTime }, auth) {
  // Transaction logs have no server-side symbol filter. Keep other positions private.
  const params = { accountType: 'UNIFIED', category: 'linear', currency: 'USDT', type: 'SETTLEMENT',
    startTime, endTime, limit: 50 };
  const cursors = new Set(), events = new Map();
  for (;;) {
    const page = await request(network, auth, '/v5/account/transaction-log', params);
    check(Array.isArray(page.list) && page.list.length <= params.limit, 'Invalid funding page');
    // Demo returns a null cursor on an empty result, including after a nonempty last page.
    if (network === 'demo' && page.list.length === 0 && page.nextPageCursor === null) break;
    check(typeof page.nextPageCursor === 'string', 'Invalid funding cursor');
    for (const row of page.list) {
      check(typeof row?.symbol === 'string' && row.symbol.length, 'Invalid funding symbol');
      if (row.symbol !== symbol) continue;
      const { id, transactionTime, funding } = row;
      check(row.category === 'linear' && row.currency === 'USDT' && row.type === 'SETTLEMENT'
        && typeof id === 'string' && /^[A-Za-z0-9_.:-]{1,160}$/.test(id)
        && typeof transactionTime === 'string' && /^\d{13}$/.test(transactionTime)
        && Number(transactionTime) >= startTime && Number(transactionTime) <= endTime
        && typeof funding === 'string' && decimal(funding.replace(/^-/, '')), 'Invalid funding settlement');
      const prior = events.get(id);
      check(!prior || (prior.transactionTime === transactionTime && prior.funding === funding),
        'Conflicting funding settlements');
      events.set(id, { id, transactionTime, funding });
    }
    if (!page.nextPageCursor) break;
    // Bybit returns encoded cursors. URLSearchParams will encode the next request once.
    let cursor;
    try {
      cursor = decodeURIComponent(page.nextPageCursor);
    } catch {
      throw new SafeError('Invalid funding cursor');
    }
    check(!cursors.has(cursor), 'Repeated funding cursor');
    cursors.add(cursor);
    params.cursor = cursor;
  }
  return { events: [...events.values()].sort((a, b) => Number(a.transactionTime) - Number(b.transactionTime)) };
}

function checkLeverage(result, symbol, leverage) {
  check(result.category === 'linear' && Array.isArray(result.list) && result.list.length === 1);
  const [item] = result.list;
  check(item?.symbol === symbol && item.baseCoin === symbol.slice(0, -4) && item.status === 'Trading'
    && [undefined, 'linear'].includes(item.category)
    && item.contractType === 'LinearPerpetual' && item.quoteCoin === 'USDT' && item.settleCoin === 'USDT'
    && (item.isPreListing === false || item.isPreListing === undefined), 'Invalid USDT perpetual instrument');
  const tradfi = (item.symbolType === 'stock' && item.marketRegion === 'US') || item.symbolType === 'commodity';
  const crypto = item.symbolType === '' && [undefined, ''].includes(item.marketRegion)
    && [undefined, ''].includes(item.underlyingTicker);
  check(tradfi || crypto, 'Perpetual instrument or market mismatch');
  const lev = item.leverageFilter;
  const minimum = units(lev?.minLeverage), multiple = units(String(leverage));
  check(multiple >= minimum && multiple <= units(lev.maxLeverage)
    && (multiple - minimum) % units(lev.leverageStep) === 0n, 'Leverage outside contract limits');
  return item;
}

function checkContract(result, { symbol, qty, price, reduceOnly }, leverage) {
  // Bybit can split oversized reduce-only requests into multiple orders.
  const { lotSizeFilter: lot, priceFilter: prices } = checkLeverage(result, symbol, leverage);
  const size = units(qty), limit = units(price);
  check(size <= units(lot?.maxOrderQty) && size >= units(lot.minOrderQty) && size % units(lot.qtyStep) === 0n
    && limit % units(prices?.tickSize) === 0n && limit >= units(prices.minPrice) && limit <= units(prices.maxPrice)
    && (reduceOnly || size * limit >= units(lot.minNotionalValue) * scale), 'Invalid perpetual order size or price');
}

function signedSize(side, size) {
  check(decimal(size) && (side === 'Buy' || side === 'Sell' || (side === '' && !decimal(size, true))));
  return decimal(size, true) ? (side === 'Buy' ? 1n : -1n) * units(size) : 0n;
}

// Only an entire, independently recorded Demo web close can cancel an automatic entry.
// Multiple executions of the same close may arrive in reverse chronological order.
function manualCloseTime(entry, fills, now, orderIds, execIds) {
  const { orderId } = fills[0];
  check(typeof orderId === 'string' && /^[a-zA-Z0-9_-]{1,80}$/.test(orderId) && !orderIds.has(orderId));
  orderIds.add(orderId);
  let total = 0n, last = 0;
  for (const fill of fills) {
    check(Object.keys(fill).length === 14 && fill.symbol === entry.symbol && fill.orderId === orderId
      && fill.orderLinkId === '' && fill.execType === 'Trade' && fill.createType === 'CreateByClosing'
      && fill.side === (entry.side === 'Buy' ? 'Sell' : 'Buy') && fill.feeCurrency === 'USDT'
      && typeof fill.execId === 'string' && /^[a-zA-Z0-9_-]{1,80}$/.test(fill.execId)
      && !execIds.has(fill.execId) && typeof fill.execTime === 'string' && /^\d{13}$/.test(fill.execTime));
    execIds.add(fill.execId);
    const time = Number(fill.execTime);
    check(time > entry.fill_time_ms && time <= now
      && (!last || Math.floor(time / 86400000) === Math.floor(last / 86400000)));
    last = Math.max(last, time);
    const qty = units(fill.execQty), value = units(fill.execValue);
    const difference = units(fill.execPrice) * qty - value * scale;
    // Match the one-USDT-quantum tolerance in the Python execution check.
    check(qty === units(fill.closedSize) && units(fill.execFee, false) < value
      && (difference < 0n ? -difference : difference) <= units('0.00000001') * scale);
    total += qty;
  }
  check(total === units(entry.filled));
  return last;
}

// Replay closes immediately after their matched entry, outside automatic order limits.
function confirmedSize(book, symbol, pending = null) {
  const closes = new Map(), affected = new Set();
  if (Object.hasOwn(book, 'manual_closes')) {
    check(book.network === 'demo' && book.market === 'linear' && Array.isArray(book.manual_closes));
    for (const close of book.manual_closes) {
      check(Object.keys(close).length === 3 && validSymbol(close.symbol)
        && typeof close.after === 'string' && /^ft-[0-9a-f]{32}$/.test(close.after) && !closes.has(close.after)
        && Array.isArray(close.fills) && close.fills.length > 0);
      closes.set(close.after, close);
      affected.add(close.symbol);
    }
  }
  const now = Date.now(), positions = new Map(), last = new Map(), execIds = new Set(), links = new Set();
  const orderIds = new Set(closes.size ? book.orders.map(row => row.orderId) : []);
  for (const row of book.orders) {
    const tracked = affected.has(row.symbol);
    if (row === pending || (pending && row.symbol !== symbol && !tracked)) continue;
    check(['Filled', 'PartiallyFilledCanceled', 'Cancelled', 'Rejected', 'Deactivated'].includes(row.status));
    if (row.symbol !== symbol && !tracked) continue;
    const delta = signedSize(row.side, row.filled);
    if (!delta) continue;
    const before = positions.get(row.symbol) ?? 0n;
    let after = before + delta;
    if (tracked) {
      check(!links.has(row.orderLinkId) && Number.isSafeInteger(row.fill_time_ms) && row.fill_time_ms >= 1e12
        && row.fill_time_ms > (last.get(row.symbol) ?? 0) && row.fill_time_ms <= now
        && ['Filled', 'PartiallyFilledCanceled', 'Cancelled'].includes(row.status));
      links.add(row.orderLinkId);
      check(row.reduceOnly === false ? before === 0n
        : row.reduceOnly === true && before * delta < 0n && before * after >= 0n);
      last.set(row.symbol, row.fill_time_ms);
      const close = closes.get(row.orderLinkId);
      if (close) {
        check(!row.reduceOnly && close.symbol === row.symbol
          && row.orderLinkId === orderLinkId([book.keyId, book.market, row.date, row.symbol]));
        const filled = units(row.filled), requested = units(row.qty);
        check(filled <= requested && (row.status === 'Filled') === (filled === requested));
        const time = manualCloseTime(row, close.fills, now, orderIds, execIds);
        if (pending && !pending.reduceOnly && row.symbol === symbol) {
          check(Math.floor(time / 86400000) !== Math.floor(now / 86400000));
        }
        last.set(row.symbol, time);
        closes.delete(row.orderLinkId);
        after = 0n;
      }
    }
    positions.set(row.symbol, after);
  }
  check(closes.size === 0);
  return positions.get(symbol) ?? 0n;
}

// A separate, explicit Demo operation. No Pending order or trading cycle is created.
function authorizeLeverage({ network, symbol, keyId, leverage, market, confirm }, auth) {
  const state = resolve(root, '.friestrader');
  const folder = resolve(state, 'linear');
  const read = name => readFileSync(resolve(folder, name), 'utf8').replace(/^\uFEFF/, '');
  const exists = file => lstatSync(file, { throwIfNoEntry: false }) !== undefined;
  try {
    check(network === 'demo' && market === 'linear' && confirm === 'SYNC_DEMO_LEVERAGE');
    check(readFileSync(resolve(state, 'running.lock'), 'utf8').trim() === String(process.ppid));
    const { cfg, symbols } = authorizedMarket(auth, market, read, true);
    check(cfg.enabled === true && cfg.market === market && cfg.network === network
      && validLeverage(leverage) && cfg.leverage === leverage);
    check(symbols.includes(symbol));
    for (const old of legacyPerps) check(!exists(resolve(state, old, 'auto-demo.json')));
    if (exists(resolve(folder, 'auto-demo.json'))) {
      const book = JSON.parse(read('auto-demo.json'));
      check(book.version === 1 && book.network === network && book.market === market && book.keyId === keyId
        && book.leverage === leverage && units(book.allocation) === units(String(cfg.allocation_usdt))
        && Array.isArray(book.orders));
      check(confirmedSize(book, symbol) === 0n);
    }
    check(!exists(resolve(state, 'AUTO_STOP')));
  } catch {
    throw new SafeError('Demo leverage authorization failed');
  }
}

async function setDemoLeverage(input, send, auth) {
  const { symbol, leverage } = input;
  const target = String(leverage);
  checkLeverage(await send('/v5/market/instruments-info'), symbol, leverage);
  const current = await position(send, symbol, 'demo', true);
  if (units(current.leverage) === units(target)) return { symbol, leverage: target, changed: false };
  authorizeLeverage(input, auth);
  // A timed-out write is ambiguous. Only read back the setting, never replay the write.
  let failure;
  try {
    await send('/v5/position/set-leverage', { buyLeverage: target, sellLeverage: target });
  } catch (error) {
    // 110043 means the leverage was already set. Other explicit refusals must be surfaced.
    if (error instanceof SafeError && error.message.startsWith('Bybit retCode ')
        && error.message !== 'Bybit retCode 110043') throw error;
    failure = error;
  }
  const after = await position(send, symbol, 'demo', true);
  if (units(after.leverage) !== units(target)) {
    if (failure instanceof SafeError) throw failure;
    throw new SafeError('Demo leverage not confirmed');
  }
  return { symbol, leverage: target, changed: true };
}

async function checkPerpetual(input, auth, send) {
  const { symbol, network, qty, price, side, reduceOnly } = input;
  const [pos, funds, contract] = await Promise.all([
    position(send, symbol, network), reduceOnly ? null : margin(network, auth), send('/v5/market/instruments-info'),
  ]);
  // Re-read the shared stop, lock and pending intent after the last network check.
  const { leverage, expected } = authorizeCreate(input, auth);
  checkContract(contract, input, leverage);
  check(!pos.openOrders && units(pos.leverage) === units(String(leverage)),
    'Existing open orders or unexpected account leverage');
  check(expected === signedSize(pos.side, pos.size), 'Exchange position differs from confirmed ledger fills');
  if (reduceOnly) {
    check(pos.side && pos.side !== side && units(qty) <= units(pos.size), 'Invalid position reduction');
  } else {
    check(!pos.side, 'Opening orders require an empty position');
    // Require initial margin plus a 0.2% notional reserve, without rounding.
    const lev = BigInt(leverage);
    check(decimal(funds.availableUsd, true) && units(funds.availableUsd) * scale * lev * 500n
      >= units(price) * units(qty) * (500n + lev), 'Insufficient available margin');
  }
}

async function execute(input, auth) {
  const { network, op, market, symbol, side, orderLinkId, price, qty, reduceOnly } = input;
  if (op === 'identity') return { keyId: auth.keyId };
  const category = market ? 'linear' : 'spot';
  const send = (path, params) => request(network, auth, path, { category, symbol, ...params });
  if (op === 'setLeverage') return setDemoLeverage(input, send, auth);
  if (op === 'position') return position(send, symbol, network);
  if (op === 'executions') return executions(input, send);
  if (op === 'margin') return margin(network, auth);
  if (op === 'funding') return funding(input, auth);
  if (op === 'quota' && side === 'Sell') {
    // spotMaxTradeQty has only four decimals. Keep the full base-coin precision
    // and let the caller check both liabilities and locks before each sale.
    const coin = symbol.slice(0, -4);
    const wallet = await request(network, auth, '/v5/account/wallet-balance', { accountType: 'UNIFIED', coin });
    check(Array.isArray(wallet.list) && wallet.list.length === 1 && wallet.list[0]?.accountType === 'UNIFIED');
    const coins = wallet.list[0].coin;
    check(Array.isArray(coins) && coins.length === 1 && coins[0]?.coin === coin);
    const { walletBalance, locked, borrowAmount, spotBorrow } = coins[0];
    check([walletBalance, locked, borrowAmount, spotBorrow].every(value => decimal(value)));
    return { symbol, side, walletBalance, locked, borrowAmount, spotBorrow };
  }
  if (op === 'quota') {
    if (network === 'demo') {
      const cap = await demoSpotBudget(auth);
      const fraction = (cap % scale).toString().padStart(32, '0').replace(/0+$/, '');
      const spotMaxTradeAmount = String(cap / scale) + (fraction ? '.' + fraction : '');
      return { symbol, side, spotMaxTradeAmount };
    }
    const quota = await send('/v5/order/spot-borrow-check', { side });
    check(quota.symbol === symbol && quota.side === side && decimal(quota.spotMaxTradeAmount));
    // maxTradeAmount and maxTradeQty may include loans. Do not expose those to the caller.
    return { symbol, side, spotMaxTradeAmount: quota.spotMaxTradeAmount };
  }
  if (op === 'create') {
    if (market) await checkPerpetual(input, auth, send);
    if (!market && network === 'demo' && side === 'Buy') {
      // Refresh the wallet and local trading authorization just before POST.
      const cap = await demoSpotBudget(auth);
      check(cap * scale >= units(price) * units(qty), 'Insufficient available demo USDT');
      authorizeCreate(input, auth);
    }
    const mode = market ? { positionIdx: 0, reduceOnly } : { isLeverage: 0 };
    const ack = await send('/v5/order/create', {
      side, ...mode, orderType: 'Limit', timeInForce: 'IOC', qty, price, orderLinkId,
    });
    validateId(ack, orderLinkId);
    return { orderId: ack.orderId, orderLinkId };
  }
  // Recent closed orders can leave the realtime cache. Since December 2026 history
  // excludes several terminal states by default. Empty lookup never proves rejection.
  for (const [path, filter] of [
    ['/v5/order/realtime', {}],
    ['/v5/order/history', {}],
    ['/v5/order/history', { orderStatus: 'Cancelled,Rejected,Deactivated' }],
  ]) {
    const result = await send(path, { orderLinkId, ...filter });
    check(result.category === category && Array.isArray(result.list) && result.list.length <= 1);
    if (!result.list.length) continue;
    const [order] = result.list;
    validateId(order, orderLinkId);
    check(order.symbol === symbol && order.side === side && order.orderType === 'Limit'
      && order.timeInForce === 'IOC' && (market ? order.positionIdx === 0 && order.reduceOnly === reduceOnly
        : ['0', 0].includes(order.isLeverage)));
    return order;
  }
  return null;
}

let notSent = false;
let pollingRead = false;
try {
  check(process.argv.length === 2, 'Expected a single JSON request on stdin');
  const input = JSON.parse(readFileSync(0, 'utf8'));
  notSent = input?.op === 'create';
  pollingRead = ['position', 'margin', 'quota', 'funding', 'executions'].includes(input?.op);
  const auth = preflight(input);
  const result = await execute(input, auth);
  console.log(JSON.stringify({ ok: true, result }));
} catch (error) {
  // Never echo remote text, request bodies, headers, raw JSON errors or local paths.
  const safe = error instanceof SafeError ? error : new SafeError('Trading gateway request failed');
  console.log(JSON.stringify({ ok: false, error: safe.message, rejected: safe.rejected,
    ...(pollingRead && error instanceof ReadUnavailable ? { readUnavailable: true } : {}),
    ...(notSent ? { notSent: true } : {}) }));
  process.exitCode = 1;
}
