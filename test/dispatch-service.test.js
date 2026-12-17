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
{
  const { tasks } = Service.createDispatch(state, {
    plan: {
      goal: '桥接推广',
      detail: '',
      accountIds: [state.accounts[0].id],
      platforms: ['GitHub'],
      rows: [{
        accountId: state.accounts[0].id,
        accountName: state.accounts[0].name,
        platformId: state.accounts[0].platforms[0].id,
        platformName: 'GitHub',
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
