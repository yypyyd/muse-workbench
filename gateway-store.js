'use strict';

/**
 * Per-owner gateway settings + key storage (main process / Node only).
 *
 * Owners are 'admin' or a top-level account id. Each owner has its own
 * loopback gateway base URL / model and its own gateway API key. Keys are
 * encrypted with Electron safeStorage into gateway-settings.json under
 * userData; they never enter workbench-data.json, logs, or the renderer.
 * When OS encryption is unavailable keys stay in memory for the session.
 */

const fs = require('node:fs/promises');
const path = require('node:path');
const crypto = require('node:crypto');
const Gateway = require('./gateway');

function ownerKey(owner) {
  const text = String(owner ?? '').trim();
  if (text === 'admin') return 'admin';
  if (/^\d+$/.test(text)) return `account-${text}`;
  throw new Error('网关归属无效（应为 Admin 或顶层账号）');
}

function createGatewayStore({ userDataDir, safeStorage }) {
  const settingsFile = path.join(userDataDir, 'gateway-settings.json');
  const memoryKeys = new Map(); // ownerKey -> { key, sessionOnly }

  // Sync safeStorage first: on Windows the async variants proved
  // unreliable for round-tripping stored secrets across restarts
  // (decrypt returned values GitHub rejected). The sync APIs are the
  // proven path; async stays as a fallback if sync ever disappears.
  async function encryptionAvailable() {
    try {
      if (!safeStorage) return false;
      if (typeof safeStorage.isEncryptionAvailable === 'function') {
        return Boolean(safeStorage.isEncryptionAvailable());
      }
      return Boolean(await safeStorage.isAsyncEncryptionAvailable());
    } catch {
      return false;
    }
  }

  async function encryptText(text) {
    if (typeof safeStorage.encryptString === 'function') {
      return safeStorage.encryptString(text);
    }
    return safeStorage.encryptStringAsync(text);
  }

  async function decryptText(buffer) {
    if (typeof safeStorage.decryptString === 'function') {
      try {
        return safeStorage.decryptString(buffer);
      } catch {
        if (typeof safeStorage.decryptStringAsync !== 'function') throw new Error('decrypt failed');
      }
    }
    return safeStorage.decryptStringAsync(buffer);
  }

  async function readFile() {
    try {
      const parsed = JSON.parse(await fs.readFile(settingsFile, 'utf8'));
      return parsed && typeof parsed === 'object' ? parsed : {};
    } catch {
      return {};
    }
  }

  async function writeFile(data) {
    await fs.mkdir(path.dirname(settingsFile), { recursive: true });
    const tmp = `${settingsFile}.tmp`;
    await fs.writeFile(tmp, JSON.stringify(data, null, 2), 'utf8');
    await fs.rename(tmp, settingsFile);
  }

  function defaultPortFor(owner) {
    return ownerKey(owner) === 'admin'
      ? Gateway.DEFAULT_ADMIN_PORT
      : Gateway.DEFAULT_ADMIN_PORT + (Number(String(owner)) % 1000) + 1;
  }

  /** Public status for the renderer. Never contains the key itself. */
  async function getStatus(owner) {
    const key = ownerKey(owner);
    const stored = (await readFile())[key] || {};
    const memory = memoryKeys.get(key);
    const hasEncryptedKey = typeof stored.encryptedKey === 'string' && stored.encryptedKey.length > 0;
    return {
      owner: String(owner),
      baseUrl: stored.baseUrl || `http://127.0.0.1:${defaultPortFor(owner)}/v1`,
      model: String(stored.model || 'muse'),
      hasKey: Boolean(memory?.key || hasEncryptedKey),
      keyStorage: memory?.sessionOnly && memory?.key
        ? 'session'
        : hasEncryptedKey
          ? 'encrypted'
          : memory?.key
            ? 'session'
            : 'none',
      encryptionAvailable: await encryptionAvailable(),
    };
  }

  async function getApiKey(owner) {
    const key = ownerKey(owner);
    const memory = memoryKeys.get(key);
    if (memory?.key) return memory.key;
    const stored = (await readFile())[key] || {};
    if (!stored.encryptedKey || !(await encryptionAvailable())) return '';
    try {
      const decrypted = await decryptText(Buffer.from(stored.encryptedKey, 'base64'));
      memoryKeys.set(key, { key: decrypted, sessionOnly: false });
      return decrypted;
    } catch {
      return '';
    }
  }

  /** Save baseUrl/model and optionally a new key; clearKey removes it. */
  async function saveSettings(owner, { baseUrl, model, apiKey, clearKey } = {}) {
    const key = ownerKey(owner);
    const all = await readFile();
    const stored = all[key] || {};
    const next = {
      baseUrl: baseUrl ? Gateway.normalizeGatewayBaseUrl(baseUrl, defaultPortFor(owner)) : (stored.baseUrl || ''),
      model: String(model ?? stored.model ?? 'muse').trim().slice(0, 120) || 'muse',
    };
    if (clearKey) {
      memoryKeys.delete(key);
    } else if (typeof apiKey === 'string' && apiKey.trim()) {
      const value = apiKey.trim();
      if (await encryptionAvailable()) {
        next.encryptedKey = (await encryptText(value)).toString('base64');
        memoryKeys.set(key, { key: value, sessionOnly: false });
      } else {
        memoryKeys.set(key, { key: value, sessionOnly: true });
      }
    } else if (stored.encryptedKey && !memoryKeys.get(key)?.sessionOnly) {
      next.encryptedKey = stored.encryptedKey;
    }
    all[key] = next;
    await writeFile(all);
    return getStatus(owner);
  }

  /** Generate (or return) a random local gateway key for the sidecar. */
  async function ensureApiKey(owner) {
    const existing = await getApiKey(owner);
    if (existing) return existing;
    const generated = `gw-${crypto.randomBytes(24).toString('base64url')}`;
    await saveSettings(owner, { apiKey: generated });
    return generated;
  }

  async function clearOwner(owner) {
    const key = ownerKey(owner);
    memoryKeys.delete(key);
    const all = await readFile();
    delete all[key];
    await writeFile(all);
    return getStatus(owner);
  }

  return { settingsFile, getStatus, getApiKey, saveSettings, ensureApiKey, clearOwner, encryptionAvailable, ownerKey };
}

module.exports = { createGatewayStore, ownerKey };
