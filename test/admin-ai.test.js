'use strict';

const assert = require('node:assert/strict');
const http = require('node:http');
const fs = require('node:fs/promises');
const os = require('node:os');
const path = require('node:path');
const AI = require('../admin-ai');
const WS = require('../state');
const { createSecretStore } = require('../secret-store');

let counter = 5000;
const allocId = () => { counter += 1; return counter; };

function sampleState() {
  const state = WS.defaultState(allocId);
  state.settings = {
    stationName: '示例中转站', stationUrl: 'https://relay.example/', domain: 'relay.example',
    models: 'Claude Code', priceAdvantage: '价格透明', campaign: '', notes: '',
  };
  state.accounts.push(WS.createAccount(1, 'relay.example', allocId));
  const second = WS.createAccount(2, 'relay.example', allocId);
  state.accounts.push(second);
  state.accounts[0].platforms[0].regStatus = '可发布';
  return state;
}

async function main() {
  const state = sampleState();
  const accounts = state.accounts;

  // --- Context sanitization: no credentials, only needed fields ---
  {
    const dirty = structuredClone(state);
    dirty.settings.apiKey = 'sk-should-never-leak';
    dirty.accounts[0].note = 'private note';
    dirty.accounts[0].platforms[0].inviteCode = 'INVITE-SECRET-ISH';
    const context = AI.buildContext(dirty);
    const serialized = JSON.stringify(context);
    assert.ok(!serialized.includes('sk-should-never-leak'));
    assert.ok(!serialized.includes('private note'));
    assert.ok(!serialized.includes('INVITE-SECRET-ISH'));
    assert.equal(context.accounts.length, 2);
    assert.equal(context.accounts[0].platforms[0].registrationStatus, '可发布');
    assert.deepEqual(AI.stripSecrets({ apiKey: 'x', nested: { authorization: 'y', keep: 1 } }), { nested: { keep: 1 } });
  }

  // --- Structured plan parsing + validation ---
  {
    const good = AI.parseModelPlan(JSON.stringify({
      reply: '已规划',
      action: {
        type: 'create_dispatch', goal: '推广 Claude Code 接入', detail: '讲价格和稳定性',
        accountScope: 'all', platforms: ['GitHub', 'DEV.to', 'Reddit'],
      },
    }), accounts);
    assert.ok(good.plan);
    assert.equal(good.plan.rows.length, 6); // 2 accounts × 3 platforms
    assert.equal(new Set(good.plan.rows.map((r) => r.angle)).size, 6, 'angles differentiated');

    const fenced = AI.parseModelPlan('```json\n{"reply":"ok","action":{"type":"none"}}\n```', accounts);
    assert.equal(fenced.plan, null);
    assert.equal(fenced.reply, 'ok');

    const invalid = AI.parseModelPlan('这不是 JSON，只是一段普通回复', accounts);
    assert.equal(invalid.plan, null);
    assert.ok(invalid.reply.includes('普通回复'));

    const unknown = AI.parseModelPlan(JSON.stringify({
      reply: 'x',
      action: {
        type: 'create_dispatch', goal: '推广', accountScope: 'selected',
        accountIds: [accounts[0].id, 999999], platforms: ['GitHub', '不存在的平台'],
      },
    }), accounts);
    assert.ok(unknown.plan);
    assert.equal(unknown.plan.rows.length, 1);
    assert.ok(unknown.warnings.some((w) => w.includes('未知账号')));
    assert.ok(unknown.warnings.some((w) => w.includes('未知平台')));

    const allUnknown = AI.parseModelPlan(JSON.stringify({
      reply: 'x',
      action: { type: 'create_dispatch', goal: '推广', accountScope: 'selected', accountIds: [424242], platforms: [] },
    }), accounts);
    assert.equal(allUnknown.plan, null, 'unknown-only accounts must not create a plan');
  }

  // --- Local fallback command ---
  {
    const local = AI.parseLocalCommand('广播：推广新模型接入', accounts);
    assert.ok(local.plan);
    assert.equal(local.plan.rows.length, 18); // 2 accounts × 9 platforms
    assert.equal(AI.parseLocalCommand('随便聊聊', accounts), null);
    const empty = AI.parseLocalCommand('派单：', accounts);
    assert.equal(empty.plan, null);
  }

  // --- Admin Muse bridge: context pack + reply import ---
  {
    const pack = AI.buildAdminClaudeContextPack({ state, instruction: '只发 GitHub 和 Reddit' });
    assert.ok(pack.includes('Muse 账号 1'));
    assert.ok(pack.includes('GitHub'));
    assert.ok(pack.includes('只发 GitHub 和 Reddit'));
    assert.ok(pack.includes('create_dispatch'));
    assert.ok(!pack.includes('sk-'), 'pack must not contain keys');
    assert.ok(!/cookie\s*[:=]\s*\S+/i.test(pack.replace('不含 Cookie、密码或 API Key', '')));

    const replyText = [
      '好的，我按你的账号情况规划如下：',
      JSON.stringify({
        reply: '已按两个账号规划',
        action: {
          type: 'create_dispatch', goal: '推广接入', accountScope: 'all',
          platforms: ['GitHub', 'Reddit', '未知平台'],
          angles: [{ accountId: accounts[0].id, platform: 'GitHub', angle: '专属角度 X' }],
          drafts: [{ accountId: accounts[0].id, platform: 'GitHub', title: '标题', content: '草稿正文' }],
        },
      }),
      '确认后把这段复制回工作台即可。',
    ].join('\n');
    const imported = AI.parseAdminClaudeReply(replyText, accounts);
    assert.equal(imported.error, '');
    assert.ok(imported.plan);
    assert.equal(imported.plan.rows.length, 4);
    assert.ok(imported.warnings.some((w) => w.includes('未知平台')));
    const first = imported.plan.rows.find((r) => r.accountId === accounts[0].id && r.platformName === 'GitHub');
    assert.equal(first.angle, '专属角度 X');
    assert.ok(first.draftContent.includes('草稿正文'));

    const badJson = AI.parseAdminClaudeReply('我觉得可以这样推广……（没有 JSON）', accounts);
    assert.equal(badJson.plan, null);
    assert.ok(badJson.error.includes('JSON'));

    const noneAction = AI.parseAdminClaudeReply('{"reply":"资料不足","action":{"type":"none"}}', accounts);
    assert.equal(noneAction.plan, null);
    assert.ok(noneAction.error.includes('没有给出派单计划'));

    const unknownOnly = AI.parseAdminClaudeReply(JSON.stringify({
      reply: 'x',
      action: { type: 'create_dispatch', goal: '推广', accountScope: 'selected', accountIds: [777], platforms: ['GitHub'] },
    }), accounts);
    assert.equal(unknownOnly.plan, null);
    assert.ok(unknownOnly.error.length > 0);
  }

  // --- URL normalization ---
  {
    assert.equal(AI.chatCompletionsUrl('https://relay.example/v1'), 'https://relay.example/v1/chat/completions');
    assert.equal(AI.chatCompletionsUrl('https://relay.example'), 'https://relay.example/v1/chat/completions');
    assert.equal(
      AI.chatCompletionsUrl('https://relay.example/v1/chat/completions'),
      'https://relay.example/v1/chat/completions',
    );
    assert.throws(() => AI.chatCompletionsUrl('not a url'));
  }

  // --- Mock OpenAI-compatible integration: plan -> preview rows -> tasks; drafts ---
  {
    const requests = [];
    const server = http.createServer((req, res) => {
      let body = '';
      req.on('data', (chunk) => { body += chunk; });
      req.on('end', () => {
        const payload = JSON.parse(body || '{}');
        requests.push({ url: req.url, auth: req.headers.authorization, payload });
        const userText = payload.messages?.map((m) => m.content).join('\n') || '';
        let content;
        if (userText.includes('子任务（JSON）')) {
          content = JSON.stringify({
            drafts: [
              { accountId: accounts[0].id, platform: 'GitHub', title: '接入指南', content: 'GitHub 草稿' },
              { accountId: accounts[1].id, platform: 'GitHub', title: '实测记录', content: '账号2草稿' },
              { accountId: 999999, platform: 'GitHub', title: '伪造', content: '应被丢弃' },
            ],
          });
        } else if (userText.includes('ping')) {
          content = 'ok';
        } else {
          content = JSON.stringify({
            reply: '已生成计划',
            action: {
              type: 'create_dispatch', goal: '推广 Claude Code 接入', detail: '价格和稳定性',
              accountScope: 'all', platforms: ['GitHub', 'DEV.to', 'Reddit'], generateDrafts: true,
            },
          });
        }
        res.writeHead(200, { 'Content-Type': 'application/json' });
        res.end(JSON.stringify({
          model: payload.model,
          choices: [{ message: { role: 'assistant', content } }],
          usage: { total_tokens: 42 },
        }));
      });
    });
    await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
    try {
      const baseUrl = `http://127.0.0.1:${server.address().port}/v1`;
      const config = { baseUrl, apiKey: 'sk-fake-test-key', model: 'mock-model' };

      const ping = await AI.callChatCompletion({
        ...config,
        messages: [{ role: 'user', content: 'ping' }],
        maxTokens: 8,
      });
      assert.equal(ping.content, 'ok');
      assert.equal(requests[0].auth, 'Bearer sk-fake-test-key');
      assert.equal(requests[0].url, '/v1/chat/completions');

      const context = AI.buildContext(state);
      const chat = await AI.callChatCompletion({
        ...config,
        messages: AI.buildChatMessages({ instruction: '给全部账号派任务，只发 GitHub、DEV.to、Reddit', context, history: [] }),
      });
      const parsed = AI.parseModelPlan(chat.content, accounts);
      assert.ok(parsed.plan, 'mock plan should validate');
      assert.equal(parsed.plan.rows.length, 6, 'preview rows = 2 accounts × 3 platforms');

      const tasks = AI.buildTasksFromPlan({
        plan: parsed.plan,
        accounts,
        batchId: 9,
        allocId,
        buildInstruction: ({ account, platform, goal, angle }) => `${account.name}→${platform.name} ${goal} ${angle}`,
        settings: state.settings,
        source: 'admin-ai',
      });
      assert.equal(tasks.length, 6);
      assert.ok(tasks.every((t) => t.batchId === 9 && t.instruction && t.angle));
      assert.equal(tasks.find((t) => t.platformName === 'GitHub' && t.accountId === accounts[0].id).status, '待确认');

      const draftCall = await AI.callChatCompletion({
        ...config,
        messages: AI.buildDraftMessages({ context, tasks }),
      });
      const drafts = AI.parseDrafts(draftCall.content, tasks);
      assert.equal(drafts.length, 2, 'unknown-account draft dropped');
      assert.ok(drafts[0].draftContent.includes('接入指南'));
    } finally {
      await new Promise((resolve) => server.close(resolve));
    }
  }

  // --- API key never lands in plaintext files ---
  {
    const dir = await fs.mkdtemp(path.join(os.tmpdir(), 'muse-workbench-test-'));
    try {
      const fakeSafeStorage = {
        isEncryptionAvailable: () => true,
        isAsyncEncryptionAvailable: async () => true,
        encryptStringAsync: async (text) => Buffer.from(`enc:${Buffer.from(text).toString('base64')}`),
        decryptStringAsync: async (buffer) => Buffer.from(buffer.toString().slice(4), 'base64').toString(),
      };
      const store = createSecretStore({ userDataDir: dir, safeStorage: fakeSafeStorage });
      const fakeKey = 'sk-fake-plaintext-check-1234567890';
      const status = await store.saveSettings({ baseUrl: 'https://relay.example/v1', model: 'mock', apiKey: fakeKey });
      assert.equal(status.hasKey, true);
      assert.equal(status.keyStorage, 'encrypted');
      assert.ok(!JSON.stringify(status).includes(fakeKey), 'status must not echo key');
      const settingsRaw = await fs.readFile(path.join(dir, 'admin-ai-settings.json'), 'utf8');
      assert.ok(!settingsRaw.includes(fakeKey), 'settings file must not contain plaintext key');
      assert.equal(await store.getApiKey(), fakeKey);

      // Workbench data save path strips secret fields before serialization.
      const stateWithKey = { ...state, adminAi: { apiKey: fakeKey, baseUrl: 'https://relay.example/v1' } };
      const serialized = JSON.stringify(AI.stripSecrets(stateWithKey));
      assert.ok(!serialized.includes(fakeKey), 'workbench-data.json must not contain key');

      // Session-only fallback when OS encryption unavailable.
      const sessionStore = createSecretStore({
        userDataDir: dir,
        safeStorage: { isEncryptionAvailable: () => false },
      });
      const sessionStatus = await sessionStore.saveSettings({ baseUrl: 'https://relay.example/v1', model: 'mock', apiKey: fakeKey });
      assert.equal(sessionStatus.keyStorage, 'session');
      const afterRaw = await fs.readFile(path.join(dir, 'admin-ai-settings.json'), 'utf8');
      assert.ok(!afterRaw.includes(fakeKey));

      const cleared = await store.saveSettings({ baseUrl: 'https://relay.example/v1', model: 'mock', clearKey: true });
      assert.equal(cleared.hasKey, false);
    } finally {
      await fs.rm(dir, { recursive: true, force: true });
    }
  }

  console.log('ADMIN_AI_TEST_OK');
}

main().catch((error) => {
  console.error(error);
  process.exit(1);
});
