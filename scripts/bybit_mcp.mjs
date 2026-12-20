// Public research never reads a credential file. Only mainnet uses the MCP server.
import { readFileSync } from 'node:fs';
import { createPrivateKey } from 'node:crypto';
import { resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { ConfigError, credentialGroup, readConfig } from './bybit_config.mjs';
import { color, errorLabel, networkLabel } from './terminal.mjs';

const root = fileURLToPath(new URL('../', import.meta.url));
const rsaPath = 'BYBIT_API_PRIVATE_KEY_PATH';
const credentialFields = ['BYBIT_API_KEY', 'BYBIT_API_SECRET', rsaPath];
const allowed = new Set([...credentialFields, 'BYBIT_NETWORK', 'BYBIT_TESTNET']);
const files = { demo: '.env.demo', mainnet: '.env' };

class SettingsError extends Error {}

function legacySettings(network) {
  const file = files[network];
  let text;
  try {
    text = readFileSync(resolve(root, file), 'utf8');
  } catch (error) {
    if (error.code === 'ENOENT') return {};
    throw new SettingsError('无法读取项目根目录的 ' + file + ' 文件。');
  }
  const settings = {};
  for (const raw of text.split(/\r?\n/)) {
    const line = raw.trim();
    if (!line || line.startsWith('#')) continue;
    // One literal value per line. Never evaluate shell expressions or load NODE_OPTIONS.
    const match = /^([A-Za-z_]\w*)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s#'"]*))\s*(?:#.*)?$/.exec(line);
    if (!match) throw new SettingsError(file + ' 格式有误，请按 NAME=value 格式每行填写一项。');
    const [, name, doubleQuoted, singleQuoted, bare] = match;
    if (!name.toUpperCase().startsWith('BYBIT_')) continue;
    if (!allowed.has(name) || Object.hasOwn(settings, name)) {
      throw new SettingsError(file + ' 中有未知或重复的 Bybit 配置项，请对照 templates/' + file + '.example 检查。');
    }
    const value = doubleQuoted ?? singleQuoted ?? bare;
    if (value.includes('\0') || (name !== rsaPath && /\s/.test(value))) {
      throw new SettingsError(file + ' 中的 Bybit 配置含无效的空白字符或空字符。');
    }
    settings[name] = value;
  }
  // Historically .env without BYBIT_TESTNET also meant mainnet. Demo always needs an explicit tag.
  if (network === 'demo') {
    if (settings.BYBIT_NETWORK !== 'demo' || Object.hasOwn(settings, 'BYBIT_TESTNET')) {
      throw new SettingsError('.env.demo 必须设置 BYBIT_NETWORK=demo，不能使用 BYBIT_TESTNET。');
    }
  } else if ((settings.BYBIT_NETWORK ?? 'mainnet') !== 'mainnet'
             || (settings.BYBIT_TESTNET ?? 'false') !== 'false') {
    throw new SettingsError('.env 仅用于主网，请设置 BYBIT_NETWORK=mainnet 并移除 BYBIT_TESTNET。');
  }
  return settings;
}

function readSettings(network) {
  const config = readConfig();
  const file = config ? 'config.json credentials.' + network + '.readonly' : files[network];
  const settings = config ? credentialGroup(config, network, 'readonly') : legacySettings(network);
  if (settings[rsaPath]) {
    if (settings.BYBIT_API_SECRET) {
      throw new SettingsError(file + ' 中的 BYBIT_API_PRIVATE_KEY_PATH 和 BYBIT_API_SECRET 只能填写一项。');
    }
    settings[rsaPath] = resolve(root, settings[rsaPath]);
    try {
      const key = createPrivateKey({ key: readFileSync(settings[rsaPath]), format: 'pem' });
      if (key.asymmetricKeyType === 'rsa' && key.asymmetricKeyDetails.modulusLength >= 2048) {
        settings.privateKey = key;
      }
    } catch {
      // Never print filesystem or OpenSSL errors, which can contain private paths.
    }
    if (!settings.privateKey) {
      throw new SettingsError('请检查 ' + file + ' 中的 BYBIT_API_PRIVATE_KEY_PATH，需使用未加密且至少为 2048 位的 RSA 私钥 PEM 文件。');
    }
  } else if (Boolean(settings.BYBIT_API_KEY) !== Boolean(settings.BYBIT_API_SECRET)) {
    throw new SettingsError('请在 ' + file + ' 中填写 BYBIT_API_KEY 和对应的 BYBIT_API_SECRET 或 BYBIT_API_PRIVATE_KEY_PATH，或将凭据全部留空。');
  }
  return { settings, file };
}

function checkSettings(network) {
  const { settings, file } = readSettings(network);
  let auth = '未配置只读凭据，请填写 ' + file;
  if (settings[rsaPath]) {
    auth = settings.BYBIT_API_KEY ? '已配置 RSA（仅检查本地配置）' : 'RSA 私钥已就绪，待填写 BYBIT_API_KEY';
  } else if (settings.BYBIT_API_SECRET) {
    auth = '已配置 HMAC（仅检查本地配置）';
  }
  console.log(color('Bybit 只读账户') + ' | ' + networkLabel(network) + ' | '
    + color(auth, settings.BYBIT_API_KEY ? 'success' : 'warning'));
}

function requireCredentials(network) {
  const { settings, file } = readSettings(network);
  if (!settings.BYBIT_API_KEY) {
    throw new SettingsError('请先在项目 ' + file + ' 中填写 BYBIT_API_KEY，并配置 RSA 私钥路径或 HMAC 密钥。');
  }
  if (process.env.NODE_TLS_REJECT_UNAUTHORIZED === '0') {
    throw new SettingsError('请启用 TLS 证书验证后再查询余额。');
  }
  return settings;
}

async function serve(settings = {}) {
  for (const name of Object.keys(process.env)) {
    if (name.toUpperCase().startsWith('BYBIT_')) delete process.env[name];
  }
  process.env.BYBIT_TESTNET = 'false';
  for (const name of credentialFields) {
    if (settings[name]) process.env[name] = settings[name];
  }
  await import('bybit-official-trading-server');
}

const [mode = '--public', network, ...extra] = process.argv.slice(2);
try {
  if (extra.length) throw new SettingsError('参数过多。');
  if (mode === '--check' && network === undefined) {
    for (const name of ['demo', 'mainnet']) {
      try {
        checkSettings(name);
      } catch (error) {
        if (!(error instanceof SettingsError || error instanceof ConfigError)) throw error;
        console.error(networkLabel(name, process.stderr), errorLabel(error.message));
        process.exitCode = 1;
      }
    }
  } else if (mode === '--balance' && (network === undefined || Object.hasOwn(files, network))) {
    const selected = network ?? 'demo';
    const settings = requireCredentials(selected);
    const { showBalance } = await import('./bybit_balance.mjs');
    await showBalance(selected, selected === 'demo' ? settings : undefined);
  } else if (mode === '--balance-server' && network === 'mainnet') {
    await serve(requireCredentials('mainnet'));
  } else if (mode === '--public' && network === undefined) {
    await serve();
  } else {
    throw new SettingsError('参数无效。余额查询只接受 --balance demo 或 --balance mainnet。');
  }
} catch (error) {
  const message = error instanceof SettingsError || error instanceof ConfigError
    ? error.message : '无法启动 Bybit 服务，请检查本地依赖和配置。';
  if (mode === '--balance' && Object.hasOwn(files, network ?? 'demo')) {
    console.error(networkLabel(network ?? 'demo', process.stderr), errorLabel(message));
  } else {
    console.error(mode === '--check' || mode === '--balance' ? errorLabel(message) : message);
  }
  process.exitCode = 1;
}
