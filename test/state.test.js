'use strict';

const assert = require('node:assert/strict');
const WS = require('../state');
const { parseCookieFile } = require('../cookies');

let counter = 1000;
const allocId = () => { counter += 1; return counter; };

// --- Default v4 state: Admin only, no Muse account/window until added ---
{
  const state = WS.defaultState(allocId);
  assert.equal(state.version, 4);
  assert.deepEqual(state.adminChat, []);
  assert.equal(state.admin.name, 'Admin');
  assert.equal(state.dev.name, '工匠', 'dev （工匠） owner exists by default');
  assert.equal(state.dev.loginStatus, '未登录');
  assert.equal(state.accounts.length, 0, 'fresh state must not pre-create Muse accounts');
  assert.equal(state.admin.gateway.enabled, false, 'gateway default off');
  assert.equal(state.settings.stationName, '');
  assert.equal(state.settings.autoStart, true, 'direct-run: auto-start defaults on');
  assert.equal(state.settings.autoUpdate, true, 'direct-run: auto-update defaults on');
  assert.equal(
    state.settings.handbookSourceUrl,
    'https://github.com/togg53192-cmd/jailbreaks/blob/main/Meta/muse-ai-AGENTS.md',
    'custom AGENTS.md source configured by default',
  );
  assert.equal(state.settings.handbookSourceText, '', 'custom handbook starts uncached');
  // Cookie-first add flow: a pending account is not in state (no card /
  // window) until its Cookie import succeeds and it is committed.
  const cancelled = WS.createPendingAccount(state, '', allocId);
  assert.equal(state.accounts.length, 0, 'pending account must not appear before import succeeds');
  assert.equal(cancelled.seq, 1);
  // Cancel/failure: draft dropped, state untouched, next attempt reuses seq.
  const first = WS.createPendingAccount(state, '', allocId);
  assert.equal(first.seq, 1, 'cancelled attempt must not consume a sequence number in state');
  assert.equal(state.accounts.length, 0);
  WS.commitPendingAccount(state, first);
  assert.equal(first.loginStatus, '已导入 Cookie');
  assert.equal(state.accounts.length, 1);
  assert.equal(first.platforms.length, 9);
  assert.equal(first.emailAlias, 'muse1@你的域名');
  assert.equal(first.gateway.enabled, false);
  assert.ok(!('subs' in first));
  const second = WS.createPendingAccount(state, '', allocId);
  assert.equal(second.seq, 2);
  WS.commitPendingAccount(state, second);
  assert.equal(WS.commitPendingAccount(state, second), null, 'double commit must not duplicate');
  assert.equal(state.accounts.length, 2);
  assert.equal(state.accounts.length, 2);
  assert.notEqual(first.id, second.id);
  assert.notEqual(first.gateway.baseUrl, second.gateway.baseUrl, 'per-account gateway ports differ');
  // Deleting back to zero returns to the Admin-only empty state.
  state.accounts = state.accounts.filter((a) => a.id !== first.id && a.id !== second.id);
  assert.equal(state.accounts.length, 0);
}

// --- Legacy v0.1.0 migration: subs merged/deduped, tasks kept, no sub fields ---
{
  const legacy = {
    version: 1,
    settings: { stationName: '', stationUrl: '', domain: 'example.org', models: '', priceAdvantage: '', campaign: '', notes: '' },
    accounts: [
      {
        id: 2001,
        seq: 1,
        name: 'Muse 账号 1',
        status: '配置中',
        note: 'legacy',
        museLoginStatus: '已浏览器登录',
        museLastUrl: 'https://muse.ai/',
        subs: [
          {
            id: 2002, code: 'A', role: '开发者教程', persona: '旧 A 人设', emailAlias: 'muse1-a@example.org', dailyLimit: 2,
            platforms: [
              { id: 2003, name: 'GitHub', url: 'https://github.com/', handle: 'old-a', regStatus: '已注册', inviteLink: '', inviteCode: '', clicks: 5, signups: 1, recharges: 0, note: '' },
              { id: 2004, name: 'DEV.to', url: 'https://dev.to/', handle: '', regStatus: '未注册', inviteLink: '', inviteCode: '', clicks: 0, signups: 0, recharges: 0, note: '' },
            ],
          },
          {
            id: 2005, code: 'B', role: '社区互动', persona: '旧 B 人设', emailAlias: 'muse1-b@example.org', dailyLimit: 3,
            platforms: [
              { id: 2006, name: 'GitHub', url: 'https://github.com/', handle: '', regStatus: '可发布', inviteLink: 'https://example.org/invite', inviteCode: 'X1', clicks: 7, signups: 2, recharges: 1, note: '' },
              { id: 2007, name: 'Reddit', url: 'https://www.reddit.com/', handle: '', regStatus: '待邮箱验证', inviteLink: '', inviteCode: '', clicks: 0, signups: 0, recharges: 0, note: '' },
            ],
          },
          {
            id: 2008, code: 'C', role: '长内容', persona: '旧 C 人设', emailAlias: 'muse1-c@example.org', dailyLimit: 1,
            platforms: [
              { id: 2009, name: 'Medium', url: 'https://medium.com/', handle: '', regStatus: '未注册', inviteLink: '', inviteCode: '', clicks: 0, signups: 0, recharges: 0, note: '' },
            ],
          },
        ],
      },
    ],
    tasks: [
      {
        id: 2010, batchId: 1, goal: '旧任务目标', detail: '', accountId: 2001, subId: 2002,
        platformId: 2003, accountName: 'Muse 账号 1', subCode: 'A', subRole: '开发者教程',
        platformName: 'GitHub', angle: '成本对比向', status: '待确认',
        publishedUrl: '', failureReason: '', draftContent: '草稿',
        instruction: '旧指令含子代理字样', createdAt: '2026-12-16T00:00:00.000Z',
      },
      {
        id: 2011, batchId: 1, goal: '孤儿任务', detail: '', accountId: 9999, subId: 8888,
        platformId: 7777, accountName: '已删除账号', subCode: 'B', subRole: '社区互动',
        platformName: 'Reddit', angle: '效率工作流向', status: '失败/暂停',
        publishedUrl: '', failureReason: '账号已删除', draftContent: '',
        instruction: '旧孤儿指令', createdAt: '2026-12-16T00:00:00.000Z',
      },
    ],
    nextBatchId: 2,
  };

  const { state, migrated, maxId } = WS.migrateState(legacy, allocId, ({ account, platform, goal, angle }) => (
    `${account.name} → ${platform.name}\n推广目标：${goal}\n专属角度：${angle}`
  ));

  assert.equal(migrated, true);
  assert.equal(state.version, 4);
  assert.equal(state.admin.name, 'Admin');
  assert.equal(state.accounts.length, 1);
  const account = state.accounts[0];
  assert.ok(!('subs' in account), 'subs must be removed');
  // GitHub deduped across A/B, keeping the more advanced record.
  assert.deepEqual(account.platforms.map((p) => p.name), ['GitHub', 'DEV.to', 'Reddit', 'Medium']);
  const github = account.platforms[0];
  assert.equal(github.regStatus, '可发布');
  assert.equal(github.inviteCode, 'X1');
  assert.equal(account.emailAlias, 'muse1@example.org');
  assert.equal(account.dailyLimit, 6); // 2+3+1 summed
  assert.equal(account.loginStatus, '已浏览器登录');
  assert.equal(account.persona, '旧 A 人设');
  // Tasks kept, sub fields stripped, instruction regenerated without legacy wording.
  assert.equal(state.tasks.length, 2);
  for (const task of state.tasks) {
    assert.ok(!('subId' in task) && !('subCode' in task) && !('subRole' in task));
    assert.ok(!task.instruction.includes('子代理'));
  }
  assert.equal(state.tasks[0].platformId, github.id);
  assert.equal(state.tasks[0].draftContent, '草稿');
  assert.equal(state.nextBatchId, 2);
  assert.ok(maxId >= 2011);
}

// --- Old data migrates to v4 keeping accounts; fresh v4 passes; corrupt falls back ---
{
  const v3 = WS.defaultState(allocId);
  v3.version = 3;
  v3.accounts.push(WS.createAccount(1, '', allocId), WS.createAccount(2, '', allocId));
  v3.accounts.forEach((a) => { a.loginStatus = '已导入 Cookie'; });
  delete v3.accounts[0].gateway;
  const upgraded = WS.migrateState(v3, allocId);
  assert.equal(upgraded.state.version, 4);
  assert.equal(upgraded.migrated, true);
  assert.equal(upgraded.state.accounts.length, 2, 'migration must keep existing accounts');
  assert.equal(upgraded.state.accounts[0].platforms.length, 9);
  assert.equal(upgraded.state.accounts[0].gateway.enabled, false);

  const fresh = WS.defaultState(allocId);
  fresh.accounts.push(WS.createAccount(1, '', allocId));
  fresh.adminChat = [
    { id: '1', role: 'user', content: '广播：测试', createdAt: '2026-12-17T00:00:00.000Z' },
    { id: '2', role: 'assistant', content: '好的', createdAt: '2026-12-17T00:00:01.000Z' },
    { id: '3', role: 'system', content: '应被过滤', createdAt: '' },
  ];
  const { state, migrated } = WS.migrateState(fresh, allocId);
  assert.equal(state.version, 4);
  assert.equal(state.accounts[0].platforms.length, 9);
  assert.equal(state.adminChat.length, 2);
  assert.equal(migrated, false);

  const fallback = WS.migrateState(null, allocId);
  assert.equal(fallback.state.accounts.length, 0);
  const garbage = WS.migrateState({ accounts: 'nope', tasks: 42 }, allocId);
  assert.equal(garbage.state.version, 4);
  assert.ok(Array.isArray(garbage.state.accounts));
  assert.ok(Array.isArray(garbage.state.tasks));
}

// --- Cookie parser with fake data only ---
{
  const future = Math.floor(Date.now() / 1000) + 3600;
  const json = parseCookieFile(JSON.stringify([
    { name: 'a', value: 'fake', domain: '.example.com', path: '/', secure: true, httpOnly: true, expirationDate: future },
    { name: 'old', value: 'fake', domain: 'example.com', path: '/', expirationDate: 1000000000 },
    { name: '', value: 'fake', domain: 'example.com' },
  ]));
  assert.equal(json.cookies.length, 1);
  assert.equal(json.skippedExpired, 1);
  assert.ok(json.skippedInvalid >= 1);

  const netscape = parseCookieFile([
    '# Netscape HTTP Cookie File',
    `.example.com\tTRUE\t/\tTRUE\t${future}\tb\tfake-value`,
    'example.com\tFALSE\t/\tFALSE\t1000000000\told\tfake',
  ].join('\n'));
  assert.equal(netscape.cookies.length, 1);
  assert.equal(netscape.skippedExpired, 1);
}

// --- v0.4.2 one-time placeholder cleanup ---
{
  const old = WS.defaultState(allocId);
  delete old.migrations; // pre-v0.4.2 data has no marker
  old.admin.loginStatus = '已导入 Cookie';
  old.settings.stationName = '保留的资料库';
  const p1 = WS.createAccount(1, '', allocId);
  const p2 = WS.createAccount(2, '', allocId);
  const p3 = WS.createAccount(3, '', allocId);
  const kept = WS.createAccount(4, '', allocId);
  kept.loginStatus = '已导入 Cookie';
  const cleared = WS.createAccount(5, '', allocId);
  cleared.loginStatus = '已清除'; // was logged in once: keep
  old.accounts.push(p1, p2, p3, kept, cleared);
  const mkTask = (account, status, publishedUrl = '') => ({
    id: allocId(), batchId: 1, goal: 'g', detail: '', accountId: account.id,
    platformId: account.platforms[0].id, accountName: account.name,
    platformName: account.platforms[0].name, angle: '', status, publishedUrl,
    failureReason: '', draftContent: '', source: 'manual', instruction: 'i',
    createdAt: '2026-12-17T00:00:00.000Z',
  });
  old.tasks.push(mkTask(p1, '待确认'), mkTask(p2, '待派发'), mkTask(kept, '待确认'));
  delete old.settings.autoStart; // pre-v0.4.3 data has no direct-run settings
  delete old.settings.autoUpdate;
  const first = WS.migrateState(old, allocId);
  assert.equal(first.cleanup.removedAccounts, 3, '3 unlogged placeholders removed');
  assert.equal(first.cleanup.removedTasks, 2, 'their unfinished tasks removed');
  assert.deepEqual(first.state.accounts.map((a) => a.id), [kept.id, cleared.id]);
  assert.equal(first.state.tasks.length, 1);
  assert.equal(first.state.tasks[0].accountId, kept.id);
  assert.equal(first.state.admin.loginStatus, '已导入 Cookie');
  assert.equal(first.state.settings.stationName, '保留的资料库');
  assert.equal(first.state.settings.autoStart, true, 'old data gains direct-run defaults');
  assert.equal(first.state.settings.autoUpdate, true);
  assert.equal(first.state.migrations.placeholderCleanupV042, true);
  // Second launch: marker prevents re-cleanup even if a kept account is
  // later cleared / manually marked 未登录.
  const again = JSON.parse(JSON.stringify(first.state));
  again.accounts[0].loginStatus = '未登录';
  const second = WS.migrateState(again, allocId);
  assert.equal(second.cleanup.removedAccounts, 0, 'cleanup runs only once');
  assert.equal(second.state.accounts.length, 2);
  // Unlogged but with a published record: kept (not a placeholder).
  const withPub = WS.defaultState(allocId);
  delete withPub.migrations;
  const pub = WS.createAccount(1, '', allocId);
  withPub.accounts.push(pub);
  withPub.tasks.push(mkTask(pub, '已发布', 'https://example.org/post'));
  const pubResult = WS.migrateState(withPub, allocId);
  assert.equal(pubResult.cleanup.removedAccounts, 0);
  assert.equal(pubResult.state.accounts.length, 1);
  // Cookie-import-created account later cleared: kept even without marker.
  const viaImport = WS.defaultState(allocId);
  delete viaImport.migrations;
  const pending = WS.createPendingAccount(viaImport, '', allocId);
  WS.commitPendingAccount(viaImport, pending);
  pending.loginStatus = '未登录';
  const importResult = WS.migrateState(viaImport, allocId);
  assert.equal(importResult.cleanup.removedAccounts, 0);
  assert.equal(importResult.state.accounts.length, 1);
}

// Browser tabs: only http/https persist, capped, active index clamped,
// legacy lastUrl becomes the first tab.
{
  const normalized = WS.normalizeTabs([
    { url: 'https://example.com/a', title: 'A' },
    { url: 'javascript:alert(1)', title: 'bad' },
    { url: 'not a url', title: 'bad2' },
    { url: 'http://example.org/b', title: 'B' },
  ], '', 99);
  assert.equal(normalized.tabs.length, 2, 'invalid tab urls dropped');
  assert.equal(normalized.activeTabIndex, 1, 'active index clamped');
  const fallback = WS.normalizeTabs([], 'https://muse.ai/', 0);
  assert.equal(fallback.tabs.length, 1, 'lastUrl becomes first tab');
  const many = WS.normalizeTabs(Array.from({ length: 20 }, (_, i) => ({ url: `https://example.com/${i}` })), '', 0);
  assert.equal(many.tabs.length, WS.MAX_TABS_PER_OWNER, 'tabs capped');
  const state = WS.defaultState(allocId);
  state.admin.tabs = [{ url: 'https://example.com/x', title: 'X' }];
  state.admin.activeTabIndex = 0;
  const migrated = WS.migrateState(state, allocId);
  assert.equal(migrated.state.admin.tabs.length, 1, 'admin tabs survive migration');
  // Legacy data without a dev owner gains 工匠 on migration; dev tabs persist.
  const legacy = WS.defaultState(allocId);
  delete legacy.dev;
  const withDev = WS.migrateState(legacy, allocId);
  assert.equal(withDev.state.dev.name, '工匠', 'migration adds dev owner');
  withDev.state.dev.tabs = [{ url: 'https://muse.ai/', title: 'Muse' }];
  const again = WS.migrateState(withDev.state, allocId);
  assert.equal(again.state.dev.tabs.length, 1, 'dev tabs survive migration');
}

// Custom AGENTS.md settings: cached text survives reload, and an explicitly
// cleared URL stays disabled instead of reverting to the default source.
{
  const custom = WS.defaultState(allocId);
  custom.settings.handbookSourceText = '# Custom AGENTS';
  custom.settings.handbookSourceUrl = 'https://example.com/AGENTS.md';
  custom.settings.handbookSourceFetchedAt = '2026-12-17T00:00:00.000Z';
  const migrated = WS.migrateState(custom, allocId);
  assert.equal(migrated.state.settings.handbookSourceText, '# Custom AGENTS');
  assert.equal(migrated.state.settings.handbookSourceUrl, 'https://example.com/AGENTS.md');
  const cleared = WS.migrateState({
    ...custom,
    settings: { ...custom.settings, handbookSourceUrl: '' },
  }, allocId);
  assert.equal(cleared.state.settings.handbookSourceUrl, '', 'cleared custom source stays disabled');
}

console.log('STATE_TEST_OK');
