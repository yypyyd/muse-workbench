'use strict';

const assert = require('node:assert/strict');
const Handbook = require('../handbook');

const settings = {
  stationName: '示例中转站',
  stationUrl: 'https://example.com',
  models: 'claude-sonnet',
  priceAdvantage: '低价',
  campaign: '',
  notes: '',
};

const account = {
  id: 1,
  name: 'Muse 账号 1',
  role: '开发者教程与工具分享',
  persona: '务实的开发者',
  emailAlias: 'muse1@example.com',
  dailyLimit: 3,
  platforms: [
    { name: 'GitHub', regStatus: '未注册', handle: '' },
    { name: 'Reddit', regStatus: '可发布', handle: 'dev-one' },
  ],
};

const accountBook = Handbook.buildAccountHandbook({ account, settings });
assert.ok(accountBook.includes('# Muse 账号 1 工作手册'));
assert.ok(accountBook.includes('示例中转站'));
assert.ok(accountBook.includes('用你自己能用的邮箱和方式完成'));
assert.ok(accountBook.includes('不需要向用户索要邮箱'));
assert.ok(accountBook.includes('Reddit（状态：可发布，账号名：dev-one）'));
assert.ok(accountBook.includes('不要自动发布'));
assert.ok(accountBook.includes('不要绕过验证'));

// Empty library must warn against inventing facts.
const emptyBook = Handbook.buildAccountHandbook({ account, settings: {} });
assert.ok(emptyBook.includes('资料库尚未填写'));
assert.ok(emptyBook.includes('不要编造'));

// Hash is the version: stable for same input, changes with persona.
assert.equal(Handbook.handbookHash(accountBook), Handbook.handbookHash(accountBook));
const changed = Handbook.buildAccountHandbook({
  account: { ...account, persona: '另一种语气' },
  settings,
});
assert.notEqual(Handbook.handbookHash(changed), Handbook.handbookHash(accountBook));

// Admin and dev handbooks are separate from account handbooks.
const adminBook = Handbook.buildAdminHandbook({ settings, accounts: [account] });
assert.ok(adminBook.includes('Admin 工作手册'));
assert.ok(adminBook.includes('广播派单'));
assert.ok(adminBook.includes('Muse 账号 1（id 1）：开发者教程与工具分享'));
assert.ok(adminBook.includes('平台：GitHub'));
assert.ok(adminBook.includes('"type":"create_dispatch"'));
assert.ok(!adminBook.includes('你负责的平台'));

const devBook = Handbook.buildDevHandbook();
assert.ok(devBook.includes('工匠 工作手册'));
assert.ok(devBook.includes('只改工作台本身'));
assert.ok(devBook.includes('界面不显示解释性注释文字'));

// Send wrapper carries the version marker the auto-send verifies against.
const wrapped = Handbook.wrapForSend(accountBook, account.name);
assert.ok(wrapped.startsWith(`工作手册 · Muse 账号 1 · v${Handbook.handbookHash(accountBook)}`));
assert.ok(wrapped.includes('不要阅读'));
assert.ok(wrapped.includes('原样保存为你的 AGENTS.md'));
assert.ok(wrapped.includes(accountBook));

console.log('HANDBOOK_TEST_OK');
