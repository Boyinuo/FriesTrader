// Format terminal output only. Never decorate data or the MCP stdio protocol.
const colors = {
  label: 96, secondary: 93, warning: 93, title: 95, info: 94,
  success: 92, error: 91, demo: 94, mainnet: 93,
  amount: '1;93', available: '1;92', equity: '1;96', price: '1;96',
  frozen: '1;95', debt: '1;91', profit: '1;92', loss: '1;91', neutral: 90,
};

export function color(text, role = 'label', stream = process.stdout) {
  const { NO_COLOR, FORCE_COLOR, TERM } = process.env;
  if (NO_COLOR || FORCE_COLOR === '0') return text;
  const force = ['1', '2', '3'].includes(FORCE_COLOR);
  if (!force && (!stream.isTTY || TERM?.toLowerCase() === 'dumb')) return text;
  return '\x1b[' + colors[role] + 'm' + text + '\x1b[0m';
}

export function errorLabel(text) {
  return color(text, 'error', process.stderr);
}

export function networkLabel(network, stream = process.stdout) {
  if (network === 'demo') return color('[Demo 模拟盘]', 'demo', stream);
  if (network === 'mainnet') return color('[主网]', 'mainnet', stream);
  throw new Error('不支持的 Bybit 网络。');
}
