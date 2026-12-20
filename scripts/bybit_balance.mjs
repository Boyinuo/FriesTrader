import { createHmac, sign } from 'node:crypto';
import { color, errorLabel, networkLabel } from './terminal.mjs';

// Only these signed GET requests are available to this command. No model or user-supplied tools.
const queries = {
  wallet: ['getWalletBalance', { accountType: 'UNIFIED' }],
  usdt: ['getWalletBalance', { accountType: 'UNIFIED', coin: 'USDT' }],
  spot: ['getSpotBorrowQuota', { category: 'spot', symbol: 'BTCUSDT', side: 'Buy' }],
  funding: ['userAssetInfoQuery', { accountType: 'FUND' }],
};

class BalanceError extends Error {}

function apiError(code) {
  const hints = {
    10002: '请同步电脑时间后重试',
    10003: '请核对 API Key 与 Demo 模拟盘或主网设置',
    10004: '签名无效，请核对 API Key 与配套的私钥或 HMAC 密钥',
    10005: '缺少读取权限，请检查 API Key 的只读权限',
    10006: '请求频率过高，请稍后重试',
    10007: '身份验证失败，请检查 API Key',
    10010: '当前出口 IP 与密钥绑定的 IP 不匹配',
    33004: 'API Key 已过期',
  };
  const id = /^-?\d{1,7}$/.test(String(code)) ? String(code) : '';
  return new BalanceError(id ? 'Bybit ' + id + '，' + (hints[id] ?? '查询失败') : 'Bybit 查询失败，请检查网络及只读凭证');
}

function safeMessage(error) {
  return error instanceof BalanceError ? error.message : 'MCP 连接或数据读取失败，请检查网络并运行 python friestrader.py probe';
}

async function request(client, tools, query) {
  const [name, args] = queries[query];
  const annotations = tools.find(t => t.name === name)?.annotations;
  if (annotations?.readOnlyHint !== true || annotations.destructiveHint === true) {
    throw new BalanceError('未找到已标记为只读的 ' + name + '，已跳过该查询');
  }
  const response = await client.callTool({ name, arguments: args });
  const text = response.content?.find(item => item.type === 'text')?.text;
  // Raw errors can contain account details, request signatures or full HTTP bodies.
  if (response.isError) {
    const code = text?.match(/Bybit API error (-?\d{1,7}):/)?.[1] ?? text?.match(/HTTP (\d{3})\b/)?.[1];
    throw apiError(code);
  }
  const data = JSON.parse(text);
  if (data?.retCode !== 0) throw apiError(data?.retCode);
  return data.result;
}

// Demo has a separate origin. Never pass its credentials to MCP or accept a caller-supplied URL.
async function demoWallet(settings, query) {
  if (settings?.BYBIT_NETWORK !== 'demo' || !settings.BYBIT_API_KEY) {
    throw new BalanceError('请检查 .env.demo 中的模拟盘只读凭据。');
  }
  if (query !== 'wallet' && query !== 'usdt') throw new BalanceError('Demo 只查询统一交易账户余额。');
  const payload = new URLSearchParams(queries[query][1]).toString();
  const timestamp = String(Date.now());
  const recvWindow = '5000';
  const key = settings.BYBIT_API_KEY;
  const text = timestamp + key + recvWindow + payload;
  const signature = settings.privateKey
    ? sign('sha256', Buffer.from(text), settings.privateKey).toString('base64')
    : createHmac('sha256', settings.BYBIT_API_SECRET).update(text).digest('hex');
  let data;
  try {
    const response = await fetch('https://api-demo.bybit.com/v5/account/wallet-balance?' + payload, {
      method: 'GET', redirect: 'error', signal: AbortSignal.timeout(10000),
      headers: {
        'X-BAPI-API-KEY': key, 'X-BAPI-SIGN': signature, 'X-BAPI-SIGN-TYPE': '2',
        'X-BAPI-TIMESTAMP': timestamp, 'X-BAPI-RECV-WINDOW': recvWindow,
      },
    });
    if (!response.ok) throw apiError(response.status);
    data = await response.json();
  } catch (error) {
    if (error instanceof BalanceError) throw error;
    throw new BalanceError('无法读取 Demo 钱包，请检查网络和 .env.demo 中的只读凭据。');
  }
  if (data?.retCode !== 0) throw apiError(data?.retCode);
  return data.result;
}

function check(condition) {
  if (!condition) throw new BalanceError('Bybit 返回的账户或金额格式异常');
}

// Display exchange decimal strings directly, without rounding through JS floating point.
function amount(value, kind = 'amount', unit = '') {
  const suffix = unit ? ' ' + unit : '';
  if (value == null || value === '') return color('—' + suffix, 'neutral');
  check(typeof value === 'string' && /^-?\d{1,40}(?:\.\d{1,32})?$/.test(value));
  const display = value.includes('.') ? value.replace(/0+$/, '').replace(/\.$/, '') : value;
  // Preserve arbitrary-precision amounts. Negative zero is neutral, not a loss.
  if (!/[1-9]/.test(value)) kind = 'neutral';
  else if (value.startsWith('-')) kind = 'loss';
  return color(display + suffix, kind);
}

function coins(rows) {
  check(Array.isArray(rows));
  const names = new Set();
  for (const row of rows) {
    check(typeof row?.coin === 'string' && /^[A-Za-z0-9][A-Za-z0-9._-]{0,31}$/.test(row.coin)
      && !names.has(row.coin));
    names.add(row.coin);
  }
  return rows;
}

function unified(result) {
  check(Array.isArray(result?.list) && result.list.length === 1 && result.list[0]?.accountType === 'UNIFIED');
  const account = result.list[0];
  coins(account.coin);
  return account;
}

async function report(network, read) {
  const account = unified(await read('wallet'));
  const notes = [];
  let usdt = account.coin.find(row => row.coin === 'USDT');
  if (!usdt) {
    // Bybit can omit zero-balance coins. Never infer zero from an absent record.
    try {
      usdt = unified(await read('usdt')).coin.find(row => row.coin === 'USDT');
    } catch (error) {
      notes.push(color('USDT 钱包查询未完成', 'warning') + '，' + safeMessage(error));
    }
  }

  let spot = amount(null, 'available', 'USDT');
  if (network === 'mainnet') {
    try {
      const quota = await read('spot');
      check(quota?.symbol === 'BTCUSDT' && quota.side === 'Buy');
      // maxTradeAmount can include loans. Only spotMaxTradeAmount excludes them.
      spot = amount(quota.spotMaxTradeAmount, 'available', 'USDT');
    } catch (error) {
      notes.push(color('现货可用额查询未完成', 'warning') + '，' + safeMessage(error));
    }
  }

  const lines = [
    networkLabel(network) + ' ' + color('Bybit 统一交易账户', 'title')
      + '  |  ' + color('只读', 'success') + '  |  ' + new Date().toISOString(),
    color('USDT 钱包余额') + '       ' + amount(usdt?.walletBalance, 'amount', 'USDT'),
    color('现货买入可用', 'info') + '        ' + spot + '  '
      + color(network === 'demo' ? '（Demo 钱包不提供现货买入额度）' : '(BTCUSDT，不含可借额度)', 'info'),
    color('USDT 现货挂单冻结', 'warning') + '   ' + amount(usdt?.locked, 'frozen', 'USDT'),
    color('账户总权益', 'title') + '          ' + amount(account.totalEquity, 'equity', 'USD'),
    color('账户可用余额') + '        ' + amount(account.totalAvailableBalance, 'available', 'USD'),
    color('永续及期货未实现盈亏', 'info') + '  ' + amount(account.totalPerpUPL, 'profit', 'USD'),
    '', color('统一交易账户各币种', 'title') + color('（钱包、冻结、借款均以该币种计）', 'info'),
  ];
  for (const row of account.coin) {
    lines.push(color(row.coin) + '  ' + color('钱包', 'secondary') + ' ' + amount(row.walletBalance)
      + '  ' + color('现货挂单冻结', 'secondary') + ' ' + amount(row.locked, 'frozen')
      + '  ' + color('借款', 'secondary') + ' ' + amount(row.borrowAmount, 'debt')
      + '  ' + color('折合', 'secondary') + ' ' + amount(row.usdValue, 'equity', 'USD'));
  }
  if (!account.coin.length) lines.push(color('交易所未返回非零资产或负债。', 'warning'));

  if (network === 'mainnet') {
    lines.push('', color('资金账户（单独列示）', 'title'));
    try {
      const fund = await read('funding');
      check(fund?.accountType === 'FUND');
      const balances = coins(fund.balance).map(row => color(row.coin) + '  '
        + color('钱包', 'secondary') + ' ' + amount(row.walletBalance)
        + '  ' + color('可划转', 'secondary') + ' ' + amount(row.transferBalance, 'available'));
      lines.push(...(balances.length ? balances : [color('交易所未返回资金账户币种。', 'warning')]));
    } catch (error) {
      lines.push(color('资金账户查询未完成', 'warning') + '，' + safeMessage(error));
    }
  }
  lines.push('', ...notes, color('— 表示未返回或不适用。合约盈亏不含现货持仓成本盈亏。', 'info'));
  return lines.join('\n');
}

export async function showBalance(network, demoSettings) {
  let client;
  try {
    if (network === 'demo') {
      console.log(await report(network, query => demoWallet(demoSettings, query)));
      return;
    }
    if (network !== 'mainnet' || demoSettings) throw new BalanceError('余额查询网络不匹配。');
    const { Client } = await import('@modelcontextprotocol/sdk/client/index.js');
    const { bybitTransport } = await import('./bybit_client.mjs');
    client = new Client({ name: 'friestrader-balance', version: '1.0.0' });
    await client.connect(bybitTransport('mainnet'));
    const { tools } = await client.listTools();
    console.log(await report(network, query => request(client, tools, query)));
  } catch (error) {
    console.error(networkLabel(network, process.stderr) + ' '
      + errorLabel('余额查询失败') + '，' + safeMessage(error));
    process.exitCode = 1;
  } finally {
    await client?.close();
  }
}
