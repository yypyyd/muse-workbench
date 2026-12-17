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

  function encryptionAvailable() {
    try {
      return Boolean(safeStorage && safeStorage.isEncryptionAvailable());
    } catch {
      return false;
    }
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
      encryptionAvailable: encryptionAvailable(),
    };
  }

  /** Decrypt (or return the in-memory) key for main-process API calls only. */
  async function getApiKey() {
    if (memoryKey) return memoryKey;
    const stored = await readSettingsFile();
    if (!stored.encryptedKey) return '';
    if (!encryptionAvailable()) return '';
    try {
      memoryKey = safeStorage.decryptString(Buffer.from(stored.encryptedKey, 'base64'));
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
      if (encryptionAvailable()) {
        next.encryptedKey = safeStorage.encryptString(key).toString('base64');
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

module.exports = { createSecretStore };
