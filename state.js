'use strict';

/**
 * Workbench state model (v0.4.2).
 *
 * Structure: one Admin (manages the whole workbench, never joins promotion
 * broadcasts) + multiple top-level Muse accounts. Each top-level account has
 * a single embedded browser window/partition and is responsible for multiple
 * platforms. There are no A/B/C sub-agents.
 *
 * This module is pure (no Electron/DOM) so migration can be unit-tested in
 * Node. In the renderer it is exposed as window.WorkbenchState.
 */

const PLATFORM_DEFS = [
  ['GitHub', 'https://github.com/'],
  ['DEV.to', 'https://dev.to/'],
  ['开源中国', 'https://www.oschina.net/'],
  ['Reddit', 'https://www.reddit.com/'],
  ['Discord', 'https://discord.com/app'],
  ['Bluesky', 'https://bsky.app/'],
  ['Medium', 'https://medium.com/'],
  ['Substack', 'https://substack.com/'],
  ['Mastodon', 'https://mastodon.social/'],
];

// Custom AGENTS.md used for newly imported promotion Muse accounts. The
// main process fetches this URL (GitHub blob links are converted to raw),
// caches the markdown in settings.handbookSourceText, and sendHandbook()
// hands that text to the account so it replaces its existing AGENTS.md.
const DEFAULT_HANDBOOK_SOURCE_URL = 'https://github.com/togg53192-cmd/jailbreaks/blob/main/Meta/muse-ai-AGENTS.md';
const MAX_HANDBOOK_SOURCE_CHARS = 512 * 1024;

// Rotated by account sequence so different accounts start with different
// personas/angles instead of identical copies.
const ACCOUNT_PERSONAS = [
  { role: '开发者教程与工具分享', persona: '务实的开发者，爱写可复现的教程和代码示例，语气专业克制' },
  { role: '社区互动与经验分享', persona: '社区活跃用户，先参与讨论再自然分享经验，语气口语化、像同行聊天' },
  { role: '长内容与观点输出', persona: '长文作者，讲背景、原理和取舍，语气沉稳、有自己的观点' },
  { role: '实测对比与数据观察', persona: '喜欢实测和算账的工程师，结论都带数据和前提条件' },
  { role: '新手向答疑与避坑', persona: '耐心的新手向导，把复杂概念拆成可照做的步骤' },
];

function emptySettings() {
  return {
    stationName: '',
    stationUrl: '',
    domain: '',
    models: '',
    priceAdvantage: '',
    campaign: '',
    notes: '',
    // Direct-run defaults: the packaged app starts with Windows and
    // checks GitHub Releases for updates, so a new version arrives
    // without a manual download. Both can be turned off in 账号设置.
    autoStart: true,
    autoUpdate: true,
    // Source runs poll GitHub and fast-forward themselves (clean tree
    // only), so a pushed fix lands locally without a manual pull.
    autoPull: true,
    // After a Cookie import creates an account, send its work handbook
    // (AGENTS.md brief) into the new Muse chat automatically.
    autoSendHandbook: true,
    // Custom AGENTS.md source (shared by all imported promotion accounts).
    handbookSourceUrl: DEFAULT_HANDBOOK_SOURCE_URL,
    handbookSourceText: '',
    handbookSourceFetchedAt: '',
    handbookSourceResolvedUrl: '',
    autoDeliverTasks: true,
    autoConfirmDispatch: true,
    lastAdminPlanHash: '',
  };
}

function createPlatform(name, url, allocId) {
  return {
    id: allocId(),
    name,
    url: url || '',
    handle: '',
    regStatus: '未注册',
    inviteLink: '',
    inviteCode: '',
    clicks: 0,
    signups: 0,
    recharges: 0,
    note: '',
  };
}

function defaultPlatforms(allocId) {
  return PLATFORM_DEFS.map(([name, url]) => createPlatform(name, url, allocId));
}

function createAccount(seq, domain, allocId) {
  const preset = ACCOUNT_PERSONAS[(Math.max(1, seq) - 1) % ACCOUNT_PERSONAS.length];
  return {
    id: allocId(),
    seq,
    name: `Muse 账号 ${seq}`,
    status: '待配置',
    note: '',
    role: preset.role,
    persona: preset.persona,
    emailAlias: `muse${seq}@${domain || '你的域名'}`,
    dailyLimit: 3,
    loginStatus: '未登录',
    briefSentHash: '',
    briefSentAt: '',
    lastUrl: '',
    tabs: [],
    activeTabIndex: 0,
    gateway: createGatewayConfig(18081 + seq),
    platforms: defaultPlatforms(allocId),
  };
}

// A pending (draft) account for the 「+ 新增 Muse」 flow: it is NOT part of
// state and has no card/window until its Cookie import succeeds, at which
// point commitPendingAccount adds it. Cancel/failure simply drops the draft
// (the caller clears its staging partition), leaving state untouched.
function createPendingAccount(state, domain, allocId) {
  const seq = (state.accounts || []).reduce((max, a) => Math.max(max, a.seq || 0), 0) + 1;
  const account = createAccount(seq, domain, allocId);
  account.loginStatus = '已导入 Cookie';
  account.createdVia = 'cookie-import';
  return account;
}

function commitPendingAccount(state, pending) {
  if (!pending || state.accounts.some((a) => a.id === pending.id)) return null;
  pending.loginStatus = '已导入 Cookie';
  pending.createdVia = 'cookie-import';
  state.accounts.push(pending);
  return pending;
}

// Embedded-browser tabs per owner (Admin or one Muse account). Only
// http/https URLs persist; titles are display text, capped and trimmed.
const MAX_TABS_PER_OWNER = 12;

function normalizeTabs(rawTabs, fallbackUrl, rawActiveIndex) {
  const tabs = [];
  if (Array.isArray(rawTabs)) {
    for (const raw of rawTabs) {
      if (tabs.length >= MAX_TABS_PER_OWNER) break;
      let url = '';
      try {
        const parsed = new URL(String(raw?.url || ''));
        if (parsed.protocol === 'http:' || parsed.protocol === 'https:') url = parsed.href;
      } catch { /* skip invalid tab */ }
      if (!url) continue;
      tabs.push({ url, title: String(raw?.title || '').slice(0, 120) });
    }
  }
  if (!tabs.length && fallbackUrl) {
    try {
      const parsed = new URL(String(fallbackUrl));
      if (parsed.protocol === 'http:' || parsed.protocol === 'https:') {
        tabs.push({ url: parsed.href, title: '' });
      }
    } catch { /* no fallback tab */ }
  }
  const activeTabIndex = tabs.length
    ? Math.min(tabs.length - 1, Math.max(0, Math.trunc(Number(rawActiveIndex) || 0)))
    : 0;
  return { tabs, activeTabIndex };
}

function createGatewayConfig(defaultPort) {
  // Unofficial gateway-protocol route: default OFF, opt-in per owner after
  // an explicit risk confirmation. No key/cookie material lives in state;
  // keys are encrypted in gateway-settings.json, cookies in userData files.
  return {
    enabled: false,
    riskAcceptedAt: '',
    baseUrl: `http://127.0.0.1:${defaultPort}/v1`,
    model: 'muse',
    managed: true,
  };
}

function normalizeGatewayConfig(raw, defaultPort) {
  const base = createGatewayConfig(defaultPort);
  if (!raw || typeof raw !== 'object') return base;
  return {
    enabled: raw.enabled === true && Boolean(raw.riskAcceptedAt),
    riskAcceptedAt: String(raw.riskAcceptedAt || ''),
    baseUrl: String(raw.baseUrl || base.baseUrl).slice(0, 200),
    model: String(raw.model || 'muse').slice(0, 120),
    managed: raw.managed !== false,
  };
}

function createAdmin() {
  return {
    name: 'Admin',
    note: '管理工作台：总览、广播派单、资料库、发布队列、转化记录与账号管理。Admin 不参与推广广播。',
    loginStatus: '未登录',
    briefSentHash: '',
    briefSentAt: '',
    lastUrl: '',
    tabs: [],
    activeTabIndex: 0,
    gateway: createGatewayConfig(18081),
  };
}

/**
 * 工匠 (the workbench developer) gets its own window + partition, fully
 * separate from Admin: Admin's Muse session runs promotion operations,
 * 工匠's session is where the user asks for workbench changes. The two
 * never share a browser session or conversation context.
 */
function createDev() {
  return {
    name: '工匠',
    loginStatus: '未登录',
    briefSentHash: '',
    briefSentAt: '',
    lastUrl: '',
    tabs: [],
    activeTabIndex: 0,
  };
}

const GATEWAY_TASK_STATUSES = ['未发送', '发送中', '已回复', '需人工处理', '发送失败'];

const TASK_DELIVERY_STATUSES = ['未投递', '投递中', '已投递', '投递失败'];
function normalizeTaskDelivery(raw) {
  return {
    status: TASK_DELIVERY_STATUSES.includes(raw?.status) ? raw.status : '未投递',
    at: String(raw?.at || ''),
    error: String(raw?.error || '').slice(0, 500),
  };
}

function normalizeTaskGateway(raw) {
  const status = GATEWAY_TASK_STATUSES.includes(raw?.status) ? raw.status : '未发送';
  return {
    status,
    reply: String(raw?.reply || '').slice(0, 12000),
    error: String(raw?.error || '').slice(0, 1000),
    sentAt: String(raw?.sentAt || ''),
    repliedAt: String(raw?.repliedAt || ''),
    attempts: Math.max(0, Number(raw?.attempts) || 0),
  };
}

function normalizeAdminChat(raw) {
  if (!Array.isArray(raw)) return [];
  return raw
    .filter((item) => item && (item.role === 'user' || item.role === 'assistant'))
    .slice(-100)
    .map((item) => ({
      id: String(item.id || ''),
      role: item.role,
      // Chat history never stores credentials; cap length defensively.
      content: String(item.content || '').slice(0, 4000),
      createdAt: String(item.createdAt || ''),
    }))
    .filter((item) => item.content);
}

function defaultState(allocId) {
  return {
    version: 4,
    admin: createAdmin(),
    dev: createDev(),
    settings: emptySettings(),
    // Fresh installs start with Admin only: no Muse account/window exists
    // until a Cookie import for a new Muse succeeds. Existing data keeps
    // its accounts.
    accounts: [],
    tasks: [],
    nextBatchId: 1,
    // One-time migrations already applied. Fresh installs have no legacy
    // placeholder accounts, so the v0.4.2 cleanup counts as done.
    migrations: { placeholderCleanupV042: true },
    // Admin AI console conversation (no API key / credentials in here).
    adminChat: [],
  };
}

function normalizePlatform(raw, allocId) {
  const base = createPlatform(String(raw?.name || '新平台'), String(raw?.url || ''), allocId);
  return {
    ...base,
    id: Number.isFinite(raw?.id) ? raw.id : base.id,
    handle: String(raw?.handle || ''),
    regStatus: String(raw?.regStatus || '未注册'),
    inviteLink: String(raw?.inviteLink || ''),
    inviteCode: String(raw?.inviteCode || ''),
    clicks: Math.max(0, Number(raw?.clicks) || 0),
    signups: Math.max(0, Number(raw?.signups) || 0),
    recharges: Math.max(0, Number(raw?.recharges) || 0),
    note: String(raw?.note || ''),
  };
}

function dedupePlatforms(platforms) {
  const seen = new Map();
  for (const platform of platforms) {
    const key = platform.name.trim().toLowerCase();
    if (!seen.has(key)) {
      seen.set(key, platform);
      continue;
    }
    // Keep the more advanced registration state / richer record on duplicates.
    const rank = { 未注册: 0, 待邮箱验证: 1, 需人工验证: 2, 已注册: 3, 可发布: 4 };
    const existing = seen.get(key);
    if ((rank[platform.regStatus] || 0) > (rank[existing.regStatus] || 0)) {
      seen.set(key, { ...existing, ...platform, id: existing.id });
    } else {
      // Fill blanks from the duplicate without losing conversion numbers.
      for (const field of ['url', 'handle', 'inviteLink', 'inviteCode', 'note']) {
        if (!existing[field] && platform[field]) existing[field] = platform[field];
      }
      existing.clicks += platform.clicks || 0;
      existing.signups += platform.signups || 0;
      existing.recharges += platform.recharges || 0;
    }
  }
  return [...seen.values()];
}

const LOGGED_IN_STATUSES = ['已导入 Cookie', '已浏览器登录'];

// A legacy placeholder: created by an old version, never imported/logged in
// (loginStatus 未登录 — 已清除 means it was logged in once and is kept), not
// created via the cookie-first flow, and with no published record.
function isPlaceholderAccount(account, publishedAccountIds) {
  if (!account) return false;
  if (account.createdVia === 'cookie-import') return false;
  if (LOGGED_IN_STATUSES.includes(account.loginStatus)) return false;
  if (account.loginStatus !== '未登录') return false;
  if (publishedAccountIds && publishedAccountIds.has(account.id)) return false;
  return true;
}

function collectIds(state) {
  const ids = [];
  for (const account of state.accounts || []) {
    ids.push(account.id);
    for (const platform of account.platforms || []) ids.push(platform.id);
  }
  for (const task of state.tasks || []) ids.push(task.id);
  return ids.filter((id) => Number.isFinite(id));
}

/**
 * Migrate any loaded state to v4 (v0.4.0 adds per-owner gateway config,
 * default off, and per-task gateway send status/reply).
 * - v0.1.0 data (accounts with subs A/B/C): top-level accounts are kept,
 *   their A/B/C platforms are merged and deduped into the account, persona /
 *   alias / daily limit are derived from the old sub-agents, and tasks are
 *   kept with sub-agent fields removed (instruction regenerated via the
 *   optional callback so no A/B/C wording remains).
 * - Already-v2 data is normalized defensively.
 * Returns { state, migrated, maxId }.
 */
function migrateState(loaded, allocId, regenerateInstruction) {
  if (!loaded || typeof loaded !== 'object') {
    const state = defaultState(allocId);
    return { state, migrated: false, maxId: Math.max(1000, ...collectIds(state)) };
  }

  const settings = { ...emptySettings(), ...(loaded.settings || {}) };
  settings.handbookSourceUrl = String(
    settings.handbookSourceUrl === null || settings.handbookSourceUrl === undefined
      ? DEFAULT_HANDBOOK_SOURCE_URL
      : settings.handbookSourceUrl,
  ).trim().slice(0, 2000);
  settings.handbookSourceText = String(settings.handbookSourceText || '').slice(0, MAX_HANDBOOK_SOURCE_CHARS);
  settings.handbookSourceFetchedAt = String(settings.handbookSourceFetchedAt || '').slice(0, 64);
  settings.handbookSourceResolvedUrl = String(settings.handbookSourceResolvedUrl || '').slice(0, 2000);
  const rawAccounts = Array.isArray(loaded.accounts) ? loaded.accounts : [];
  const isLegacy = rawAccounts.some((account) => Array.isArray(account?.subs));
  let migrated = isLegacy || loaded.version !== 4 || !loaded.admin || !loaded.dev || !Array.isArray(loaded.adminChat);

  let accounts = rawAccounts.map((raw, index) => {
    const seq = Number(raw?.seq) || index + 1;
    if (Array.isArray(raw?.subs)) {
      // Legacy v0.1.0 account with A/B/C sub-agents.
      const subs = raw.subs;
      const mergedPlatforms = dedupePlatforms(
        subs.flatMap((sub) => (Array.isArray(sub?.platforms) ? sub.platforms : []))
          .map((platform) => normalizePlatform(platform, allocId)),
      );
      const preset = ACCOUNT_PERSONAS[(Math.max(1, seq) - 1) % ACCOUNT_PERSONAS.length];
      const firstSub = subs[0] || {};
      return {
        id: Number.isFinite(raw.id) ? raw.id : allocId(),
        seq,
        name: String(raw.name || `Muse 账号 ${seq}`),
        status: String(raw.status || '待配置'),
        note: String(raw.note || ''),
        role: preset.role,
        persona: String(firstSub.persona || preset.persona),
        emailAlias: `muse${seq}@${settings.domain || '你的域名'}`,
        dailyLimit: subs.reduce((sum, sub) => sum + (Number(sub?.dailyLimit) || 0), 0) || 3,
        loginStatus: String(raw.museLoginStatus || raw.loginStatus || '未登录'),
        createdVia: String(raw.createdVia || ''),
        lastUrl: String(raw.museLastUrl || raw.lastUrl || ''),
        ...normalizeTabs(raw.tabs, raw.museLastUrl || raw.lastUrl || '', raw.activeTabIndex),
        gateway: normalizeGatewayConfig(raw.gateway, 18081 + seq),
        platforms: mergedPlatforms.length ? mergedPlatforms : defaultPlatforms(allocId),
      };
    }
    const preset = ACCOUNT_PERSONAS[(Math.max(1, seq) - 1) % ACCOUNT_PERSONAS.length];
    return {
      id: Number.isFinite(raw?.id) ? raw.id : allocId(),
      seq,
      name: String(raw?.name || `Muse 账号 ${seq}`),
      status: String(raw?.status || '待配置'),
      note: String(raw?.note || ''),
      role: String(raw?.role || preset.role),
      persona: String(raw?.persona || preset.persona),
        briefSentHash: String(raw?.briefSentHash || ''),
        briefSentAt: String(raw?.briefSentAt || ''),
      emailAlias: String(raw?.emailAlias || `muse${seq}@${settings.domain || '你的域名'}`),
      dailyLimit: Math.max(0, Number(raw?.dailyLimit) || 3),
      loginStatus: String(raw?.loginStatus || raw?.museLoginStatus || '未登录'),
      createdVia: String(raw?.createdVia || ''),
      lastUrl: String(raw?.lastUrl || raw?.museLastUrl || ''),
      ...normalizeTabs(raw?.tabs, raw?.lastUrl || raw?.museLastUrl || '', raw?.activeTabIndex),
      gateway: normalizeGatewayConfig(raw?.gateway, 18081 + seq),
      platforms: dedupePlatforms(
        (Array.isArray(raw?.platforms) ? raw.platforms : []).map((platform) => normalizePlatform(platform, allocId)),
      ),
    };
  });

  const admin = {
    ...createAdmin(),
    ...(loaded.admin && typeof loaded.admin === 'object' ? loaded.admin : {}),
  };
  admin.name = String(admin.name || 'Admin');
  admin.loginStatus = String(admin.loginStatus || '未登录');
  admin.briefSentHash = String(admin.briefSentHash || '');
  admin.briefSentAt = String(admin.briefSentAt || '');
  admin.lastUrl = String(admin.lastUrl || '');
  Object.assign(admin, normalizeTabs(admin.tabs, admin.lastUrl, admin.activeTabIndex));
  admin.gateway = normalizeGatewayConfig(admin.gateway, 18081);

  const dev = {
    ...createDev(),
    ...(loaded.dev && typeof loaded.dev === 'object' ? loaded.dev : {}),
  };
  dev.name = String(dev.name || '工匠');
  dev.loginStatus = String(dev.loginStatus || '未登录');
  dev.briefSentHash = String(dev.briefSentHash || '');
  dev.briefSentAt = String(dev.briefSentAt || '');
  dev.lastUrl = String(dev.lastUrl || '');
  Object.assign(dev, normalizeTabs(dev.tabs, dev.lastUrl, dev.activeTabIndex));

  const rawTasks = Array.isArray(loaded.tasks) ? loaded.tasks : [];
  let tasks = rawTasks.map((raw) => {
    const account = accounts.find((item) => item.id === raw?.accountId) || null;
    const platform = account
      ? account.platforms.find((item) => item.id === raw?.platformId)
        || account.platforms.find((item) => item.name === raw?.platformName)
        || null
      : null;
    const task = {
      id: Number.isFinite(raw?.id) ? raw.id : allocId(),
      batchId: Number(raw?.batchId) || 1,
      goal: String(raw?.goal || ''),
      detail: String(raw?.detail || ''),
      accountId: account ? account.id : (raw?.accountId ?? null),
      platformId: platform ? platform.id : (raw?.platformId ?? null),
      accountName: account ? account.name : String(raw?.accountName || '未知账号'),
      platformName: platform ? platform.name : String(raw?.platformName || '未知平台'),
      angle: String(raw?.angle || ''),
      status: String(raw?.status || '待派发'),
      publishedUrl: String(raw?.publishedUrl || ''),
      failureReason: String(raw?.failureReason || ''),
      draftContent: String(raw?.draftContent || ''),
      source: String(raw?.source || 'manual'),
      gateway: normalizeTaskGateway(raw?.gateway),
      delivery: normalizeTaskDelivery(raw?.delivery),
      instruction: '',
      createdAt: String(raw?.createdAt || new Date().toISOString()),
    };
    if (account && platform && typeof regenerateInstruction === 'function') {
      task.instruction = regenerateInstruction({
        account,
        platform,
        goal: task.goal,
        detail: task.detail,
        angle: task.angle,
        settings,
      });
    } else if (!isLegacy && typeof raw?.instruction === 'string') {
      task.instruction = raw.instruction;
    } else {
      task.instruction = `${task.accountName} → ${task.platformName}\n\n推广目标：${task.goal}\n专属角度：${task.angle}\n\n请按该平台规范改写内容，发布前把最终文案发我确认；完成后回报发布链接。`;
    }
    return task;
  });
  if (rawTasks.some((task) => task && ('subId' in task || 'subCode' in task || 'subRole' in task))) {
    migrated = true;
  }

  // v0.4.2 one-time cleanup: accounts created by old versions before any
  // Cookie import (never logged in, nothing published) are placeholders and
  // must not show — accounts only appear after a Cookie import. Imported /
  // browser-logged-in accounts, accounts with published records, Admin,
  // settings/library and their tasks are kept. The marker makes this run
  // exactly once, so an account created by import and later cleared (or
  // manually marked 未登录) is never auto-deleted on a later launch.
  const migrations = {
    ...(loaded.migrations && typeof loaded.migrations === 'object' ? loaded.migrations : {}),
  };
  const cleanup = { removedAccounts: 0, removedTasks: 0, removedAccountIds: [] };
  if (migrations.placeholderCleanupV042 !== true) {
    const publishedAccountIds = new Set(
      tasks.filter((task) => task.status === '已发布' || task.publishedUrl).map((task) => task.accountId),
    );
    const placeholders = accounts.filter((account) => isPlaceholderAccount(account, publishedAccountIds));
    if (placeholders.length) {
      const removedIds = new Set(placeholders.map((account) => account.id));
      cleanup.removedAccounts = placeholders.length;
      cleanup.removedAccountIds = [...removedIds];
      const beforeTasks = tasks.length;
      tasks = tasks.filter((task) => !removedIds.has(task.accountId));
      cleanup.removedTasks = beforeTasks - tasks.length;
      accounts = accounts.filter((account) => !removedIds.has(account.id));
    }
    migrations.placeholderCleanupV042 = true;
    migrated = true;
  }

  const state = {
    version: 4,
    admin,
    dev,
    settings,
    accounts,
    tasks,
    nextBatchId: Math.max(1, Number(loaded.nextBatchId) || 1),
    migrations,
    adminChat: normalizeAdminChat(loaded.adminChat),
  };
  return { state, migrated, cleanup, maxId: Math.max(1000, ...collectIds(state)) };
}

const stateApi = {
  PLATFORM_DEFS,
  ACCOUNT_PERSONAS,
  DEFAULT_HANDBOOK_SOURCE_URL,
  MAX_HANDBOOK_SOURCE_CHARS,
  emptySettings,
  createPlatform,
  defaultPlatforms,
  createAccount,
  createPendingAccount,
  commitPendingAccount,
  createAdmin,
  createDev,
  createGatewayConfig,
  normalizeGatewayConfig,
  normalizeTaskGateway,
  GATEWAY_TASK_STATUSES,
  defaultState,
  dedupePlatforms,
  isPlaceholderAccount,
  LOGGED_IN_STATUSES,
  migrateState,
  normalizeAdminChat,
  normalizeTabs,
  MAX_TABS_PER_OWNER,
};

if (typeof module !== 'undefined' && module.exports) {
  module.exports = stateApi;
}
if (typeof window !== 'undefined') {
  window.WorkbenchState = stateApi;
}
