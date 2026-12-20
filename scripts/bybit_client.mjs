import { fileURLToPath } from 'node:url';
import { createInterface } from 'node:readline';
import { DEFAULT_INHERITED_ENV_VARS, StdioClientTransport } from '@modelcontextprotocol/sdk/client/stdio.js';
import { color, errorLabel } from './terminal.mjs';

export function bybitTransport(network) {
  if (network !== undefined && network !== 'mainnet') {
    throw new Error('只读 MCP 仅用于主网，Demo 余额使用独立接口。');
  }
  // Mask the SDK's inherited environment except for OS essentials and the local proxy.
  const env = Object.fromEntries(DEFAULT_INHERITED_ENV_VARS.map(key =>
    [key, ['SYSTEMROOT', 'PATH', 'TEMP'].includes(key) ? process.env[key] : undefined]
  ));
  for (const key of ['HTTP_PROXY', 'HTTPS_PROXY', 'NO_PROXY']) {
    if (process.env[key]) env[key] = process.env[key];
  }
  env.NODE_USE_ENV_PROXY = '1';
  const transport = new StdioClientTransport({
    command: process.execPath,
    args: ['scripts/bybit_mcp.mjs', ...(network ? ['--balance-server', network] : ['--public'])],
    cwd: fileURLToPath(new URL('../', import.meta.url)),
    env,
    // The upstream server can include private paths in startup diagnostics.
    stderr: network ? 'ignore' : 'pipe',
  });
  if (!network) {
    // Keep the public server's integrity warnings visible without echoing raw diagnostics.
    createInterface({ input: transport.stderr }).on('line', line => {
      if (line.includes('integrity check skipped')) {
        console.error(color('网络不可用，Bybit MCP 已跳过完整性检查。', 'warning', process.stderr));
      } else if (line.includes('Integrity check FAILED')) {
        console.error(errorLabel('Bybit MCP 完整性检查失败，服务已停止。请核对安装包。'));
      } else if (line.includes('Upgrade Required')) {
        console.error(errorLabel('Bybit MCP 版本过旧，请更新依赖后重试。'));
      } else if (line.includes('.env') || line.includes('config.json')) {
        console.error(errorLabel('请运行 python friestrader.py check 检查项目配置。'));
      }
    });
  }
  return transport;
}
