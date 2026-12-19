'use strict';

/**
* Web shim for the clickable in-chat preview of the Muse desktop workbench.
*
* Implements the same window.workbench surface as preload.js, but everything
* is simulated locally in the browser:
* - workbench data lives in memory / the chat widget state bridge only;
* - the embedded browser is a mock page (no iframe, no real login);
* - Cookie import/export never reads or stores real cookie contents;
* - Admin AI and gateway calls return local mock results so the full
* dispatch flow can be clicked through;
* - credential inputs are disabled so nobody pastes a real key here.
*/
(() => {
const delay = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
const clone = (value) => JSON.parse(JSON.stringify(value));

let savedState = null;
let clipboardMemory = '';
const browserViews = new Map(); // key -> { partition, url, title, history, index}
const stateListeners = new Set();
const errorListeners = new Set();
let activeKey = null;

const aiSettings = {
baseUrl: 'preview://local-mock',
model: '预览模拟模型',
hasKey: false,
keyStorage: 'none',
encryptionAvailable: false,
};

const gatewayOwners = new Map();
function gatewayOwner(owner) {
const key = String(owner || 'admin');
if (!gatewayOwners.has(key)) {
const port = key === 'admin'? 18081: 18082;
gatewayOwners.set(key, {
settings: { baseUrl: `http://127.0.0.1:${port}/v1`, model: 'muse', hasKey: false},
cookie: { exists: false, count: 0, domainCounts: {}, updatedAt: ''},
sidecar: { running: false, port, pid: null, logs: []},
runtime: { pythonVersion: '预览模拟', venvReady: true, sourceReady: true},
});
}
return gatewayOwners.get(key);
}

function toast(message) {
const el = document.querySelector('#toast');
if (!el) return;
el.textContent = message;
el.classList.remove('hidden');
clearTimeout(toast.timer);
toast.timer = setTimeout(() => el.classList.add('hidden'), 3000);
}

function escapeHtml(value) {
return String(value?? '')
.replaceAll('&', '&amp;')
.replaceAll('<', '&lt;')
.replaceAll('>', '&gt;')
.replaceAll('"', '&quot;');
}

function labelForKey(key) {
if (key === 'admin') return 'Admin';
const id = Number(String(key || '').split(':')[1]);
const account = savedState?.accounts?.find((a) => a.id === id);
return account? account.name: 'Muse 账号';
}

function titleForUrl(url) {
if (!url || url === 'about:blank') return '空白页（预览）';
try {
const parsed = new URL(url);
if (parsed.hostname.endsWith('muse.ai')) return 'Muse — Your Personal AI Agent from Meta（模拟）';
return `${parsed.hostname}（模拟页面）`;
} catch {
return '模拟页面';
}
}

function emitBrowserState(key) {
const view = browserViews.get(key);
if (!view) return;
const payload = {
key,
url: view.url,
title: view.title,
loading: false,
canGoBack: view.index > 0,
canGoForward: view.index < view.history.length - 1,
};
for (const listener of stateListeners) {
try { listener(payload);} catch { /* ignore listener errors */}
}
}

function mockPageHtml(key, view) {
const label = escapeHtml(labelForKey(key));
const url = view.url || 'about:blank';
let host = '';
try { host = new URL(url).hostname;} catch { host = '';}
if (host.endsWith('muse.ai')) {
return `
<div class="preview-mock-page preview-mock-muse">
<div class="preview-mock-top"><span class="preview-mock-meta">∞ Meta</span><span class="preview-mock-badge">模拟页面 · 非真实登录</span></div>
<div class="preview-mock-hero">
<div class="preview-mock-logo">m</div>
<h3>Muse，AI 助你办妥大小事</h3>
<p class="preview-mock-sub">${label} 的模拟 Muse 登录页（预览模式不会真的登录，也不要在这里输入真实账号）</p>
<input disabled placeholder="手机号或邮箱（预览禁用）">
<button type="button" class="preview-mock-login" data-preview-mock-login>模拟登录成功</button>
<p class="preview-mock-note" data-preview-mock-note>桌面版里这里是该账号独立分区的真实嵌入浏览器。</p>
</div>
</div>`;
}
if (url === 'about:blank') {
return `
<div class="preview-mock-page preview-mock-blank">
<h3>${label} 的模拟浏览器窗口</h3>
<p>在上方地址栏输入网址，或点「打开 Muse 登录页」，这里会显示模拟页面。预览不会真的加载外部网站。</p>
</div>`;
}
return `
<div class="preview-mock-page preview-mock-site">
<span class="preview-mock-badge">模拟页面 · 未真实加载</span>
<h3>${escapeHtml(host || url)}</h3>
<p class="preview-mock-url">${escapeHtml(url)}</p>
<p>${label} 的窗口正在模拟打开这个网址。桌面版会在该账号独立分区里真实加载，并保留登录状态。</p>
</div>`;
}

function renderMockBrowser(key) {
const stage = document.querySelector('#browserStage');
const view = browserViews.get(key);
if (!stage ||!view) return;
stage.querySelector('.preview-browser')?.remove();
const el = document.createElement('div');
el.className = 'preview-browser';
el.innerHTML = mockPageHtml(key, view);
stage.appendChild(el);
el.querySelector('[data-preview-mock-login]')?.addEventListener('click', () => {
const note = el.querySelector('[data-preview-mock-note]');
if (note) note.textContent = '已模拟登录（仅预览效果）。真实登录请在桌面版对应账号窗口完成。';
toast('预览模式：已模拟登录，不涉及真实账号');
});
}

function removeMockBrowser() {
document.querySelector('#browserStage.preview-browser')?.remove();
}

function ensureView(key, partition, initialUrl) {
if (!browserViews.has(key)) {
const url = initialUrl || 'about:blank';
browserViews.set(key, {
partition: partition || '',
url,
title: titleForUrl(url),
history: [url],
index: 0,
});
} else if (partition) {
browserViews.get(key).partition = partition;
}
return browserViews.get(key);
}

function planFromInstruction(instruction, accounts) {
const text = String(instruction || '').trim();
const safeAccounts = Array.isArray(accounts)? accounts: [];
if (!safeAccounts.length) {
return {
reply: '预览模拟：当前还没有 Muse 账号。先点左上角「+ 新增 Muse」导入 Cookie 创建账号，我再帮你派单。',
plan: null,
warnings: [],
};
}
const knownPlatforms = [...new Set(safeAccounts.flatMap((a) => (a.platforms || []).map((p) => p.name)))];
const mentioned = knownPlatforms.filter((name) => text.toLowerCase().includes(name.toLowerCase()));
let goal = text
.replace(/^(请)?(给|帮)?(全部|所有)?(账号|Muse)?\s*(派一个任务|派单|广播|发任务)\s*[:：]?\s*/i, '')
.replace(/[，,；;]?\s*(只发|只派|仅发|平台[:：]?).*$/i, '')
.trim();
if (!goal) goal = text;
const result = window.AdminAI.validateDispatchAction({
type: 'create_dispatch',
goal,
detail: '交互预览的本地模拟计划；桌面版由你配置的 API 或 Admin 网关生成。',
accountScope: 'all',
platforms: mentioned.length? mentioned: null,
generateDrafts: true,
}, safeAccounts);
return {
reply: result.plan
? `预览模拟：已按你的指令生成派单计划，共 ${result.plan.rows.length} 条子任务。确认后才会进入发布队列。`
: '预览模拟：没有生成可执行计划，请换个说法再试。',
plan: result.plan,
warnings: result.warnings || [],
};
}

async function loadData() {
try {
const bridge = window.hatchWidget;
if (bridge && typeof bridge.getState === 'function') {
const state = await bridge.getState({ workbenchPreview: null});
if (state && state.workbenchPreview) {
savedState = clone(state.workbenchPreview);
return clone(state.workbenchPreview);
}
}
} catch { /* fall through to simulated legacy preview state */}
// Simulate pre-v0.4.2 saved data: Admin already imported Cookie, plus three
// never-imported placeholder accounts from the old add flow. The renderer's
// one-time migration cleanup removes the placeholders on load (with toast),
// leaving only Admin — exactly what the desktop upgrade does.
try {
const WS = window.WorkbenchState;
let n = 1000;
const alloc = () => { n += 1; return n; };
const legacy = WS.defaultState(alloc);
delete legacy.migrations;
legacy.admin.loginStatus = '已导入 Cookie';
for (let seq = 1; seq <= 3; seq += 1) legacy.accounts.push(WS.createAccount(seq, '', alloc));
return legacy;
} catch { return null; }
}

async function saveData(state) {
savedState = state;
try {
const bridge = window.hatchWidget;
if (bridge && typeof bridge.setState === 'function') {
bridge.setState({ workbenchPreview: clone(state)});
}
} catch { /* preview still works in memory */}
return { ok: true};
}

const workbench = {
loadData,
saveData,
dataPath: async () => '交互预览（数据只存在此浏览器 / 聊天 widget 状态中，非桌面版）',

showBrowser: async (layout) => {
const slot = layout?.slots?.[0];
const key = layout?.activeKey || slot?.key;
if (!key) return { ok: false};
activeKey = key;
ensureView(key, slot?.partition, slot?.initialUrl);
renderMockBrowser(key);
emitBrowserState(key);
return { ok: true, preview: true};
},
hideBrowser: async () => {
removeMockBrowser();
return { ok: true};
},
navigateBrowser: async ({ key, partition, url}) => {
const view = ensureView(key, partition, url);
view.history = view.history.slice(0, view.index + 1);
if (view.url!== url) view.history.push(url);
view.index = view.history.length - 1;
view.url = url;
view.title = titleForUrl(url);
activeKey = key;
renderMockBrowser(key);
emitBrowserState(key);
return { ok: true, preview: true};
},
browserAction: async ({ key, action}) => {
const view = browserViews.get(key);
if (!view) return { ok: false};
if (action === 'back' && view.index > 0) view.index -= 1;
if (action === 'forward' && view.index < view.history.length - 1) view.index += 1;
view.url = view.history[view.index];
view.title = titleForUrl(view.url);
renderMockBrowser(key);
emitBrowserState(key);
return { ok: true};
},
closeBrowser: async (key) => {
browserViews.delete(key);
if (activeKey === key) removeMockBrowser();
return { ok: true};
},
clearPartition: async (partition) => {
for (const [key, view] of [...browserViews.entries()]) {
if (view.partition === partition) browserViews.delete(key);
}
removeMockBrowser();
return { ok: true};
},
openExternal: async (url) => {
toast(`预览模式不会打开外部浏览器：${url}`);
return { ok: true, preview: true};
},

// Cookie import is simulated only: no file is read, nothing is stored.
previewCookieImport: async ({ label}) => ({
canceled: false,
importId: 'preview-cookie-import',
fileName: '预览模拟（未读取任何文件）',
format: '模拟',
totalParsed: 3,
importable: 3,
skippedExpired: 0,
skippedInvalid: 0,
overwriteCount: 0,
domainCounts: { 'muse.ai': 3},
label,
}),
confirmCookieImport: async () => ({ written: 3, failed: 0, preview: true}),
confirmBatchCookieImport: async ({ importId, partitions } = {}) => ({
  ok: true,
  preview: true,
  results: (partitions || []).map((partition, index) => ({
    index, partition, ok: true, written: 3, failed: 0, failures: [],
  })),
}),
cancelCookieImport: async () => ({ ok: true}),

sendChatMessage: async () => ({ ok: true, verified: true }),
  syncWorkspaceHandbook: async ({ text } = {}) => ({
    ok: true,
    bytes: String(text || '').length,
    verified: true,
    preview: true,
  }),
  fetchHandbookSource: async ({ url } = {}) => ({
    ok: true,
    text: `# 自定义 AGENTS.md\n\n（交互预览模拟内容，桌面版会拉取并缓存来源原文）\n\n来源：${String(url || '')}`,
    resolvedUrl: String(url || ''),
  }),
  copyText: async (text) => {
clipboardMemory = String(text || '');
try {
await navigator.clipboard.writeText(clipboardMemory);
} catch { /* memory fallback keeps bridge import working */}
return { ok: true};
},
readClipboard: async () => {
try {
const text = await navigator.clipboard.readText();
if (text) return { text};
} catch { /* fall back to memory */}
return { text: clipboardMemory};
},

aiGetSettings: async () => ({...aiSettings}),
aiSaveSettings: async () => {
// Never store a key in preview, even if one was typed before disabling.
toast('预览模式：API 设置为本地模拟，不要填真实 Key');
return {...aiSettings};
},
aiTestConnection: async () => {
await delay(300);
return { ok: true, model: aiSettings.model, reply: '预览连接正常（本地模拟，未发出网络请求）'};
},
aiChat: async (payload) => {
await delay(450);
return planFromInstruction(payload?.instruction, payload?.accounts);
},
aiGenerateDrafts: async (payload) => {
await delay(450);
const drafts = (payload?.tasks || []).map((task) => ({
accountId: task.accountId,
platformId: task.platformId,
draftContent: `（预览模拟文案）${task.platformName} · ${task.angle}\n\n围绕「${task.goal}」展开：先讲真实使用场景和接入步骤，再自然带出中转站信息（资料库没填的价格/模型不会编造）。发布前请在队列里改成最终版本并确认。`,
}));
return { drafts};
},

gatewayGetStatus: async (owner) => clone(gatewayOwner(owner)),
gatewaySaveSettings: async (payload) => {
const entry = gatewayOwner(payload?.owner);
if (payload?.baseUrl) entry.settings.baseUrl = payload.baseUrl;
if (payload?.model) entry.settings.model = payload.model;
// payload.apiKey is intentionally ignored in preview.
return clone(entry.settings);
},
gatewayHealth: async (payload) => {
await delay(300);
const entry = gatewayOwner(payload?.owner);
return { ok: true, baseUrl: payload?.baseUrl || entry.settings.baseUrl, models: ['muse（预览模拟）']};
},
gatewayTestChat: async () => {
await delay(350);
return { ok: true, reply: '预览模拟回复：网关对话正常（未连接真实账号）'};
},
gatewayAdminDispatch: async (payload) => {
await delay(500);
const result = planFromInstruction(payload?.instruction, payload?.accounts);
return {...result, reply: `预览模拟 Admin Muse：${result.reply}`};
},
gatewaySendTask: async (payload) => {
await delay(600);
const task = payload?.task || {};
return {
status: '已回复',
reply: `（预览模拟回复）已收到 ${task.platformName || '平台'} 子任务：「${task.goal || ''}」。我会按专属角度「${task.angle || ''}」准备文案，发布前等你确认。桌面版这里会是该账号 Muse 的真实回复。`,
error: '',
attempts: 1,
};
},
gatewayCookieExport: async (payload) => {
const entry = gatewayOwner(payload?.owner);
entry.cookie = {
exists: true,
count: 3,
domainCounts: { 'muse.ai': 3},
updatedAt: new Date().toISOString(),
};
toast('预览模式：Cookie 导出为模拟，未读取真实 Cookie');
return { cookie: clone(entry.cookie)};
},
gatewayCookieImport: async (owner) => {
const entry = gatewayOwner(owner);
entry.cookie = {
exists: true,
count: 3,
domainCounts: { 'muse.ai': 3},
updatedAt: new Date().toISOString(),
};
toast('预览模式：Cookie 导入为模拟，未读取任何文件');
return { canceled: false, cookie: clone(entry.cookie)};
},
gatewayDeleteCredentials: async (owner) => {
const entry = gatewayOwner(owner);
entry.cookie = { exists: false, count: 0, domainCounts: {}, updatedAt: ''};
entry.sidecar.running = false;
entry.sidecar.pid = null;
return { ok: true};
},
gatewayInstallRuntime: async () => {
await delay(400);
return { ok: true, pythonVersion: '预览模拟'};
},
gatewaySidecarStart: async (payload) => {
await delay(500);
const entry = gatewayOwner(payload?.owner);
if (payload?.baseUrl) entry.settings.baseUrl = payload.baseUrl;
let port = entry.sidecar.port;
try { port = Number(new URL(entry.settings.baseUrl).port) || port;} catch { /* keep default */}
entry.sidecar = {
running: true,
port,
pid: 0,
logs: ['[preview] 模拟网关已启动，只监听 127.0.0.1（未连接真实账号）'],
};
return { ok: true, healthy: true, baseUrl: entry.settings.baseUrl};
},
gatewaySidecarStop: async (owner) => {
const entry = gatewayOwner(owner);
entry.sidecar.running = false;
entry.sidecar.pid = null;
return { ok: true};
},
gatewayGenerateScript: async () => ({
ok: true,
scriptPath: '预览模式不生成真实脚本（桌面版会生成到网关目录）',
}),
gatewayOpenFolder: async () => {
toast('预览模式没有本地网关目录');
return { ok: true};
},

onBrowserState: (callback) => {
stateListeners.add(callback);
return () => stateListeners.delete(callback);
},
onBrowserLoadError: (callback) => {
errorListeners.add(callback);
return () => errorListeners.delete(callback);
},
};

window.workbench = workbench;
window.__workbenchPreview = { workbench, browserViews, gatewayOwners};

// Disable credential inputs wherever panels render them.
function disableCredentialInputs() {
document.querySelectorAll('#aiApiKeyInput, [data-gateway-api-key]').forEach((input) => {
input.disabled = true;
input.value = '';
input.placeholder = '预览模式禁用：不要填真实 Key';
input.title = '交互预览不会保存凭证，真实 Key 只填在桌面版';
});
}
const observer = new MutationObserver(disableCredentialInputs);
document.addEventListener('DOMContentLoaded', () => {
disableCredentialInputs();
observer.observe(document.body, { childList: true, subtree: true});
document.querySelector('#previewResetBtn')?.addEventListener('click', async () => {
try {
window.hatchWidget?.setState?.({ workbenchPreview: null});
} catch { /* ignore */}
savedState = null;
location.reload();
});
});
})();
