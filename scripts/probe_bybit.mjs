import { Client } from '@modelcontextprotocol/sdk/client/index.js';
import { bybitTransport } from './bybit_client.mjs';
import { color, errorLabel } from './terminal.mjs';

const required = ['getServerTime', 'getInstrumentsInfo', 'getTickers', 'getMarketKline', 'getOrderbook'];
const client = new Client({ name: 'friestrader-probe', version: '1.0.0' });
class ProbeError extends Error {}

async function probe() {
  const args = process.argv.slice(2);
  if (args.length && (args.length !== 1 || args[0] !== '--list')) {
    throw new ProbeError('请使用 node scripts/probe_bybit.mjs [--list]');
  }
  await client.connect(bybitTransport());
  const { tools } = await client.listTools();
  for (const name of required) {
    const tool = tools.find(t => t.name === name);
    if (!tool) throw new ProbeError(`缺少 MCP 工具 ${name}`);
    if (tool.annotations?.readOnlyHint !== true) throw new ProbeError(`${name} 未标记为只读`);
  }
  console.log(color('Bybit MCP 只读工具检查通过', 'success') + ' | ' + required.join('、'));
  if (args[0] === '--list') return;

  const response = await client.callTool({
    name: 'getTickers', arguments: { category: 'spot', symbol: 'BTCUSDT' },
  });
  const text = response.content?.find(block => block.type === 'text')?.text;
  if (response.isError || !text) throw new ProbeError('getTickers 未返回有效行情，请检查网络。');
  let data;
  try {
    data = JSON.parse(text);
  } catch {
    throw new ProbeError('getTickers 返回的行情格式异常。');
  }
  if (data?.retCode !== 0) {
    throw new ProbeError(Number.isSafeInteger(data?.retCode)
      ? `getTickers 返回错误码 ${data.retCode}` : 'getTickers 未返回有效状态码。');
  }
  const ticker = data.result?.list?.[0];
  const price = Number(ticker?.lastPrice);
  if (data.result?.category !== 'spot' || ticker?.symbol !== 'BTCUSDT' ||
      typeof ticker.lastPrice !== 'string' || !Number.isFinite(price) || price <= 0) {
    throw new ProbeError('未取得有效的 BTCUSDT 现货最新价。');
  }
  console.log(color('Bybit 现货 BTCUSDT 最新价') + ' ' + color(ticker.lastPrice + ' USDT', 'price'));
}

try {
  await probe();
} catch (error) {
  const reason = error instanceof ProbeError ? error.message : '请检查本地配置、MCP 服务和网络连接。';
  console.error(errorLabel('Bybit MCP 检查失败') + '，' + reason);
  process.exitCode = 1;
} finally {
  await client.close();
}
