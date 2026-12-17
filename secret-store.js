'use strict';

/**
 * Admin AI API settings + key storage (main process / Node only).
 *
 * The API key is encrypted with Electron safeStorage and stored in its own
 * file under userData. It is never written to workbench-data.json, never
 * logged, and never sent back to the renderer. When OS encryption is
 * unavailable the key is kept in memory for the session only.
 */

const fs = require('node:fs/promises');
const path = require('node:path');

function createSecretStore({ userDataDir, safeStorage }) {
  const settingsFile = path.join(userDataDir, 'admin-ai-settings.json');
  let memoryKey = '';
  let memoryKeyIsSessionOnly = false;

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

  async function readSettingsFile() {
    try {
      const raw = await fs.readFile(settingsFile, 'utf8');
      const parsed = JSON.parse(raw);
      return parsed && typeof parsed === 'object' ? parsed : {};
    } catch {
      return {};
    }
  }

  async function writeSettingsFile(settings) {
    await fs.mkdir(path.dirname(settingsFile), { recursive: true });
    const tmp = `${settingsFile}.tmp`;
    await fs.writeFile(tmp, JSON.stringify(settings, null, 2), 'utf8');
    await fs.rename(tmp, settingsFile);
  }

  /** Public status for the renderer. Never contains the key itself. */
  async function getStatus() {
    const stored = await readSettingsFile();
    const hasEncryptedKey = typeof stored.encryptedKey === 'string' && stored.encryptedKey.length > 0;
    return {
      baseUrl: String(stored.baseUrl || ''),
      model: String(stored.model || ''),
      hasKey: Boolean(memoryKey || hasEncryptedKey),
      keyStorage: memoryKeyIsSessionOnly && memoryKey
        ? 'session'
        : hasEncryptedKey
          ? 'encrypted'
          : memoryKey
            ? 'session'
            : 'none',
      encryptionAvailable: await encryptionAvailable(),
    };
  }

  /** Decrypt (or return the in-memory) key for main-process API calls only. */
  async function getApiKey() {
    if (memoryKey) return memoryKey;
    const stored = await readSettingsFile();
    if (!stored.encryptedKey) return '';
    if (!(await encryptionAvailable())) return '';
    try {
      memoryKey = await decryptText(Buffer.from(stored.encryptedKey, 'base64'));
      memoryKeyIsSessionOnly = false;
      return memoryKey;
    } catch {
      return '';
    }
  }

  /**
   * Save baseUrl/model and optionally a new key.
   * apiKey === undefined/'' keeps the existing key; clearKey removes it.
   */
  async function saveSettings({ baseUrl, model, apiKey, clearKey } = {}) {
    const stored = await readSettingsFile();
    const next = {
      baseUrl: String(baseUrl ?? stored.baseUrl ?? '').trim(),
      model: String(model ?? stored.model ?? '').trim(),
    };
    if (clearKey) {
      memoryKey = '';
      memoryKeyIsSessionOnly = false;
    } else if (typeof apiKey === 'string' && apiKey.trim()) {
      const key = apiKey.trim();
      if (await encryptionAvailable()) {
        next.encryptedKey = (await encryptText(key)).toString('base64');
        memoryKey = key;
        memoryKeyIsSessionOnly = false;
      } else {
        // No OS encryption: session-only, never persisted in plaintext.
        memoryKey = key;
        memoryKeyIsSessionOnly = true;
      }
    } else if (stored.encryptedKey && !memoryKeyIsSessionOnly) {
      next.encryptedKey = stored.encryptedKey;
    }
    await writeSettingsFile(next);
    return getStatus();
  }

  return { settingsFile, getStatus, getApiKey, saveSettings, encryptionAvailable };
}

/**
 * Generic encrypted token store (one named token per file), same rules as
 * the API-key store: safeStorage-encrypted at rest, session-only memory
 * fallback, never returned to the renderer.
 */
function createTokenStore({ userDataDir, safeStorage, fileName }) {
  const tokenFile = path.join(userDataDir, fileName || 'token.json');
  let memoryToken = '';
  let sessionOnly = false;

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
      const parsed = JSON.parse(await fs.readFile(tokenFile, 'utf8'));
      return parsed && typeof parsed === 'object' ? parsed : {};
    } catch {
      return {};
    }
  }

  async function hasToken() {
    if (memoryToken) return true;
    const stored = await readFile();
    return typeof stored.encryptedToken === 'string' && stored.encryptedToken.length > 0;
  }

  async function getToken() {
    if (memoryToken) return memoryToken;
    const stored = await readFile();
    if (!stored.encryptedToken || !(await encryptionAvailable())) return '';
    try {
      memoryToken = await decryptText(Buffer.from(stored.encryptedToken, 'base64'));
      sessionOnly = false;
      return memoryToken;
    } catch {
      return '';
    }
  }

  /** Empty value clears the token. Returns { hasToken, storage }. */
  async function saveToken(value) {
    const token = String(value || '').trim();
    memoryToken = '';
    sessionOnly = false;
    if (!token) {
      await fs.rm(tokenFile, { force: true }).catch(() => {});
      return { hasToken: false, storage: 'none' };
    }
    if (await encryptionAvailable()) {
      const encryptedToken = (await encryptText(token)).toString('base64');
      await fs.mkdir(path.dirname(tokenFile), { recursive: true });
      const tmp = `${tokenFile}.tmp`;
      await fs.writeFile(tmp, JSON.stringify({ encryptedToken }, null, 2), 'utf8');
      await fs.rename(tmp, tokenFile);
      memoryToken = token;
      return { hasToken: true, storage: 'encrypted' };
    }
    memoryToken = token;
    sessionOnly = true;
    return { hasToken: true, storage: 'session' };
  }

  return { hasToken, getToken, saveToken, encryptionAvailable };
}

module.exports = { createSecretStore, createTokenStore };
