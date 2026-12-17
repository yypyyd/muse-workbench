'use strict';

const assert = require('node:assert/strict');
const WS = require('../state');
const Service = require('../dispatch-service');

let counter = 9000;
const allocId = () => { counter += 1; return counter; };
const buildInstruction = ({ account, platform, goal, angle }) => `${account.name}→${platform.name} ${goal} ${angle}`;

const state = WS.defaultState(allocId);
state.settings.stationName = '示例中转站';
state.accounts.push(WS.createAccount(1, '', allocId), WS.createAccount(2, '', allocId));

// listAccounts / getLibrary / getAdminContext
{
  const accounts = Service.listAccounts(state);
  assert.equal(accounts.length, 2);
  assert.equal(accounts[0].platforms.length, 9);
  assert.equal(Service.getLibrary(state).stationName, '示例中转站');
  const context = Service.getAdminContext(state);
  assert.equal(context.accounts.length, 2);
  assert.ok(!JSON.stringify(context).includes('apiKey'));
}

// previewDispatch validates without creating
{
  const { plan, warnings } = Service.previewDispatch(state, {
    type: 'create_dispatch', goal: '推广', accountScope: 'all', platforms: ['GitHub', '未知平台'],
  });
  assert.ok(plan);
  assert.equal(plan.rows.length, 2);
  assert.ok(warnings.some((w) => w.includes('未知平台')));
  assert.equal(state.tasks.length, 0, 'preview must not create tasks');
}

// createDispatch via action (API console / future MCP path)
{
  const { tasks } = Service.createDispatch(state, {
    action: { type: 'create_dispatch', goal: '推广接入', accountScope: 'all', platforms: ['GitHub', 'Reddit'] },
    source: 'admin-ai',
    allocId,
    buildInstruction,
  });
  assert.equal(tasks.length, 4);
  assert.equal(state.tasks.length, 4);
  assert.equal(Service.listQueue(state).length, 4);
  assert.equal(Service.listQueue(state, { status: '待注册' }).length, 4);
}

// createDispatch via plan (bridge import path) preserves angle + draft, revalidates
// (uses DEV.to: GitHub already has an open registration task from the block above)
{
  const devto = state.accounts[0].platforms.find((platform) => platform.name === 'DEV.to');
  const { tasks } = Service.createDispatch(state, {
    plan: {
      goal: '桥接推广',
      detail: '',
      accountIds: [state.accounts[0].id],
      platforms: ['DEV.to'],
      rows: [{
        accountId: state.accounts[0].id,
        accountName: state.accounts[0].name,
        platformId: devto.id,
        platformName: 'DEV.to',
        regStatus: '未注册',
        angle: '桥接专属角度',
        draftContent: '桥接草稿',
      }],
    },
    source: 'admin-claude-bridge',
    allocId,
    buildInstruction,
  });
  assert.equal(tasks.length, 1);
  assert.equal(tasks[0].angle, '桥接专属角度');
  assert.equal(tasks[0].draftContent, '桥接草稿');
  assert.equal(tasks[0].source, 'admin-claude-bridge');
}

// Invalid dispatch throws and creates nothing
{
  const before = state.tasks.length;
  assert.throws(() => Service.createDispatch(state, {
    action: { type: 'create_dispatch', goal: 'x', accountScope: 'selected', accountIds: [123456], platforms: [] },
    allocId,
    buildInstruction,
  }));
  assert.equal(state.tasks.length, before);
}

// duplicate dispatch is skipped: same goal, and registration duplicates
// even when the goal wording differs
{
  const before = state.tasks.length;
  const sameGoal = Service.createDispatch(state, {
    action: { type: 'create_dispatch', goal: '推广接入', accountScope: 'all', platforms: ['GitHub', 'Reddit'] },
    source: 'admin-ai',
    allocId,
    buildInstruction,
  });
  assert.equal(sameGoal.tasks.length, 0, 'same-goal open tasks must not duplicate');
  assert.equal(sameGoal.skipped.length, 4);
  assert.equal(state.tasks.length, before);

  const regDup = Service.createDispatch(state, {
    action: { type: 'create_dispatch', goal: '换个说法去注册', accountScope: 'selected', accountIds: [state.accounts[0].id], platforms: ['GitHub'] },
    source: 'admin-ai',
    allocId,
    buildInstruction,
  });
  assert.equal(regDup.tasks.length, 0, 'open registration task blocks a second registration dispatch');
  assert.equal(regDup.skipped.length, 1);
  assert.equal(state.tasks.length, before);

  // a different goal on a platform with no open registration task still creates
  const fresh = Service.createDispatch(state, {
    action: { type: 'create_dispatch', goal: '全新目标', accountScope: 'selected', accountIds: [state.accounts[0].id], platforms: ['Discord'] },
    source: 'admin-ai',
    allocId,
    buildInstruction,
  });
  assert.equal(fresh.tasks.length, 1);
  assert.equal(state.tasks.length, before + 1);
}

// dedupeOpenTasks cleans duplicates already in the queue, keeps issued one
{
  const dupState = WS.defaultState(allocId);
  dupState.accounts.push(WS.createAccount(1, '', allocId));
  const account = dupState.accounts[0];
  const base = {
    accountId: account.id,
    platformId: account.platforms[0].id,
    platformName: account.platforms[0].name,
    status: '待注册',
    publishedUrl: '',
    failureReason: '',
    draftContent: '',
    instruction: 'x',
    gateway: { status: '未发送', reply: '', error: '', sentAt: '', repliedAt: '', attempts: 0 },
  };
  dupState.tasks.push(
    { ...base, id: allocId(), batchId: 2, goal: 'Admin 计划注册', delivery: { status: '未投递', at: '', error: '' }, createdAt: '2026-12-17T08:10:00.000Z' },
    { ...base, id: allocId(), batchId: 1, goal: '手动广播注册', delivery: { status: '已投递', at: '', error: '' }, createdAt: '2026-12-17T08:00:00.000Z' },
    { ...base, id: allocId(), batchId: 3, goal: '已发布的旧任务', status: '已发布', delivery: { status: '已投递', at: '', error: '' }, createdAt: '2026-12-17T07:00:00.000Z' },
  );
  const removed = Service.dedupeOpenTasks(dupState);
  assert.equal(removed.length, 1);
  assert.equal(dupState.tasks.length, 2);
  assert.ok(dupState.tasks.some((task) => task.batchId === 1), 'already-issued task is kept');
  assert.ok(dupState.tasks.some((task) => task.status === '已发布'), 'published task is untouched');
}

// updateTask validation
{
  const task = state.tasks[0];
  Service.updateTask(state, task.id, { status: '已发布', publishedUrl: 'https://example.com/post/1' });
  assert.equal(task.status, '已发布');
  assert.throws(() => Service.updateTask(state, task.id, { status: '乱写的状态' }));
  assert.throws(() => Service.updateTask(state, task.id, { publishedUrl: 'javascript:alert(1)' }));
  assert.throws(() => Service.updateTask(state, 987654, { status: '已发布' }));
}

console.log('DISPATCH_SERVICE_TEST_OK');
