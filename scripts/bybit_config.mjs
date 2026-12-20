// No I/O at import time: public market research must never open private settings.
import { lstatSync, readFileSync } from 'node:fs';

const configFile = new URL('../config.json', import.meta.url);
const required = new URL('../.friestrader/config.required', import.meta.url);
const fields = ['BYBIT_NETWORK', 'BYBIT_API_KEY', 'BYBIT_API_SECRET', 'BYBIT_API_PRIVATE_KEY_PATH'];
const record = value => value !== null && typeof value === 'object' && !Array.isArray(value);

export class ConfigError extends Error {
  constructor() {
    super('请检查根目录 config.json 是否存在，格式、版本及凭据分组是否正确。');
  }
}

// JSON.parse keeps the last duplicate. A valid JSON document has one unquoted
// colon per property, including keys whose spelling used Unicode escapes.
function parse(text) {
  let properties = 0;
  const value = JSON.parse(text, (_, item) => {
    if (record(item)) properties += Object.keys(item).length;
    if (typeof item === 'number' && !Number.isFinite(item)) throw new ConfigError();
    return item;
  });
  const separators = text.replace(/"(?:[^"\\]|\\.)*"/g, '').split(':').length - 1;
  if (properties !== separators || !record(value) || value.version !== 1) throw new ConfigError();
  return value;
}

export function readConfig() {
  try {
    // Only an uninitialized legacy installation can use the old credential files.
    // A dangling link, unreadable file or malformed document must block that fallback.
    const stat = lstatSync(configFile, { throwIfNoEntry: false });
    if (!stat) {
      if (lstatSync(required, { throwIfNoEntry: false })) throw new ConfigError();
      return undefined;
    }
    if (!stat.isFile()) throw new ConfigError();
    return parse(new TextDecoder('utf-8', { fatal: true }).decode(readFileSync(configFile)));
  } catch {
    // Filesystem and JSON errors may disclose paths or portions of a secret.
    throw new ConfigError();
  }
}

export function credentialGroup(config, network, role) {
  const group = config.credentials?.[network]?.[role];
  if (!record(group) || group.BYBIT_NETWORK !== network || !Object.hasOwn(group, 'BYBIT_API_KEY')) {
    throw new ConfigError();
  }
  for (const [name, value] of Object.entries(group)) {
    if (!fields.includes(name) || typeof value !== 'string' || /[\x00-\x1f]/.test(value)
        || (name !== 'BYBIT_API_PRIVATE_KEY_PATH' && /[^!-~]/.test(value))) {
      throw new ConfigError();
    }
  }
  return group;
}
