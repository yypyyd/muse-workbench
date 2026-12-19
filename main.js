'use strict';

const { app, BrowserWindow, WebContentsView, clipboard, dialog, ipcMain, safeStorage, session, shell } = require('electron');
const fs = require('node:fs/promises');
const path = require('node:path');
const crypto = require('node:crypto');
const { parseCookieFile } = require('./cookies');
const { readZipEntries } = require('./archive');
const Handbook = require('./handbook');
const AdminAI = require('./admin-ai');
const Gateway = require('./gateway');
const { createSecretStore, createTokenStore } = require('./secret-store');
const { createUpdateChecker, CHECK_INTERVAL_MS, INSTALL_RETRY_DELAY_MS, shortSha } = require('./update-checker');
const { createGatewayStore } = require('./gateway-store');
const { createGatewayManager } = require('./gateway-manager');

if (process.env.MUSE_WORKBENCH_NO_SANDBOX === '1') {
  app.commandLine.appendSwitch('no-sandbox');
}

const SMOKE = process.env.MUSE_WORKBENCH_SMOKE === '1';
if (SMOKE) {
  // Isolated fresh profile: smoke verifies the Admin-only empty state and
  // the add-Muse flow without touching real user data.
  const smokeDir = process.env.MUSE_WORKBENCH_SMOKE_USERDATA
    || require('node:fs').mkdtempSync(require('node:path').join(require('node:os').tmpdir(), 'muse-workbench-smoke-'));
  app.setPath('userData', smokeDir);
}
let mainWindow = null;

// Single instance: launching the app again focuses the existing window
// instead of opening a second workbench.
if (!SMOKE) {
  const gotSingleInstanceLock = app.requestSingleInstanceLock();
  if (!gotSingleInstanceLock) {
    app.quit();
  } else {
    app.on('second-instance', () => {
      if (mainWindow && !mainWindow.isDestroyed()) {
        if (mainWindow.isMinimized()) mainWindow.restore();
        mainWindow.focus();
      }
    });
  }
}

// Direct-run settings live in workbench-data.json (settings.autoStart /
// settings.autoUpdate, both default true). They only take effect in the
// packaged app: dev runs must not register login items or self-update.
async function readDirectRunSettings() {
  try {
    const raw = await fs.readFile(dataFilePath(), 'utf8');
    const settings = JSON.parse(raw)?.settings || {};
    return {
      autoStart: settings.autoStart !== false,
      autoUpdate: settings.autoUpdate !== false,
      autoPull: settings.autoPull !== false,
    };
  } catch {
    return { autoStart: true, autoUpdate: true, autoPull: true };
  }
}

async function applyDirectRunSettings() {
  if (SMOKE || !app.isPackaged) return;
  const settings = await readDirectRunSettings();
  try {
    app.setLoginItemSettings({ openAtLogin: settings.autoStart, openAsHidden: false });
  } catch { /* login item unsupported on this platform; ignore */ }
  if (settings.autoUpdate) {
    try {
      const { autoUpdater } = require('electron-updater');
      autoUpdater.autoDownload = true;
      autoUpdater.autoInstallOnAppQuit = true;
      autoUpdater.checkForUpdatesAndNotify().catch(() => {});
    } catch { /* updater unavailable (e.g. no release feed yet); ignore */ }
  }
}

// ---- Source-run auto-update loop ----
// Polls GitHub main; when a newer commit exists and the tree is clean it
// fast-forwards, reinstalls deps if needed, reports a heartbeat (when a
// token is configured) and restarts. Packaged builds keep using
// electron-updater instead (no .git checkout present).
const { execFile } = require('node:child_process');
const { promisify } = require('node:util');
const execFileAsync = promisify(execFile);

let updateChecker = null;
let heartbeatTokenStore = null;
let updateStatus = { state: 'idle', localSha: '', remoteSha: '', version: '' };

function withVersion(status) {
  return { ...status, version: app.getVersion() };
}
let updateTimer = null;
let updateInFlight = false;
let lastInstallFailureAt = 0;

function sendUpdateStatus() {
  if (mainWindow && !mainWindow.isDestroyed()) {
    mainWindow.webContents.send('update:status', withVersion(updateStatus));
  }
}

let lastHeartbeatKey = '';
let heartbeatInFlight = false;

async function sendHeartbeatNow() {
  if (!updateChecker || !heartbeatTokenStore || heartbeatInFlight) return false;
  heartbeatInFlight = true;
  try {
    return await sendHeartbeatOnce();
  } finally {
    heartbeatInFlight = false;
  }
}

async function sendHeartbeatOnce() {
  const token = await heartbeatTokenStore.getToken().catch(() => '');
  if (!token) {
    updateStatus = { ...updateStatus, heartbeat: 'no-token' };
    sendUpdateStatus();
    return false;
  }
  const sha = await updateChecker.getLocalHead().catch(() => '');
  const key = `${sha}|${app.getVersion()}`;
  if (key && key === lastHeartbeatKey) return true;
  const result = await updateChecker.heartbeat(token).catch(() => ({ ok: false, reason: 'error' }));
  const ok = Boolean(result && result.ok);
  if (ok) lastHeartbeatKey = key;
  updateStatus = { ...updateStatus, heartbeat: ok ? 'ok' : `failed:${(result && result.reason) || 'error'}` };
  sendUpdateStatus();
  return ok;
}

async function runUpdateCycle({ manual = false } = {}) {
  if (!updateChecker || updateInFlight) return withVersion(updateStatus);
  updateInFlight = true;
  try {
    const settings = await readDirectRunSettings();
    const token = heartbeatTokenStore ? await heartbeatTokenStore.getToken().catch(() => '') : '';
    const result = await updateChecker.check(token);
    updateStatus = { ...result, checkedAt: new Date().toISOString() };
    sendUpdateStatus();
    const installRetryDue = manual || Date.now() - lastInstallFailureAt >= INSTALL_RETRY_DELAY_MS;
    if ((result.state === 'update-available' || result.state === 'install-pending') && (settings.autoPull || manual) && installRetryDue) {
      updateStatus = { ...updateStatus, state: 'updating' };
      sendUpdateStatus();
      const applied = await updateChecker.apply();
      if (applied.ok) {
        lastInstallFailureAt = 0;
        updateStatus = {
          state: 'updated',
          localSha: applied.after,
          remoteSha: applied.after,
          installed: applied.installed,
          checkedAt: new Date().toISOString(),
        };
        sendUpdateStatus();
        await sendHeartbeatNow();
        if (!app.isPackaged && !SMOKE) {
          // npm start runs: relaunch onto the new code. Under
          // electronmon (npm run dev) the file watcher restarts us.
          setTimeout(() => { app.relaunch(); app.exit(0); }, 1200);
        }
      } else {
        if (applied.reason === 'install-failed') lastInstallFailureAt = Date.now();
        updateStatus = { ...updateStatus, state: applied.reason || 'update-failed' };
        sendUpdateStatus();
      }
    }
    void sendHeartbeatNow();
    return withVersion(updateStatus);
  } catch {
    updateStatus = { ...updateStatus, state: updateStatus.state === 'updating' ? 'update-failed' : 'check-failed' };
    sendUpdateStatus();
    return withVersion(updateStatus);
  } finally {
    updateInFlight = false;
  }
}

function startUpdateLoop() {
  if (SMOKE || app.isPackaged) return;
  const appDir = __dirname;
  updateChecker = createUpdateChecker({
    appDir,
    execFileFn: (cmd, args, opts) => execFileAsync(cmd, args, { timeout: 180000, maxBuffer: 4 * 1024 * 1024, ...opts }),
    fetchFn: (url, options = {}) => fetch(url, { ...options, signal: AbortSignal.timeout(20000) }),
    version: app.getVersion(),
    machine: require('node:os').hostname(),
  });
  heartbeatTokenStore = createTokenStore({
    userDataDir: app.getPath('userData'),
    safeStorage,
    fileName: 'heartbeat-token.json',
  });
  updateChecker.cleanupOldElectronDists().catch(() => {});
  setTimeout(() => { runUpdateCycle().then(() => sendHeartbeatNow()); }, 5000);
  updateTimer = setInterval(() => { runUpdateCycle(); }, CHECK_INTERVAL_MS);
  updateTimer.unref?.();
}

ipcMain.handle('update:get-status', () => withVersion(updateStatus));
ipcMain.handle('update:check', () => runUpdateCycle({ manual: true }));
ipcMain.handle('update:apply', async () => {
  const settings = await readDirectRunSettings();
  if (!settings.autoPull) {
    // Manual apply still respects the clean-tree rule inside apply().
    return runUpdateCycle({ manual: true });
  }
  return runUpdateCycle({ manual: true });
});
ipcMain.handle('heartbeat:status', async () => ({
  hasToken: heartbeatTokenStore ? await heartbeatTokenStore.hasToken().catch(() => false) : false,
}));
ipcMain.handle('heartbeat:set-token', async (_event, { token } = {}) => {
  if (!heartbeatTokenStore) return { hasToken: false, storage: 'none' };
  const result = await heartbeatTokenStore.saveToken(token);
  if (result.hasToken) await sendHeartbeatNow();
  return result;
});

/** Embedded browser views, keyed by 'admin' or `account:${accountId}` (one window per owner). */
const views = new Map(); // key -> { view, partition, attached }
let layout = null; // { bounds, slots: [slot|null], activeKey }
const pendingCookieImports = new Map(); // importId -> { partition, label, cookies, expiresAt } (values never leave main)

function dataFilePath() {
  return path.join(app.getPath('userData'), 'workbench-data.json');
}

let secretStore = null;
function getSecretStore() {
  if (!secretStore) {
    secretStore = createSecretStore({ userDataDir: app.getPath('userData'), safeStorage });
  }
  return secretStore;
}

let gatewayStore = null;
function getGatewayStore() {
  if (!gatewayStore) {
    gatewayStore = createGatewayStore({ userDataDir: app.getPath('userData'), safeStorage });
  }
  return gatewayStore;
}

function gatewaySourceDir() {
  // Packaged: extraResources copies gateway/ next to the app resources.
  // Dev: the source tree next to main.js.
  const packaged = path.join(process.resourcesPath || '', 'gateway', 'muse-gateway');
  try {
    require('node:fs').accessSync(path.join(packaged, 'server.py'));
    return packaged;
  } catch {
    return path.join(__dirname, 'gateway', 'muse-gateway');
  }
}

let gatewayManager = null;
function getGatewayManager() {
  if (!gatewayManager) {
    gatewayManager = createGatewayManager({
      userDataDir: app.getPath('userData'),
      gatewaySourceDir: gatewaySourceDir(),
      getApiKey: (owner) => getGatewayStore().getApiKey(owner),
      ensureApiKey: (owner) => getGatewayStore().ensureApiKey(owner),
    });
  }
  return gatewayManager;
}

// At most 2 gateway sends in flight across all accounts.
const gatewaySendLimiter = Gateway.createLimiter(Gateway.MAX_CONCURRENT_SENDS);

function isHttpUrl(value) {
  try {
    const url = new URL(String(value));
    return url.protocol === 'http:' || url.protocol === 'https:';
  } catch {
    return false;
  }
}

// A WebContentsView whose webContents has been closed (account switch,
// OAuth popup teardown, renderer crash) can report webContents as
// undefined; reading .isDestroyed() on it throws and surfaces as a raw
// IPC error in the UI. Always go through this guard.
function liveWebContents(entry) {
  try {
    const wc = entry && entry.view ? entry.view.webContents : null;
    return wc && !wc.isDestroyed() ? wc : null;
  } catch {
    return null;
  }
}

// Views are keyed by `${ownerKey}::${tabId}` so one account can hold
// several tabs; a missing tabId falls back to the bare owner key.
function tabViewKey(key, tabId) {
  return tabId ? `${key}::${tabId}` : String(key || '');
}

function parseViewKey(viewKey) {
  const text = String(viewKey || '');
  const splitAt = text.indexOf('::');
  if (splitAt < 0) return { key: text, tabId: '' };
  return { key: text.slice(0, splitAt), tabId: text.slice(splitAt + 2) };
}

function sendBrowserState(viewKey) {
  const entry = views.get(viewKey);
  if (!entry || !mainWindow || mainWindow.isDestroyed()) return;
  const wc = liveWebContents(entry);
  if (!wc) return;
  const { key, tabId } = parseViewKey(viewKey);
  mainWindow.webContents.send('browser:state', {
    key,
    tabId,
    viewKey,
    url: wc.getURL(),
    title: wc.getTitle(),
    canGoBack: wc.navigationHistory ? wc.navigationHistory.canGoBack() : wc.canGoBack(),
    canGoForward: wc.navigationHistory ? wc.navigationHistory.canGoForward() : wc.canGoForward(),
    loading: wc.isLoading(),
  });
}

// Present a plain Chrome UA (matching the bundled Chromium) instead of the
// default Electron UA: some sites treat an "Electron/..." UA as an embedded
// webview and their realtime/chat connections misbehave or get risk-flagged.
function chromeUserAgent() {
  const chrome = process.versions.chrome || '130.0.0.0';
  const platform = process.platform === 'win32'
    ? 'Windows NT 10.0; Win64; x64'
    : process.platform === 'darwin'
      ? 'Macintosh; Intel Mac OS X 10_15_7'
      : 'X11; Linux x86_64';
  return `Mozilla/5.0 (${platform}) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/${chrome} Safari/537.36`;
}

// Harmless permissions chat/web apps commonly ask for; device permissions
// (media, geolocation, midi, usb, serial, hid, bluetooth) stay denied.
const ALLOWED_PERMISSIONS = new Set(['notifications', 'fullscreen', 'clipboard-sanitized-write', 'pointerLock']);

function configureSession(partition) {
  const ses = session.fromPartition(partition);
  ses.setUserAgent(chromeUserAgent());
  ses.setPermissionRequestHandler((_wc, permission, callback) => callback(ALLOWED_PERMISSIONS.has(permission)));
  ses.setPermissionCheckHandler((_wc, permission) => ALLOWED_PERMISSIONS.has(permission));
  return ses;
}

// OAuth/connect flows (e.g. Muse's GitHub connector) call window.open and
// treat a null return as "popup blocked". Denying the popup and loading the
// URL in the same view therefore breaks those flows, so http/https popups
// open as real child windows that share this account's session partition
// (same cookies/login state, still no preload or Node access).
function attachWindowOpenHandler(wc, partition) {
  wc.setWindowOpenHandler(({ url }) => {
    if (isHttpUrl(url) || url === 'about:blank') {
      return {
        action: 'allow',
        overrideBrowserWindowOptions: {
          width: 1100,
          height: 800,
          autoHideMenuBar: true,
          backgroundColor: '#0f141b',
          webPreferences: {
            partition,
            contextIsolation: true,
            nodeIntegration: false,
            sandbox: true,
            backgroundThrottling: false,
          },
        },
      };
    }
    if (/^(mailto|tel):/i.test(url)) {
      shell.openExternal(url).catch(() => {});
    }
    return { action: 'deny' };
  });
  wc.on('did-create-window', (child) => {
    configureSession(partition);
    attachWindowOpenHandler(child.webContents, partition);
    child.webContents.on('will-navigate', (event, url) => {
      if (!isHttpUrl(url) && url !== 'about:blank') event.preventDefault();
    });
  });
}

function ensureView(key, partition, initialUrl) {
  const existing = views.get(key);
  if (existing && liveWebContents(existing)) return existing;
  if (existing) {
    // Stale entry (webContents gone): drop it and build a fresh view
    // instead of throwing on the dead reference.
    views.delete(key);
    detach(existing);
  }

  configureSession(partition);
  const view = new WebContentsView({
    webPreferences: {
      partition,
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
      // Keep timers/WebSocket heartbeats alive when the view is detached
      // (drawer open / other account selected) so chat long-connections
      // do not stall in the background.
      backgroundThrottling: false,
      // No preload: embedded pages must never reach the workbench bridge.
    },
  });
  const entry = { view, partition, attached: false };
  views.set(key, entry);

  const wc = view.webContents;
  attachWindowOpenHandler(wc, partition);
  wc.on('will-navigate', (event, url) => {
    if (!isHttpUrl(url) && url !== 'about:blank') event.preventDefault();
  });
  wc.on('before-input-event', (event, input) => {
    if (input.type !== 'keyDown' || !(input.control || input.meta)) return;
    const pressed = String(input.key || '').toLowerCase();
    const action = pressed === 't' ? 'new-tab'
      : pressed === 'w' ? 'close-tab'
        : input.key === 'Tab' ? 'next-tab' : '';
    if (!action || !mainWindow || mainWindow.isDestroyed()) return;
    event.preventDefault();
    mainWindow.webContents.send('browser:shortcut', { ...parseViewKey(key), viewKey: key, action });
  });
  for (const eventName of [
    'did-navigate',
    'did-navigate-in-page',
    'page-title-updated',
    'did-start-loading',
    'did-stop-loading',
    'did-finish-load',
  ]) {
    wc.on(eventName, () => sendBrowserState(key));
  }
  wc.on('did-navigate', (_event, navigatedUrl) => {
    // OAuth callbacks land on muse.ai/hatch?oauth_status=ok and expect a
    // popup opener to close them; in the embedded view that page stays
    // blank. Send the view back to the Muse home so the user lands on a
    // working page instead of a black screen.
    let isOauthLanding = false;
    try {
      const parsed = new URL(navigatedUrl);
      isOauthLanding = parsed.hostname === 'muse.ai'
        && parsed.pathname === '/hatch'
        && parsed.searchParams.get('oauth_status') === 'ok';
    } catch { /* not a URL we care about */ }
    if (!isOauthLanding) return;
    setTimeout(() => {
      const live = liveWebContents(entry);
      if (live && live.getURL() === navigatedUrl) {
        live.loadURL('https://muse.ai/').catch(() => {});
      }
    }, 800);
  });
  const reportLoadError = (errorCode, errorDescription, rawUrl) => {
    if (!mainWindow || mainWindow.isDestroyed()) return;
    let host = '';
    try { host = new URL(rawUrl).hostname; } catch { /* keep empty */ }
    const dedupeKey = `${errorCode}|${host}`;
    const now = Date.now();
    if (entry.lastLoadError?.key === dedupeKey && now - entry.lastLoadError.at < 5000) return;
    entry.lastLoadError = { key: dedupeKey, at: now };
    // Host only: full URLs may carry tokens in the query string.
    mainWindow.webContents.send('browser:load-error', {
      ...parseViewKey(key),
      viewKey: key,
      errorCode,
      errorDescription,
      url: host ? `https://${host}/` : '',
    });
  };
  wc.on('did-fail-load', (_event, errorCode, errorDescription, validatedUrl, isMainFrame) => {
    // Subframe/subresource failures matter too (chat gateways load in
    // frames/workers); -3 is ERR_ABORTED from normal navigation cancels.
    if (errorCode !== -3) reportLoadError(errorCode, errorDescription, validatedUrl);
    if (isMainFrame) sendBrowserState(key);
  });
  wc.on('render-process-gone', (_event, details) => {
    reportLoadError(0, `页面进程退出（${details?.reason || 'unknown'}），可点「清缓存重载」`, wc.getURL());
  });
  wc.on('unresponsive', () => {
    reportLoadError(0, '页面无响应，可点「清缓存重载」', wc.getURL());
  });

  if (isHttpUrl(initialUrl)) {
    wc.loadURL(initialUrl).catch(() => {});
  } else {
    wc.loadURL('about:blank').catch(() => {});
  }
  return entry;
}

function detach(entry) {
  if (entry.attached && mainWindow && !mainWindow.isDestroyed()) {
    try {
      mainWindow.contentView.removeChildView(entry.view);
    } catch {
      /* already removed */
    }
  }
  entry.attached = false;
}

function applyLayout() {
  if (!mainWindow || mainWindow.isDestroyed()) return;
  // Single-window mode: only the first slot (Admin or the selected top-level
  // account) is ever attached; every other view is detached.
  const slot = layout && layout.bounds && layout.bounds.width > 0 && layout.bounds.height > 0
    && Array.isArray(layout.slots)
    ? layout.slots.find((item) => item && item.key && item.partition)
    : null;
  const slotViewKey = slot ? tabViewKey(slot.key, slot.tabId) : '';
  if (slot) {
    const entry = ensureView(slotViewKey, slot.partition, slot.initialUrl);
    if (!entry.attached) {
      mainWindow.contentView.addChildView(entry.view);
      entry.attached = true;
    }
    entry.view.setBounds({
      x: Math.round(layout.bounds.x),
      y: Math.round(layout.bounds.y),
      width: Math.max(0, Math.round(layout.bounds.width)),
      height: Math.max(0, Math.round(layout.bounds.height)),
    });
    entry.view.setVisible(true);
    sendBrowserState(slotViewKey);
  }
  for (const [viewKey, entry] of views) {
    if (!slot || viewKey !== slotViewKey) detach(entry);
  }
}

function closeView(viewKey) {
  const entry = views.get(viewKey);
  if (!entry) return false;
  detach(entry);
  views.delete(viewKey);
  const wc = liveWebContents(entry);
  if (wc) wc.close();
  return true;
}

function closeGroupViews(key) {
  let closed = false;
  for (const viewKey of [...views.keys()]) {
    if (viewKey === key || parseViewKey(viewKey).key === key) {
      closed = closeView(viewKey) || closed;
    }
  }
  return closed;
}

function createWindow() {
  mainWindow = new BrowserWindow({
    width: 1680,
    height: 1040,
    minWidth: 1120,
    minHeight: 720,
    title: 'Muse 工作台',
    backgroundColor: '#0f141b',
    autoHideMenuBar: true,
    webPreferences: {
      preload: path.join(__dirname, 'preload.js'),
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
    },
  });

  mainWindow.loadFile(path.join(__dirname, 'renderer', 'index.html'), {
    query: SMOKE ? { smoke: '1' } : {},
  });

  mainWindow.on('resize', () => applyLayout());
  mainWindow.on('closed', () => {
    for (const key of [...views.keys()]) closeView(key);
    mainWindow = null;
  });

  if (SMOKE) {
    mainWindow.webContents.on('console-message', (_event, level, message) => {
      console.log(`RENDERER_CONSOLE level=${level} ${message}`);
    });
    mainWindow.webContents.once('did-finish-load', async () => {
      try {
        const probe = await mainWindow.webContents.executeJavaScript(`(async () => {
          const base = { title: document.title, hasApi: Boolean(window.workbench), heading: document.querySelector('h1')?.textContent || '', adminEntry: Boolean(document.querySelector('#adminCardBtn')), devEntry: Boolean(document.querySelector('#devCardBtn')), accountCards: document.querySelectorAll('[data-account]').length, legacySubCards: document.querySelectorAll('.sub-card').length, platformButtons: document.querySelectorAll('[data-platform]').length, importCookieButton: Boolean(document.querySelector('#importCookieBtn')), bodyHasLegacyMode: document.body.textContent.includes('A/B/C') };
          document.querySelector('[data-panel="adminAi"]')?.click();
          await new Promise((resolve) => setTimeout(resolve, 350));
          return { ...base,
            adminAiButton: Boolean(document.querySelector('[data-panel="adminAi"]')),
            adminAiInput: Boolean(document.querySelector('#adminAiInput')),
            adminAiSend: Boolean(document.querySelector('#adminAiSendBtn')),
            aiBaseUrlInput: Boolean(document.querySelector('#aiBaseUrlInput')),
            aiModelInput: Boolean(document.querySelector('#aiModelInput')),
            aiApiKeyInput: Boolean(document.querySelector('#aiApiKeyInput')),
            aiTestButton: Boolean(document.querySelector('#aiTestBtn')),
            gatewayNavButton: Boolean(document.querySelector('[data-panel="gateway"]')),
          };
        })()`);
        const gatewayProbe = await mainWindow.webContents.executeJavaScript(`(async () => {
          document.querySelector('[data-panel="gateway"]')?.click();
          await new Promise((resolve) => setTimeout(resolve, 500));
          return {
            gatewayPanel: Boolean(document.querySelector('#gatewayPanel')),
            gatewayRiskText: document.body.textContent.includes('非官方网关协议'),
            gatewayEnableToggle: Boolean(document.querySelector('[data-gateway-enable]')),
            gatewayBaseUrlInput: Boolean(document.querySelector('[data-gateway-base-url]')),
            gatewayHealthButton: Boolean(document.querySelector('[data-gateway-health]')),
            gatewayCookieExport: Boolean(document.querySelector('[data-gateway-cookie-export]')),
            gatewaySidecarStart: Boolean(document.querySelector('[data-gateway-start]')),
            gatewayAdminDispatch: Boolean(document.querySelector('#gatewayDispatchBtn')),
          };
        })()`);
        Object.assign(probe, gatewayProbe);
        const queueProbe = await mainWindow.webContents.executeJavaScript(`(async () => {
          document.querySelector('[data-panel="queue"]')?.click();
          await new Promise((resolve) => setTimeout(resolve, 300));
          return { queuePanel: document.body.textContent.includes('发布队列') };
        })()`);
        Object.assign(probe, queueProbe);
        const emptyProbe = await mainWindow.webContents.executeJavaScript(`(async () => {
          document.querySelector('#closeDrawerBtn')?.click();
          await new Promise((resolve) => setTimeout(resolve, 400));
          return {
            freshAccountCards: document.querySelectorAll('[data-account]').length,
            addClaudeButtonText: document.querySelector('#addAccountBtn')?.textContent.trim() || '',
            emptyStateText: document.body.textContent.includes('还没有 Muse 窗口'),
            headerPlatformButtons: document.querySelectorAll('.platform-row [data-platform]').length,
            greenTitleBar: Boolean(document.querySelector('#viewHeaders, .view-header, .view-headers')),
            adminLoginControls: Boolean(document.querySelector('#importCookieBtn')),
            forceReloadButton: Boolean(document.querySelector('#forceReloadBtn')),
          };
        })()`);
        Object.assign(probe, emptyProbe);
        if (process.env.MUSE_WORKBENCH_SCREENSHOT) {
          const emptyImage = await mainWindow.webContents.capturePage();
          await fs.writeFile(process.env.MUSE_WORKBENCH_SCREENSHOT.replace(/\.png$/i, '-empty.png'), emptyImage.toPNG());
        }
        const addProbe = await mainWindow.webContents.executeJavaScript(`(async () => {
          const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
          const modalVisible = () => !document.querySelector('#cookieModalBackdrop')?.classList.contains('hidden');
          // 1) Click add -> import preview modal, still NO account card.
          document.querySelector('#addAccountBtn')?.click();
          await wait(600);
          const afterClickAdd = {
            accountCards: document.querySelectorAll('[data-account]').length,
            importModalVisible: modalVisible(),
            modalTargetNewClaude: document.querySelector('#cookieModalBody')?.textContent.includes('新建 Muse') || false,
            confirmButtonText: document.querySelector('#cookieConfirmBtn')?.textContent.trim() || '',
          };
          window.__smokeImportModal = afterClickAdd;
          return afterClickAdd;
        })()`);
        if (process.env.MUSE_WORKBENCH_SCREENSHOT) {
          const importImage = await mainWindow.webContents.capturePage();
          await fs.writeFile(process.env.MUSE_WORKBENCH_SCREENSHOT.replace(/\.png$/i, '-import.png'), importImage.toPNG());
        }
        const addProbe2 = await mainWindow.webContents.executeJavaScript(`(async () => {
          const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
          // 2) Cancel the preview -> still no account.
          document.querySelector('#cookieCancelBtn')?.click();
          await wait(600);
          const afterCancel = {
            accountCards: document.querySelectorAll('[data-account]').length,
            toast: document.querySelector('#toast')?.textContent || '',
          };
          // 3) Add again and confirm import -> account 1 appears.
          document.querySelector('#addAccountBtn')?.click();
          await wait(600);
          document.querySelector('#cookieConfirmBtn')?.click();
          await wait(800);
          const afterOne = {
            accountCards: document.querySelectorAll('[data-account]').length,
            headerPlatformButtons: document.querySelectorAll('.platform-row [data-platform]').length,
            accountLoginControls: document.body.textContent.includes('导入 Cookie 到 Muse 账号 1'),
            loginStatusImported: document.body.textContent.includes('登录 · 已导入 Cookie'),
            cardPlatformChips: [...document.querySelectorAll('.account-card .chip')].filter((chip) => /GitHub|DEV\.to|Reddit|Discord|Bluesky|Medium|Substack|Mastodon|开源中国/.test(chip.textContent)).length,
          };
          // 4) Add a second Muse the same way.
          document.querySelector('#addAccountBtn')?.click();
          await wait(600);
          document.querySelector('#cookieConfirmBtn')?.click();
          await wait(800);
          return {
            afterClickAdd: window.__smokeImportModal,
            afterCancel,
            afterOne,
            afterTwoAccountCards: document.querySelectorAll('[data-account]').length,
            secondWindowLoginControls: document.body.textContent.includes('导入 Cookie 到 Muse 账号 2'),
          };
        })()`);
        Object.assign(addProbe, addProbe2);
        Object.assign(probe, addProbe);
        // Exercise a real embedded view + partition, without visiting any site.
        const entry = ensureView('smoke:smoke', 'persist:muse-smoke-test', 'about:blank');
        mainWindow.contentView.addChildView(entry.view);
        entry.attached = true;
        entry.view.setBounds({ x: 320, y: 160, width: 640, height: 420 });
        await new Promise((resolve) => setTimeout(resolve, 600));
        // OAuth/connect flows need a real popup window: window.open must
        // return a window, not null ("popup blocked").
        probe.popupWindowOpened = await entry.view.webContents.executeJavaScript(
          `(() => { const w = window.open('about:blank'); const ok = Boolean(w); if (w) w.close(); return ok; })()`,
        );
        if (!probe.popupWindowOpened) throw new Error('popup window.open was denied');
        // Auto-update loop API must be exposed to the renderer.
        probe.updateApi = await mainWindow.webContents.executeJavaScript(
          `Boolean(window.workbench?.updateStatus && window.workbench?.updateApply && window.workbench?.heartbeatSetToken && document.querySelector('#updatePill'))`,
        );
        if (!probe.updateApi) throw new Error('update API not exposed');
        // 工匠 (dev) is a separate top-level window from Admin.
        probe.devWindow = await mainWindow.webContents.executeJavaScript(`(async () => {
          const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
          document.querySelector('#devCardBtn')?.click();
          await wait(400);
          const devHead = document.querySelector('#currentInfo h2')?.textContent || '';
          const devImport = Boolean(document.querySelector('#importCookieBtn'));
          document.querySelector('#adminCardBtn')?.click();
          await wait(400);
          const adminHead = document.querySelector('#currentInfo h2')?.textContent || '';
          return { devHead, devImport, adminHead };
        })()`);
        if (!probe.devWindow.devHead.includes('工匠') || !probe.devWindow.devImport || !probe.devWindow.adminHead.includes('Admin')) {
          throw new Error(`dev window probe failed: ${JSON.stringify(probe.devWindow)}`);
        }
        // Header layout: title + controls share one row; no login-status
        // dropdown; Admin row has no duplicate 总览 button.
        probe.headerLayout = await mainWindow.webContents.executeJavaScript(`(() => {
          const head = document.querySelector('.workspace-head');
          const row = document.querySelector('#platformRow');
          return {
            rowInsideHead: Boolean(head && row && head.contains(row)),
            hasStatusSelect: Boolean(document.querySelector('#loginStatusSelect')),
            adminOverviewBtn: Boolean(document.querySelector('[data-admin-panel="overview"]')),
          };
        })()`);
        if (!probe.headerLayout.rowInsideHead || probe.headerLayout.hasStatusSelect || probe.headerLayout.adminOverviewBtn) {
          throw new Error(`header layout probe failed: ${JSON.stringify(probe.headerLayout)}`);
        }
        // Multi-tab: add a tab, then close it, counts must round-trip.
        probe.tabs = await mainWindow.webContents.executeJavaScript(`(async () => {
          const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
          const before = document.querySelectorAll('.browser-tab').length;
          document.querySelector('.browser-tab-add')?.click();
          await wait(400);
          const afterAdd = document.querySelectorAll('.browser-tab').length;
          document.querySelector('.browser-tab.active .browser-tab-close')?.click();
          await wait(400);
          const afterClose = document.querySelectorAll('.browser-tab').length;
          return { before, afterAdd, afterClose };
        })()`);
        if (!(probe.tabs.afterAdd === probe.tabs.before + 1 && probe.tabs.afterClose === probe.tabs.before)) {
          throw new Error(`tab probe failed: ${JSON.stringify(probe.tabs)}`);
        }
        // Handbook: modal opens with AGENTS.md content, mark-sent flips
        // the status, and the auto-send API is exposed.
        probe.handbook = await mainWindow.webContents.executeJavaScript(`(async () => {
          const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
          const apiReady = Boolean(window.workbench?.sendChatMessage);
          document.querySelector('#handbookBtn')?.click();
          await wait(300);
          const modalOpen = !document.querySelector('#handbookModalBackdrop')?.classList.contains('hidden');
          const text = document.querySelector('#handbookText')?.value || '';
          const statusBefore = document.querySelector('#handbookStatusLine')?.textContent || '';
          document.querySelector('#handbookMarkBtn')?.click();
          await wait(300);
          const chipText = [...document.querySelectorAll('.chip')].map((c) => c.textContent).join('|');
          return {
            apiReady,
            modalOpen,
            hasAgents: text.includes('Admin 工作手册') && text.includes('AGENTS.md'),
            hasMarker: text.startsWith('工作手册 ·'),
            statusBefore,
            chipSent: chipText.includes('手册已发送'),
          };
        })()`);
        if (process.env.MUSE_WORKBENCH_SCREENSHOT) {
          await mainWindow.webContents.executeJavaScript(`document.querySelector('#handbookBtn')?.click()`);
          await new Promise((resolve) => setTimeout(resolve, 500));
          const handbookImage = await mainWindow.webContents.capturePage();
          await fs.writeFile(process.env.MUSE_WORKBENCH_SCREENSHOT.replace(/\.png$/i, '-handbook.png'), handbookImage.toPNG());
          await mainWindow.webContents.executeJavaScript(`document.querySelector('#handbookCloseBtn')?.click()`);
        }
        if (!probe.handbook.apiReady || !probe.handbook.modalOpen || !probe.handbook.hasAgents || !probe.handbook.hasMarker || !probe.handbook.chipSent) {
          throw new Error(`handbook probe failed: ${JSON.stringify(probe.handbook)}`);
        }
        // Modal overlay: the native browser view must stay detached while
        // the handbook modal is open, even when a resize re-syncs layout,
        // and must come back after Escape closes the modal.
        const modalOpenState = await mainWindow.webContents.executeJavaScript(`(async () => {
          const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
          document.querySelector('#handbookBtn')?.click();
          await wait(300);
          window.dispatchEvent(new Event('resize'));
          await wait(500);
          return { modalOpen: !document.querySelector('#handbookModalBackdrop')?.classList.contains('hidden') };
        })()`);
        const attachedDuringModal = [...views.values()].filter((entry) => entry.attached).length;
        const modalClosedState = await mainWindow.webContents.executeJavaScript(`(async () => {
          const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
          document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
          await wait(500);
          return { modalOpen: !document.querySelector('#handbookModalBackdrop')?.classList.contains('hidden') };
        })()`);
        probe.modalOverlay = {
          modalOpen: modalOpenState.modalOpen,
          browserHiddenDuringModal: attachedDuringModal === 0,
          escClosed: !modalClosedState.modalOpen,
          browserRestoredAfterClose: layout !== null,
        };
        if (!probe.modalOverlay.modalOpen || !probe.modalOverlay.browserHiddenDuringModal
          || !probe.modalOverlay.escClosed || !probe.modalOverlay.browserRestoredAfterClose) {
          throw new Error(`modal overlay probe failed: ${JSON.stringify(probe.modalOverlay)}`);
        }
        // Handbook auto-send: drive the real send path against a local test
        // chat page. A decoy search box sits above the composer; the send
        // must land in the bottom composer, press Enter, and verify the
        // marker reached the conversation (not just the draft).
        const testChatHtml = `<!doctype html><html><body>
          <textarea id="search" style="width:300px;height:30px"></textarea>
          <div id="log"></div>
          <div id="composer" contenteditable="true" role="textbox" style="position:fixed;bottom:10px;left:10px;width:400px;height:60px;border:1px solid #999"></div>
          <script>
            const composer = document.getElementById('composer');
            composer.addEventListener('keydown', (event) => {
              if (event.key === 'Enter' && !event.shiftKey) {
                event.preventDefault();
                const div = document.createElement('div');
                div.textContent = composer.textContent;
                document.getElementById('log').appendChild(div);
                composer.textContent = '';
              }
            });
          </script></body></html>`;
        await entry.view.webContents.loadURL(`data:text/html;charset=utf-8,${encodeURIComponent(testChatHtml)}`);
        await new Promise((resolve) => setTimeout(resolve, 600));
        probe.handbookSend = await mainWindow.webContents.executeJavaScript(`(async () => {
          const marker = '工作手册 · 冒烟 · vsmoke01';
          const text = marker + '\\n\\n冒烟测试正文，确认自动发送链路。';
          const result = await window.workbench.sendChatMessage({ key: 'smoke:smoke', text, marker });
          return result;
        })()`);
        const sendPageState = await entry.view.webContents.executeJavaScript(`(() => ({
          log: document.getElementById('log').textContent,
          search: document.getElementById('search').value,
          composer: document.getElementById('composer').textContent,
        }))()`);
        probe.handbookSend = { ...probe.handbookSend, ...sendPageState };
        if (!probe.handbookSend.ok || !probe.handbookSend.verified
          || !probe.handbookSend.log.includes('工作手册 · 冒烟 · vsmoke01')
          || probe.handbookSend.search !== '' || probe.handbookSend.composer !== '') {
          throw new Error(`handbook send probe failed: ${JSON.stringify(probe.handbookSend)}`);
        }
        // Delivery data-path probe: dispatch creates tasks with delivery
        // state, delivery patches validate, queue UI exposes delivery.
        const DispatchService = require('./dispatch-service');
        const WS = require('./state');
        let smokeSeq = 1000;
        const allocSmokeId = () => { smokeSeq += 1; return smokeSeq; };
        const smokeState = WS.defaultState(allocSmokeId);
        smokeState.accounts.push(WS.createAccount(1, '', allocSmokeId));
        const smokeAccount = smokeState.accounts[0];
        const smokePlan = {
          goal: '冒烟派单',
          detail: '',
          rows: [{ accountId: smokeAccount.id, accountName: smokeAccount.name, platformId: smokeAccount.platforms[0].id, platformName: smokeAccount.platforms[0].name, angle: '冒烟角度', regStatus: '未注册', draftContent: '' }],
        };
        const smokeDispatch = DispatchService.createDispatch(smokeState, { plan: smokePlan, source: 'manual', allocId: allocSmokeId });
        const smokeTask = smokeDispatch.tasks[0];
        const smokeDup = DispatchService.createDispatch(smokeState, { plan: { ...smokePlan, goal: '换个说法再注册' }, source: 'manual', allocId: allocSmokeId });
        smokeState.tasks.push({ ...smokeTask, id: allocSmokeId(), batchId: 99, delivery: { status: '未投递', at: '', error: '' } });
        const smokeDeduped = DispatchService.dedupeOpenTasks(smokeState);
        DispatchService.updateTask(smokeState, smokeTask.id, { delivery: { status: '已投递', at: new Date().toISOString(), error: '' } });
        const deliveryUi = await mainWindow.webContents.executeJavaScript(`(async () => {
          document.querySelector('[data-panel="queue"]')?.click();
          await new Promise((r) => setTimeout(r, 600));
          return { deliverAll: !document.querySelector('[data-deliver-all]') && typeof window.openChatTab === 'function' && typeof window.deliverTasks === 'function' };
        })()`);
        probe.delivery = {
          created: smokeDispatch.tasks.length,
          initial: '未投递',
          patched: smokeTask.delivery.status,
          ui: deliveryUi.deliverAll,
          dupSkipped: smokeDup.skipped.length,
          deduped: smokeDeduped.length,
        };
        if (probe.delivery.created !== 1 || probe.delivery.patched !== '已投递' || !probe.delivery.ui
          || probe.delivery.dupSkipped !== 1 || probe.delivery.deduped !== 1) {
          throw new Error(`delivery probe failed: ${JSON.stringify(probe.delivery)}`);
        }
        // Chat-JSON extraction probe: plan JSON is recovered from noisy text.
        const sampleText = 'sidebar {not json} user: 派单 assistant: {"reply":"旧计划，内容比较长比较长比较长","action":{"type":"create_dispatch","goal":"old","accountIds":[1]}} user: 再派 assistant: {"reply":"新","action":{"type":"create_dispatch","goal":"new","accountIds":[1]}} trailing {x}';
        const extracted = extractPlanJsonFromText(sampleText);
        probe.chatJson = { found: extracted.includes('"goal":"new"'), length: extracted.length };
        if (!probe.chatJson.found) throw new Error('chat json extraction probe failed');
        closeView('smoke:smoke');
        const ses = session.fromPartition('persist:muse-smoke-test');
        await ses.clearStorageData();
        await ses.clearCache();
        // Fake-cookie import path test (example.com only, no real credentials).
        const fake = parseCookieFile(JSON.stringify([
          { name: 'smoke_session', value: 'fake-value', domain: '.example.com', path: '/', secure: true, httpOnly: true, sameSite: 'lax', expirationDate: Math.floor(Date.now() / 1000) + 3600 },
          { name: 'expired_one', value: 'fake', domain: 'example.com', path: '/', expirationDate: 1000000000 },
        ]));
        const hostFake = parseCookieFile(JSON.stringify({
          cookies: [{ name: '__Host-smoke', value: 'fake', domain: '.example.com', path: '/chat', secure: false, hostOnly: false, sameSite: 'lax', expirationDate: Math.floor(Date.now() / 1000) + 3600 }],
          cookie_header: '__Host-smoke=fake',
        }));
        const hostResult = await writeCookies('persist:muse-smoke-cookies', hostFake.cookies);
        console.log(`HOST_COOKIE_SMOKE written=${hostResult.written} failed=${hostResult.failed} failures=${JSON.stringify(hostResult.failures)}`);
        const cookieResult = await writeCookies('persist:muse-smoke-cookies', fake.cookies);
        const stored = await session.fromPartition('persist:muse-smoke-cookies').cookies.get({ domain: 'example.com' });
        await session.fromPartition('persist:muse-smoke-cookies').clearStorageData();
        const afterClear = await session.fromPartition('persist:muse-smoke-cookies').cookies.get({ domain: 'example.com' });
        console.log(`COOKIE_SMOKE parsed=${fake.cookies.length} expiredSkipped=${fake.skippedExpired} written=${cookieResult.written} failed=${cookieResult.failed} stored=${stored.length} afterClear=${afterClear.length}`);
        if (process.env.MUSE_WORKBENCH_SCREENSHOT) {
          const image = await mainWindow.webContents.capturePage();
          await fs.writeFile(process.env.MUSE_WORKBENCH_SCREENSHOT, image.toPNG());
        }
        console.log(`SMOKE_OK ${JSON.stringify(probe)}`);
        app.exit(0);
      } catch (error) {
        console.error('SMOKE_FAILED', error);
        app.exit(1);
      }
    });
    setTimeout(() => {
      console.error('SMOKE_TIMEOUT');
      app.exit(2);
    }, 150000).unref();
  }
}

ipcMain.handle('data:load', async () => {
  try {
    const raw = await fs.readFile(dataFilePath(), 'utf8');
    return JSON.parse(raw);
  } catch (error) {
    if (error && error.code === 'ENOENT') return null;
    throw error;
  }
});

ipcMain.handle('data:save', async (_event, state) => {
  if (!state || typeof state !== 'object') throw new Error('Invalid state');
  // Defensive: credentials must never land in workbench-data.json.
  const serialized = JSON.stringify(AdminAI.stripSecrets(state), null, 2);
  if (serialized.length > 20 * 1024 * 1024) throw new Error('State too large');
  const file = dataFilePath();
  await fs.mkdir(path.dirname(file), { recursive: true });
  const tmp = `${file}.tmp`;
  await fs.writeFile(tmp, serialized, 'utf8');
  await fs.rename(tmp, file);
  return { ok: true, path: file };
});

ipcMain.handle('data:path', () => dataFilePath());

// Fetch a custom AGENTS.md source in the main process (the renderer has
// connect-src 'none'). GitHub blob links are converted to raw text URLs.
ipcMain.handle('handbook:fetch-source', async (_event, { url } = {}) => {
  if (SMOKE) return { ok: false, error: '冒烟测试模式不访问外网' };
  return Handbook.fetchHandbookSource(url, {
    // Use Node's fetch like the update checker. Electron's net.fetch takes a
    // renderer-style RequestInit and can break startup on some Windows setups
    // when passed a Node AbortSignal.
    fetchImpl: (target, options) => fetch(target, options),
  });
});

ipcMain.handle('browser:show', (_event, nextLayout) => {
  layout = nextLayout && typeof nextLayout === 'object' ? nextLayout : null;
  applyLayout();
  return { ok: true, openViews: [...views.keys()] };
});

ipcMain.handle('browser:hide', () => {
  layout = null;
  applyLayout();
  return { ok: true };
});

ipcMain.handle('browser:navigate', async (_event, { key, tabId, partition, url } = {}) => {
  if (!key || !partition) return { ok: false, reason: 'missing-key-or-partition' };
  if (!isHttpUrl(url)) return { ok: false, reason: 'unsupported-url' };
  try {
    const entry = ensureView(tabViewKey(key, tabId), partition, url);
    const wc = liveWebContents(entry);
    if (!wc) return { ok: false, reason: 'view-unavailable' };
    await wc.loadURL(url).catch(() => {});
    applyLayout();
    return { ok: true };
  } catch {
    // Never surface a raw main-process TypeError as an IPC rejection;
    // the renderer turns ok:false into a friendly retry hint.
    return { ok: false, reason: 'navigate-failed' };
  }
});

ipcMain.handle('browser:action', async (_event, { key, tabId, action } = {}) => {
  const viewKey = tabViewKey(key, tabId);
  const entry = views.get(viewKey);
  const wc = liveWebContents(entry);
  if (!wc) return { ok: false, reason: 'view-not-open' };
  if (action === 'back') {
    if (wc.navigationHistory) wc.navigationHistory.goBack();
    else if (wc.canGoBack()) wc.goBack();
  } else if (action === 'forward') {
    if (wc.navigationHistory) wc.navigationHistory.goForward();
    else if (wc.canGoForward()) wc.goForward();
  } else if (action === 'reload') {
    wc.reload();
  } else if (action === 'force-reload') {
    // Clear HTTP cache (NOT cookies/storage, login survives) and reload
    // ignoring cache: recovers stale service-worker/app-shell states where
    // the page opens but realtime chat never connects.
    try { await session.fromPartition(entry.partition).clearCache(); } catch { /* reload anyway */ }
    wc.reloadIgnoringCache();
  } else if (action === 'stop') {
    wc.stop();
  } else {
    return { ok: false, reason: 'unknown-action' };
  }
  sendBrowserState(viewKey);
  return { ok: true };
});

// Send a text message into the Muse chat composer of one embedded view:
// focus the composer, paste via real key events (React-safe), press Enter,
// then verify the marker line shows up in the page. Used to deliver work
// handbooks to new Muse sessions. Falls back to ok:false so the renderer
// can offer clipboard + manual paste instead.
ipcMain.handle('browser:send-chat', async (_event, { key, tabId, text, marker } = {}) => {
  const viewKey = tabViewKey(key, tabId);
  const entry = views.get(viewKey);
  const wc = liveWebContents(entry);
  if (!wc || !text) return { ok: false, reason: 'view-not-open' };
  const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
  try {
    wc.focus();
    // Pick the chat composer: an enabled, visible editable. Chat composers
    // sit at the bottom of the viewport, so prefer the bottom-most match;
    // a search box or filter field higher up must not win.
    const findComposer = `(() => {
      const candidates = [...document.querySelectorAll('textarea, [contenteditable="true"], [role="textbox"]')]
        .filter((el) => !el.disabled && !el.readOnly && el.getAttribute('aria-disabled') !== 'true');
      const visible = candidates
        .map((el) => ({ el, r: el.getBoundingClientRect() }))
        .filter(({ r }) => r.width > 80 && r.height > 10 && r.bottom > 0 && r.top < innerHeight)
        .sort((a, b) => b.r.bottom - a.r.bottom);
      if (!visible.length) return null;
      const { el, r } = visible[0];
      return { x: Math.round(r.left + Math.min(40, r.width / 2)), y: Math.round(r.top + r.height / 2) };
    })()`;
    const composerText = `(() => {
      const candidates = [...document.querySelectorAll('textarea, [contenteditable="true"], [role="textbox"]')]
        .filter((el) => !el.disabled && !el.readOnly && el.getAttribute('aria-disabled') !== 'true');
      const visible = candidates
        .map((el) => ({ el, r: el.getBoundingClientRect() }))
        .filter(({ r }) => r.width > 80 && r.height > 10 && r.bottom > 0 && r.top < innerHeight)
        .sort((a, b) => b.r.bottom - a.r.bottom);
      if (!visible.length) return '';
      const el = visible[0].el;
      return ('value' in el ? el.value : el.textContent) || '';
    })()`;
    let rect = null;
    for (let attempt = 0; attempt < 20 && !rect; attempt += 1) {
      rect = await wc.executeJavaScript(findComposer).catch(() => null);
      if (!rect) await sleep(500);
    }
    if (!rect) return { ok: false, reason: 'composer-not-found' };
    wc.sendInputEvent({ type: 'mouseDown', x: rect.x, y: rect.y, button: 'left', clickCount: 1 });
    wc.sendInputEvent({ type: 'mouseUp', x: rect.x, y: rect.y, button: 'left', clickCount: 1 });
    await sleep(250);
    // Some editors swallow the synthetic click without focusing; fall back
    // to focusing the composer element directly before pasting.
    const focused = await wc.executeJavaScript(`(() => {
      const el = document.activeElement;
      const editable = el && (el.tagName === 'TEXTAREA' || el.isContentEditable || el.getAttribute('role') === 'textbox');
      if (editable) return true;
      const candidates = [...document.querySelectorAll('textarea, [contenteditable="true"], [role="textbox"]')];
      const visible = candidates
        .map((node) => ({ node, r: node.getBoundingClientRect() }))
        .filter(({ r }) => r.width > 80 && r.height > 10 && r.bottom > 0 && r.top < innerHeight)
        .sort((a, b) => b.r.bottom - a.r.bottom);
      if (!visible.length) return false;
      visible[0].node.focus();
      return true;
    })()`).catch(() => false);
    if (!focused) return { ok: false, reason: 'composer-not-found' };
    await sleep(150);
    clipboard.writeText(String(text));
    wc.sendInputEvent({ type: 'keyDown', keyCode: 'v', modifiers: ['control'] });
    wc.sendInputEvent({ type: 'keyUp', keyCode: 'v', modifiers: ['control'] });
    await sleep(600);
    // Confirm the paste landed: the composer must now contain the marker
    // line (a pre-existing draft alone must not count as success).
    const pasted = await wc.executeJavaScript(composerText).then((value) => (
      marker ? String(value).includes(String(marker)) : String(value).length > 20
    )).catch(() => false);
    if (!pasted) return { ok: false, reason: 'paste-failed' };
    const pressEnter = () => {
      wc.sendInputEvent({ type: 'keyDown', keyCode: 'Return' });
      wc.sendInputEvent({ type: 'keyUp', keyCode: 'Return' });
    };
    pressEnter();
    // Verified means the marker reached the conversation AND left the
    // composer. Marker-in-body alone is not enough: an unsent draft in a
    // contenteditable composer also appears in body text.
    let verified = false;
    let stillInComposer = true;
    for (let attempt = 0; attempt < 24; attempt += 1) {
      await sleep(500);
      const state = await wc.executeJavaScript(`(() => {
        const inBody = Boolean(document.body && document.body.innerText.includes(${JSON.stringify(String(marker || ''))}));
        return inBody;
      })()`).catch(() => false);
      const draft = await wc.executeJavaScript(composerText).catch(() => '');
      stillInComposer = marker ? String(draft).includes(String(marker)) : String(draft).length > 20;
      if (state && !stillInComposer) { verified = true; break; }
      if (attempt === 7 && stillInComposer) pressEnter();
    }
    sendBrowserState(viewKey);
    if (stillInComposer) return { ok: false, reason: 'send-unconfirmed', verified: false };
    return { ok: true, verified };
  } catch {
    return { ok: false, reason: 'send-failed' };
  }
});

async function findHandbookPython() {
  const candidates = [];
  if (process.env.MUSE_WORKBENCH_PYTHON) candidates.push(process.env.MUSE_WORKBENCH_PYTHON);
  const venvDir = path.join(app.getPath('userData'), 'gateway', 'runtime', '.venv');
  candidates.push(process.platform === 'win32'
    ? path.join(venvDir, 'Scripts', 'python.exe')
    : path.join(venvDir, 'bin', 'python'));
  candidates.push('python', 'python3');
  if (process.platform === 'win32') candidates.push('py');
  for (const candidate of candidates) {
    if (!candidate) continue;
    if (!['python', 'python3', 'py'].includes(candidate)) {
      try { await fs.access(candidate); } catch { continue; }
    }
    try {
      await execFileAsync(candidate, ['-c', 'import websockets, cryptography, requests'], {
        timeout: 10000, windowsHide: true,
      });
      return candidate;
    } catch { /* try next interpreter */ }
  }
  return '';
}

// Write the handbook straight into the account's Muse workspace using the
// same gateway fs.write RPC as the Muse web app. Nothing is sent to the model,
// so the content never goes through Muse's chat refusal layer.
ipcMain.handle('handbook:workspace-write', async (_event, { partition, owner, text } = {}) => {
  try {
    assertImportPartition(partition);
    if (typeof text !== 'string' || !text.trim()) return { ok: false, error: '手册内容是空的' };
    if (Buffer.byteLength(text, 'utf8') > 2 * 1024 * 1024) return { ok: false, error: '手册超过 2 MB' };
    const safeOwner = String(owner || 'owner').replace(/[^A-Za-z0-9_-]/g, '_').slice(0, 60) || 'owner';
    const ses = session.fromPartition(partition);
    const all = await ses.cookies.get({});
    const cookies = museDomainCookies(all);
    if (!cookies.length) {
      return { ok: false, error: '该分区没有 Muse 登录 Cookie，请先登录或导入 Cookie' };
    }
    const script = path.join(gatewaySourceDir(), 'fs_write.py');
    try { await fs.access(script); } catch { return { ok: false, error: '缺少 fs_write.py' }; }
    const python = await findHandbookPython();
    if (!python) {
      return { ok: false, error: '未找到带 websockets/cryptography/requests 的 Python 3.11+（可先在网关实验安装运行环境）' };
    }
    const dir = path.join(app.getPath('userData'), 'handbook-sync', safeOwner);
    await fs.mkdir(dir, { recursive: true });
    const cookieFile = path.join(dir, 'cookies-muse.txt');
    const contentFile = path.join(dir, 'AGENTS.md');
    const resultFile = path.join(dir, 'result.json');
    const lines = ['# Netscape HTTP Cookie File'];
    for (const cookie of cookies) {
      const domain = String(cookie.domain || '').toLowerCase();
      const includeSub = domain.startsWith('.') ? 'TRUE' : 'FALSE';
      const expires = Number(cookie.expirationDate) > 0 ? Math.floor(Number(cookie.expirationDate)) : 0;
      lines.push([
        domain,
        includeSub,
        cookie.path || '/',
        cookie.secure ? 'TRUE' : 'FALSE',
        String(expires),
        cookie.name,
        cookie.value,
      ].join('\t'));
    }
    await fs.writeFile(cookieFile, `${lines.join('\n')}\n`, { encoding: 'utf8', mode: 0o600 });
    await fs.writeFile(contentFile, text, { encoding: 'utf8', mode: 0o600 });
    await fs.rm(resultFile, { force: true }).catch(() => {});
    let execError = null;
    try {
      await execFileAsync(python, [
        script,
        '--cookies', cookieFile,
        '--content-file', contentFile,
        '--path', 'AGENTS.md',
        '--backup', 'AGENTS.md.bak',
        '--result-file', resultFile,
      ], {
        timeout: 120000,
        maxBuffer: 1024 * 1024,
        windowsHide: true,
        env: { ...process.env, PYTHONIOENCODING: 'utf-8', PYTHONUTF8: '1' },
      });
    } catch (error) {
      execError = error;
    }
    let result = null;
    try { result = JSON.parse(await fs.readFile(resultFile, 'utf8')); } catch { /* missing result */ }
    await fs.rm(cookieFile, { force: true }).catch(() => {});
    await fs.rm(resultFile, { force: true }).catch(() => {});
    if (result && result.ok) {
      return {
        ok: true,
        bytes: result.bytes,
        previousBytes: result.previousBytes,
        backup: result.backup,
        verified: Boolean(result.verified),
      };
    }
    let message = (result && result.error) || (execError && (execError.stderr || execError.message)) || '写入失败';
    message = String(message)
      .replace(/(auth_token|notary_token|token)=[^&\s"']+/gi, '$1=[redacted]')
      .slice(0, 500);
    return { ok: false, error: message };
  } catch (error) {
    return { ok: false, error: String(error?.message || error).slice(0, 500) };
  }
});

ipcMain.handle('browser:close', (_event, { key, tabId } = {}) => ({
  ok: tabId ? closeView(tabViewKey(key, tabId)) : closeGroupViews(key),
}));

ipcMain.handle('browser:clear-partition', async (_event, { partition } = {}) => {
  if (!partition || !String(partition).startsWith('persist:muse-')) {
    throw new Error('Refusing to clear an unknown partition');
  }
  for (const [key, entry] of [...views]) {
    if (entry.partition === partition) closeView(key);
  }
  const ses = session.fromPartition(partition);
  await ses.clearStorageData();
  await ses.clearCache();
  return { ok: true };
});

ipcMain.handle('browser:open-external', async (_event, { url } = {}) => {
  if (!isHttpUrl(url)) throw new Error('Only http/https URLs can be opened externally');
  await shell.openExternal(url);
  return { ok: true };
});


async function writeCookies(partition, cookies) {
  const ses = session.fromPartition(partition);
  let written = 0;
  const failures = [];
  for (const cookie of cookies) {
    try {
      await ses.cookies.set(cookie);
      written += 1;
    } catch (error) {
      // Report name/domain only (never values) so failures are not silent.
      let host = '';
      try { host = new URL(cookie.url).hostname; } catch { /* ignore */ }
      failures.push({
        name: cookie.name,
        domain: host,
        error: String(error?.message || 'rejected').slice(0, 160),
      });
    }
  }
  try { await ses.cookies.flushStore(); } catch { /* older runtimes */ }
  return { written, failed: failures.length, failures };
}

function assertImportPartition(partition) {
  if (!partition || !/^persist:muse-[A-Za-z0-9_-]+$/.test(String(partition))) {
    throw new Error('Cookie 只能导入到工作台的 Muse 浏览器分区');
  }
}

ipcMain.handle('cookies:preview-import', async (_event, { partition, label, allowArchive } = {}) => {
  assertImportPartition(partition);
  if (SMOKE) {
    // Fake cookies only (example.com): lets the smoke run exercise the
    // cookie-first add-Muse flow without a file dialog or real credentials.
    const parsed = parseCookieFile(JSON.stringify([
      { name: 'smoke_session', value: 'fake-value', domain: '.example.com', path: '/', secure: true, httpOnly: true, sameSite: 'lax', expirationDate: Math.floor(Date.now() / 1000) + 3600 },
      { name: 'expired_one', value: 'fake', domain: 'example.com', path: '/', expirationDate: 1000000000 },
    ]));
    const importId = crypto.randomUUID();
    pendingCookieImports.set(importId, {
      partition,
      label: label || partition,
      cookies: parsed.cookies,
      expiresAt: Date.now() + 10 * 60 * 1000,
    });
    return {
      canceled: false,
      empty: false,
      importId,
      fileName: 'smoke-fake-cookies.json',
      format: parsed.format,
      totalParsed: parsed.totalParsed,
      importable: parsed.cookies.length,
      skippedExpired: parsed.skippedExpired,
      skippedInvalid: parsed.skippedInvalid,
      domainCounts: parsed.domainCounts,
      overwriteCount: 0,
    };
  }
  const result = await dialog.showOpenDialog(mainWindow, {
    title: `导入 Cookie 到 ${label || partition}`,
    properties: ['openFile'],
    filters: allowArchive
      ? [
        { name: 'Cookie 文件或 ZIP 压缩包', extensions: ['txt', 'json', 'zip'] },
        { name: '所有文件', extensions: ['*'] },
      ]
      : [
        { name: 'Cookie 文件', extensions: ['txt', 'json'] },
        { name: '所有文件', extensions: ['*'] },
      ],
  });
  if (result.canceled || !result.filePaths.length) return { canceled: true };
  const filePath = result.filePaths[0];
  const stat = await fs.stat(filePath);
  if (allowArchive && /\.zip$/i.test(filePath)) {
    if (stat.size > 50 * 1024 * 1024) throw new Error('压缩包过大（超过 50 MB），已拒绝导入');
    let zip;
    try {
      zip = readZipEntries(await fs.readFile(filePath));
    } catch (error) {
      throw new Error(error?.message || 'ZIP 压缩包读取失败');
    }
    const entries = [];
    const skippedFiles = [];
    for (const file of zip.files) {
      let parsed;
      try {
        parsed = parseCookieFile(file.data.toString('utf8'));
      } catch (error) {
        skippedFiles.push({ name: file.name, reason: String(error?.message || '解析失败').slice(0, 120) });
        continue;
      }
      if (!parsed.cookies.length) {
        skippedFiles.push({
          name: file.name,
          reason: `没有可导入的 Cookie（过期 ${parsed.skippedExpired}，无效 ${parsed.skippedInvalid}）`,
        });
        continue;
      }
      entries.push({
        name: file.name,
        fileName: path.basename(file.name),
        cookies: parsed.cookies,
        summary: {
          index: entries.length,
          name: file.name,
          fileName: path.basename(file.name),
          format: parsed.format,
          totalParsed: parsed.totalParsed,
          importable: parsed.cookies.length,
          skippedExpired: parsed.skippedExpired,
          skippedInvalid: parsed.skippedInvalid,
          domainCounts: parsed.domainCounts,
        },
      });
    }
    for (const skipped of zip.skipped) {
      skippedFiles.push({ name: skipped.name, reason: skipped.reason });
    }
    if (!entries.length) throw new Error('压缩包里没有可用的 Cookie 文件');
    const importId = crypto.randomUUID();
    pendingCookieImports.set(importId, {
      batch: true,
      label: label || partition,
      entries,
      expiresAt: Date.now() + 10 * 60 * 1000,
    });
    return {
      canceled: false,
      batch: true,
      empty: false,
      importId,
      fileName: path.basename(filePath),
      format: 'ZIP',
      totalFiles: entries.length + skippedFiles.length,
      validFiles: entries.length,
      skippedFiles,
      entries: entries.map((entry) => entry.summary),
    };
  }
  if (stat.size > 5 * 1024 * 1024) throw new Error('Cookie 文件过大（超过 5 MB），已拒绝导入');
  const content = await fs.readFile(filePath, 'utf8');
  const parsed = parseCookieFile(content);
  if (!parsed.cookies.length) {
    return {
      canceled: false,
      empty: true,
      fileName: path.basename(filePath),
      format: parsed.format,
      totalParsed: parsed.totalParsed,
      skippedExpired: parsed.skippedExpired,
      skippedInvalid: parsed.skippedInvalid,
      domainCounts: parsed.domainCounts,
      overwriteCount: 0,
    };
  }
  // Estimate overwrites without exposing any values to the renderer.
  let overwriteCount = 0;
  try {
    const existing = await session.fromPartition(partition).cookies.get({});
    const existingKeys = new Set(existing.map((c) => `${c.name}|${(c.domain || '').replace(/^\./, '')}|${c.path || '/'}`));
    for (const cookie of parsed.cookies) {
      const host = new URL(cookie.url).hostname;
      if (existingKeys.has(`${cookie.name}|${host}|${cookie.path}`)) overwriteCount += 1;
    }
  } catch { /* estimate only */ }
  const importId = crypto.randomUUID();
  pendingCookieImports.set(importId, {
    partition,
    label: label || partition,
    cookies: parsed.cookies,
    expiresAt: Date.now() + 10 * 60 * 1000,
  });
  return {
    canceled: false,
    empty: false,
    importId,
    fileName: path.basename(filePath),
    format: parsed.format,
    totalParsed: parsed.totalParsed,
    importable: parsed.cookies.length,
    skippedExpired: parsed.skippedExpired,
    skippedInvalid: parsed.skippedInvalid,
    domainCounts: parsed.domainCounts,
    overwriteCount,
  };
});

ipcMain.handle('cookies:confirm-import', async (_event, { importId } = {}) => {
  const pending = pendingCookieImports.get(importId);
  if (!pending) throw new Error('导入预览已失效，请重新选择文件');
  pendingCookieImports.delete(importId);
  if (pending.expiresAt < Date.now()) throw new Error('导入预览已过期，请重新选择文件');
  const result = await writeCookies(pending.partition, pending.cookies);
  return { ok: true, ...result, total: pending.cookies.length };
});

ipcMain.handle('cookies:confirm-batch-import', async (_event, { importId, partitions } = {}) => {
  const pending = pendingCookieImports.get(importId);
  if (!pending || !pending.batch) throw new Error('批量导入预览已失效，请重新选择压缩包');
  pendingCookieImports.delete(importId);
  if (pending.expiresAt < Date.now()) throw new Error('导入预览已过期，请重新选择压缩包');
  if (!Array.isArray(partitions) || partitions.length !== pending.entries.length) {
    throw new Error('账号分配数量与压缩包内的 Cookie 文件不匹配');
  }
  const seen = new Set();
  for (const partition of partitions) {
    assertImportPartition(partition);
    if (seen.has(partition)) throw new Error('批量导入的分区重复');
    seen.add(partition);
  }
  const results = [];
  for (let i = 0; i < pending.entries.length; i += 1) {
    const entry = pending.entries[i];
    const partition = partitions[i];
    try {
      const written = await writeCookies(partition, entry.cookies);
      results.push({
        index: i,
        name: entry.name,
        fileName: entry.fileName,
        partition,
        ok: written.written > 0,
        written: written.written,
        failed: written.failed,
        failures: written.failures,
      });
    } catch (error) {
      results.push({
        index: i,
        name: entry.name,
        fileName: entry.fileName,
        partition,
        ok: false,
        written: 0,
        failed: entry.cookies.length,
        failures: [],
        error: String(error?.message || '写入失败').slice(0, 200),
      });
    }
  }
  return { ok: results.some((item) => item.ok), results };
});

ipcMain.handle('cookies:cancel-import', (_event, { importId } = {}) => {
  pendingCookieImports.delete(importId);
  return { ok: true };
});


ipcMain.handle('clipboard:copy', (_event, { text } = {}) => {
  clipboard.writeText(String(text ?? '').slice(0, 200000));
  return { ok: true };
});

// Only called from an explicit "read clipboard" button click in the UI.
ipcMain.handle('clipboard:read', () => ({ text: clipboard.readText().slice(0, 200000) }));

// Extract the last balanced JSON object that looks like a dispatch plan
// (contains an "action" field) from a chat page's visible text. Used to
// read the Admin Muse's reply without manual copy-paste.
function extractPlanJsonFromText(text) {
  const source = String(text || '');
  let best = '';
  let idx = source.indexOf('{');
  while (idx !== -1) {
    let depth = 0;
    let inString = false;
    let escaped = false;
    let end = -1;
    for (let i = idx; i < source.length; i += 1) {
      const ch = source[i];
      if (inString) {
        if (escaped) escaped = false;
        else if (ch === '\\') escaped = true;
        else if (ch === '"') inString = false;
        continue;
      }
      if (ch === '"') inString = true;
      else if (ch === '{') depth += 1;
      else if (ch === '}') {
        depth -= 1;
        if (depth === 0) { end = i; break; }
      }
    }
    if (end === -1) break;
    const candidate = source.slice(idx, end + 1);
    // The newest plan wins: chat pages accumulate older plans above.
    if (candidate.includes('"action"')) best = candidate;
    idx = source.indexOf('{', end + 1);
  }
  return best;
}

ipcMain.handle('browser:read-chat-json', async (_event, payload) => {
  const key = String(payload?.key || '');
  const tabId = payload?.tabId ? String(payload.tabId) : '';
  const view = tabId ? views.get(`${key}::${tabId}`) : views.get(key);
  const wc = view?.webContents;
  if (!wc || wc.isDestroyed()) return { found: false, json: '', error: '窗口未打开' };
  try {
    const text = await wc.executeJavaScript(`(document.body?.innerText || '').slice(-120000)`);
    const json = extractPlanJsonFromText(text);
    return { found: Boolean(json), json };
  } catch (error) {
    return { found: false, json: '', error: error.message || '读取失败' };
  }
});

// --- Admin AI console -----------------------------------------------------
// API calls happen only in the main process. The key is decrypted here and
// used solely for the Authorization header; it never returns to the renderer.

async function resolveAiConfig(payload = {}) {
  const store = getSecretStore();
  const status = await store.getStatus();
  const baseUrl = AdminAI.normalizeBaseUrl(payload.baseUrl || status.baseUrl || '');
  const model = String(payload.model || status.model || '').trim().slice(0, 200);
  const apiKey = typeof payload.apiKey === 'string' && payload.apiKey.trim()
    ? payload.apiKey.trim()
    : await store.getApiKey();
  return { baseUrl, model, apiKey };
}

ipcMain.handle('ai:get-settings', async () => getSecretStore().getStatus());

ipcMain.handle('ai:save-settings', async (_event, payload = {}) => {
  const baseUrl = payload.baseUrl ? AdminAI.normalizeBaseUrl(payload.baseUrl) : '';
  return getSecretStore().saveSettings({
    baseUrl,
    model: String(payload.model || '').trim().slice(0, 200),
    apiKey: typeof payload.apiKey === 'string' ? payload.apiKey : undefined,
    clearKey: Boolean(payload.clearKey),
  });
});

ipcMain.handle('ai:test-connection', async (_event, payload = {}) => {
  const config = await resolveAiConfig(payload);
  if (!config.baseUrl || !config.model) throw new Error('请先填写 Base URL 和模型名');
  const result = await AdminAI.callChatCompletion({
    ...config,
    messages: [
      { role: 'system', content: 'Reply with the single word: ok' },
      { role: 'user', content: 'ping' },
    ],
    maxTokens: 8,
    timeoutMs: 30000,
  });
  return { ok: true, model: result.model, reply: result.content.slice(0, 80) };
});

ipcMain.handle('ai:chat', async (_event, payload = {}) => {
  const instruction = String(payload.instruction || '').trim().slice(0, 2000);
  if (!instruction) throw new Error('指令不能为空');
  const config = await resolveAiConfig({});
  if (!config.baseUrl || !config.model) {
    throw new Error('尚未配置 Admin AI 的 Base URL / 模型名');
  }
  const context = AdminAI.stripSecrets(payload.context || {});
  if (JSON.stringify(context).length > 120000) throw new Error('上下文过大，已拒绝发送');
  const history = Array.isArray(payload.history) ? payload.history.slice(-8) : [];
  const result = await AdminAI.callChatCompletion({
    ...config,
    messages: AdminAI.buildChatMessages({ instruction, context, history }),
    timeoutMs: 90000,
  });
  const accounts = Array.isArray(payload.accounts) ? payload.accounts.slice(0, 200) : [];
  const parsed = AdminAI.parseModelPlan(result.content, accounts);
  return { ...parsed, usage: result.usage || null };
});

ipcMain.handle('ai:generate-drafts', async (_event, payload = {}) => {
  const tasks = Array.isArray(payload.tasks) ? payload.tasks.slice(0, 100) : [];
  if (!tasks.length) return { drafts: [] };
  const config = await resolveAiConfig({});
  if (!config.baseUrl || !config.model) {
    throw new Error('尚未配置 Admin AI 的 Base URL / 模型名，无法生成文案草稿');
  }
  const context = AdminAI.stripSecrets(payload.context || {});
  const result = await AdminAI.callChatCompletion({
    ...config,
    messages: AdminAI.buildDraftMessages({ context, tasks }),
    timeoutMs: 180000,
  });
  return { drafts: AdminAI.parseDrafts(result.content, tasks), usage: result.usage || null };
});

// --- Unofficial gateway-protocol route (experimental, opt-in) --------------
// All gateway traffic is loopback-only. Keys are decrypted in main and used
// solely for the Authorization header; cookie values never leave main.

function assertGatewayOwner(owner) {
  const text = String(owner ?? '').trim();
  if (text !== 'admin' && !/^\d+$/.test(text)) throw new Error('网关归属无效');
  return text;
}

async function resolveGatewayConfig(owner, payload = {}) {
  const store = getGatewayStore();
  const status = await store.getStatus(owner);
  const baseUrl = Gateway.normalizeGatewayBaseUrl(payload.baseUrl || status.baseUrl);
  const model = String(payload.model || status.model || 'muse').trim().slice(0, 120) || 'muse';
  const apiKey = typeof payload.apiKey === 'string' && payload.apiKey.trim()
    ? payload.apiKey.trim()
    : await store.getApiKey(owner);
  return { baseUrl, model, apiKey };
}

ipcMain.handle('gateway:get-status', async (_event, { owner } = {}) => {
  const safeOwner = assertGatewayOwner(owner);
  const store = getGatewayStore();
  const manager = getGatewayManager();
  const [settings, cookie, python] = await Promise.all([
    store.getStatus(safeOwner),
    manager.cookieMeta(safeOwner),
    manager.detectPython(),
  ]);
  return {
    settings,
    cookie,
    sidecar: manager.status(safeOwner),
    runtime: {
      sourceReady: manager.sourceReady(),
      venvReady: manager.venvReady(),
      pythonVersion: python?.version || '',
    },
    limiter: gatewaySendLimiter.stats(),
  };
});

ipcMain.handle('gateway:save-settings', async (_event, payload = {}) => {
  const owner = assertGatewayOwner(payload.owner);
  return getGatewayStore().saveSettings(owner, {
    baseUrl: payload.baseUrl,
    model: payload.model,
    apiKey: typeof payload.apiKey === 'string' ? payload.apiKey : undefined,
    clearKey: Boolean(payload.clearKey),
  });
});

ipcMain.handle('gateway:health', async (_event, payload = {}) => {
  const owner = assertGatewayOwner(payload.owner);
  const config = await resolveGatewayConfig(owner, payload);
  const [health, models] = await Promise.all([
    Gateway.gatewayHealth(config),
    Gateway.gatewayModels(config).catch(() => ({ models: [] })),
  ]);
  return { ok: true, baseUrl: config.baseUrl, models: models.models, health: health.health };
});

ipcMain.handle('gateway:test-chat', async (_event, payload = {}) => {
  const owner = assertGatewayOwner(payload.owner);
  const config = await resolveGatewayConfig(owner, payload);
  if (!config.apiKey) throw new Error('尚未保存该账号的网关 API Key（启动托管网关时会自动生成）');
  const result = await gatewaySendLimiter.run(() => Gateway.gatewayChat({
    ...config,
    messages: [{ role: 'user', content: '请只回复两个字：正常' }],
    timeoutMs: 120000,
  }));
  const classified = Gateway.classifyGatewayReply(result);
  return { ok: classified.kind === 'ok', reply: result.content.slice(0, 200), ...classified };
});

ipcMain.handle('gateway:admin-dispatch', async (_event, payload = {}) => {
  const instruction = String(payload.instruction || '').trim().slice(0, 2000);
  if (!instruction) throw new Error('指令不能为空');
  const config = await resolveGatewayConfig('admin', payload);
  if (!config.apiKey) throw new Error('Admin 网关尚未配置 API Key：先启用并启动 Admin 网关，或手动填写网关 Key');
  const context = AdminAI.stripSecrets(payload.context || {});
  if (JSON.stringify(context).length > 120000) throw new Error('上下文过大，已拒绝发送');
  const history = Array.isArray(payload.history) ? payload.history.slice(-8) : [];
  const { result } = await Gateway.withGatewayBackoff(() => gatewaySendLimiter.run(() => Gateway.gatewayChat({
    ...config,
    messages: Gateway.buildGatewayDispatchMessages({ instruction, context, history }),
    timeoutMs: 300000,
  })));
  const classified = Gateway.classifyGatewayReply(result);
  if (classified.kind === 'needs-human') {
    return { reply: classified.reason, plan: null, warnings: [classified.reason] };
  }
  const accounts = Array.isArray(payload.accounts) ? payload.accounts.slice(0, 200) : [];
  return Gateway.parseGatewayPlan(result.content, accounts);
});

ipcMain.handle('gateway:send-task', async (_event, payload = {}) => {
  const owner = assertGatewayOwner(payload.owner);
  if (owner === 'admin') throw new Error('Admin 不参与推广广播，子任务只能发给顶层账号的网关');
  const task = payload.task && typeof payload.task === 'object' ? payload.task : null;
  if (!task) throw new Error('缺少子任务内容');
  const config = await resolveGatewayConfig(owner, payload);
  if (!config.apiKey) throw new Error('该账号网关尚未配置 API Key：先启用并启动网关，或手动填写网关 Key');
  const message = Gateway.buildTaskMessage(AdminAI.stripSecrets(task));
  try {
    const { result, attempts } = await Gateway.withGatewayBackoff(() => gatewaySendLimiter.run(() => Gateway.gatewayChat({
      ...config,
      messages: [{ role: 'user', content: message }],
      timeoutMs: 300000,
    })));
    const classified = Gateway.classifyGatewayReply(result);
    if (classified.kind === 'needs-human') {
      return { status: '需人工处理', reply: result.content.slice(0, 12000), error: classified.reason, attempts };
    }
    if (classified.kind === 'empty') {
      return { status: '发送失败', reply: '', error: classified.reason, attempts };
    }
    return { status: '已回复', reply: result.content.slice(0, 12000), error: '', attempts };
  } catch (error) {
    return {
      status: '发送失败',
      reply: '',
      error: Gateway.redactSecrets(String(error?.message || '网关发送失败'), [config.apiKey]).slice(0, 1000),
      attempts: Gateway.isRetryableGatewayError(error) ? 2 : 1,
    };
  }
});

function museDomainCookies(cookies) {
  return (cookies || []).filter((cookie) => {
    const domain = String(cookie.domain || '').replace(/^\./, '').toLowerCase();
    return domain === 'muse.ai' || domain.endsWith('.muse.ai')
      || domain === 'hatch.metaaivm.com' || domain.endsWith('.metaaivm.com');
  });
}

ipcMain.handle('gateway:cookie-export-partition', async (_event, { owner, partition } = {}) => {
  const safeOwner = assertGatewayOwner(owner);
  assertImportPartition(partition);
  const ses = session.fromPartition(partition);
  const all = await ses.cookies.get({});
  const museCookies = museDomainCookies(all).map((cookie) => ({
    name: cookie.name,
    value: cookie.value,
    domain: cookie.domain || 'muse.ai',
    path: cookie.path || '/',
    secure: Boolean(cookie.secure),
    httpOnly: Boolean(cookie.httpOnly),
    expirationDate: cookie.expirationDate,
  }));
  if (!museCookies.length) {
    throw new Error('该分区里没有 muse.ai 登录 Cookie：先在该账号窗口登录 Muse，再导出到网关');
  }
  const meta = await getGatewayManager().writeCookieFile(safeOwner, museCookies);
  return { ok: true, cookie: meta };
});

ipcMain.handle('gateway:cookie-import-file', async (_event, { owner } = {}) => {
  const safeOwner = assertGatewayOwner(owner);
  const result = await dialog.showOpenDialog(mainWindow, {
    title: '选择该账号的 muse.ai Cookie 文件（Netscape cookies.txt）',
    properties: ['openFile'],
    filters: [
      { name: 'Cookie 文件', extensions: ['txt', 'json'] },
      { name: '所有文件', extensions: ['*'] },
    ],
  });
  if (result.canceled || !result.filePaths.length) return { canceled: true };
  const filePath = result.filePaths[0];
  const stat = await fs.stat(filePath);
  if (stat.size > 5 * 1024 * 1024) throw new Error('Cookie 文件过大（超过 5 MB），已拒绝');
  const parsed = parseCookieFile(await fs.readFile(filePath, 'utf8'));
  const museCookies = museDomainCookies(parsed.cookies.map((cookie) => ({
    name: cookie.name,
    value: cookie.value,
    domain: cookie.domain || new URL(cookie.url).hostname,
    path: cookie.path,
    secure: cookie.secure,
    httpOnly: cookie.httpOnly,
    expirationDate: cookie.expirationDate,
  })));
  if (!museCookies.length) {
    throw new Error('文件里没有 muse.ai 域名的 Cookie，已拒绝写入网关（只接受该账号本人的 muse.ai 登录 Cookie）');
  }
  const meta = await getGatewayManager().writeCookieFile(safeOwner, museCookies);
  return { canceled: false, ok: true, cookie: meta, fileName: path.basename(filePath) };
});

ipcMain.handle('gateway:delete-credentials', async (_event, { owner } = {}) => {
  const safeOwner = assertGatewayOwner(owner);
  const cookie = await getGatewayManager().deleteCredentials(safeOwner);
  await getGatewayStore().clearOwner(safeOwner);
  return { ok: true, cookie };
});

ipcMain.handle('gateway:install-runtime', async () => {
  const logs = [];
  const result = await getGatewayManager().installRuntime((line) => logs.push(line));
  return { ...result, logs };
});

ipcMain.handle('gateway:sidecar-start', async (_event, payload = {}) => {
  const owner = assertGatewayOwner(payload.owner);
  const config = await resolveGatewayConfig(owner, payload);
  const port = Gateway.gatewayPort(config.baseUrl);
  const result = await getGatewayManager().start(owner, { port });
  // Wait briefly for health so the UI can report a real state.
  let healthy = false;
  for (let i = 0; i < 10 && !healthy; i += 1) {
    try {
      const key = await getGatewayStore().getApiKey(owner);
      await Gateway.gatewayHealth({ baseUrl: config.baseUrl, apiKey: key });
      healthy = true;
    } catch {
      await new Promise((resolve) => setTimeout(resolve, 800));
    }
  }
  return { ...result, healthy, baseUrl: config.baseUrl };
});

ipcMain.handle('gateway:sidecar-stop', async (_event, { owner } = {}) => {
  const safeOwner = assertGatewayOwner(owner);
  return getGatewayManager().stop(safeOwner);
});

ipcMain.handle('gateway:generate-script', async (_event, payload = {}) => {
  const owner = assertGatewayOwner(payload.owner);
  const config = await resolveGatewayConfig(owner, payload);
  const result = await getGatewayManager().generateStartScript(owner, { port: Gateway.gatewayPort(config.baseUrl) });
  return result;
});

ipcMain.handle('gateway:open-folder', async (_event, { owner } = {}) => {
  const safeOwner = assertGatewayOwner(owner);
  const dir = getGatewayManager().ownerDir(safeOwner);
  await fs.mkdir(dir, { recursive: true });
  const error = await shell.openPath(dir);
  if (error) throw new Error(error);
  return { ok: true };
});

app.whenReady().then(() => {
  createWindow();
  applyDirectRunSettings().catch(() => {});
  startUpdateLoop();
  app.on('activate', () => {
    if (BrowserWindow.getAllWindows().length === 0) createWindow();
  });
});

app.on('before-quit', () => {
  if (gatewayManager) gatewayManager.stopAll().catch(() => {});
});

app.on('window-all-closed', () => {
  if (process.platform !== 'darwin') app.quit();
});
