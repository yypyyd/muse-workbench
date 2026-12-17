'use strict';

const assert = require('node:assert/strict');
const http = require('node:http');
const fs = require('node:fs/promises');
const os = require('node:os');
const path = require('node:path');
const Gateway = require('../gateway');
const WS = require('../state');
const { createGatewayStore } = require('../gateway-store');
const { createGatewayManager } = require('../gateway-manager');

let counter = 20000;
const allocId = () => { counter += 1; return counter; };

async function main() {
  // --- Loopback-only address validation ---
  {
    assert.equal(Gateway.normalizeGatewayBaseUrl(''), 'http://127.0.0.1:18081/v1');
    assert.equal(Gateway.normalizeGatewayBaseUrl('http://localhost:18082'), 'http://localhost:18082/v1');
    assert.equal(Gateway.normalizeGatewayBaseUrl('http://127.0.0.1:18081/v1/chat/completions'), 'http://127.0.0.1:18081/v1');
    assert.throws(() => Gateway.normalizeGatewayBaseUrl('https://evil.example/v1'), /loopback/);
    assert.throws(() => Gateway.normalizeGatewayBaseUrl('http://192.168.1.10:18081/v1'), /loopback/);
    assert.throws(() => Gateway.normalizeGatewayBaseUrl('http://user:pass@127.0.0.1:18081/v1'), /用户名/);
    assert.equal(Gateway.gatewayPort('http://127.0.0.1:18083/v1'), 18083);
  }

  // --- Redaction ---
  {
    const line = Gateway.redactSecrets(
      'Authorization: Bearer gw-secret-123456 auth_token=abc123456 cookie=sessionvalue https://x/?auth_token=zzz999',
      ['gw-secret-123456'],
    );
    assert.ok(!line.includes('gw-secret-123456'));
    assert.ok(!line.includes('abc123456'));
    assert.ok(!line.includes('sessionvalue'));
    assert.ok(!line.includes('zzz999'));
  }

  // --- Approval / tool-call classification (never auto-approve) ---
  {
    assert.equal(Gateway.classifyGatewayReply({ content: '文案已准备好' }).kind, 'ok');
    assert.equal(Gateway.classifyGatewayReply({ content: '需要你批准这个权限请求' }).kind, 'needs-human');
    assert.equal(Gateway.classifyGatewayReply({ content: '', toolCalls: ['shell'] }).kind, 'needs-human');
    assert.equal(Gateway.classifyGatewayReply({ content: '' }).kind, 'empty');
  }

  // --- Limiter caps concurrency at 2 ---
  {
    const limiter = Gateway.createLimiter(2);
    let active = 0;
    let peak = 0;
    const job = () => limiter.run(async () => {
      active += 1;
      peak = Math.max(peak, active);
      await new Promise((resolve) => setTimeout(resolve, 30));
      active -= 1;
    });
    await Promise.all([job(), job(), job(), job(), job()]);
    assert.equal(peak, 2);
  }

  // --- Backoff: one retry for transient, none for auth errors ---
  {
    let calls = 0;
    const { result, attempts } = await Gateway.withGatewayBackoff(async () => {
      calls += 1;
      if (calls === 1) {
        const error = new Error('网关返回 503');
        error.status = 503;
        throw error;
      }
      return 'ok';
    }, { sleep: async () => {} });
    assert.equal(result, 'ok');
    assert.equal(attempts, 2);

    let authCalls = 0;
    await assert.rejects(Gateway.withGatewayBackoff(async () => {
      authCalls += 1;
      const error = new Error('网关返回 401');
      error.status = 401;
      throw error;
    }, { sleep: async () => {} }));
    assert.equal(authCalls, 1);
  }

  // --- Mock gateway: health / models / admin plan / task reply / approval ---
  const state = WS.defaultState(allocId);
  state.accounts.push(WS.createAccount(1, '', allocId), WS.createAccount(2, '', allocId));
  const seenAuth = [];
  let chatMode = 'plan';
  const server = http.createServer((req, res) => {
    seenAuth.push(req.headers.authorization || '');
    const send = (code, body) => {
      res.writeHead(code, { 'Content-Type': 'application/json' });
      res.end(JSON.stringify(body));
    };
    if (req.url === '/healthz') return send(200, { ok: true, pool: { conns: 1 } });
    if (req.url === '/v1/models') return send(200, { data: [{ id: 'muse' }] });
    if (req.url === '/v1/chat/completions' && req.method === 'POST') {
      let raw = '';
      req.on('data', (chunk) => { raw += chunk; });
      req.on('end', () => {
        const body = JSON.parse(raw || '{}');
        assert.ok(!body.tools, 'workbench must not offer tools to the gateway');
        if (chatMode === 'plan') {
          return send(200, {
            model: 'muse',
            choices: [{
              message: {
                content: JSON.stringify({
                  reply: '已规划',
                  action: {
                    type: 'create_dispatch', goal: '推广接入', accountScope: 'all',
                    platforms: ['GitHub', 'Reddit', '未知平台'],
                  },
                }),
              },
              finish_reason: 'stop',
            }],
          });
        }
        if (chatMode === 'approval') {
          return send(200, {
            model: 'muse',
            choices: [{ message: { content: '我需要你批准这个权限请求后才能继续。' }, finish_reason: 'stop' }],
          });
        }
        if (chatMode === 'fail') return send(500, { error: { message: 'boom gw-fake-key-123456' } });
        return send(200, {
          model: 'muse',
          choices: [{ message: { content: '文案已准备好，请确认后发布。' }, finish_reason: 'stop' }],
        });
      });
      return undefined;
    }
    return send(404, { error: { message: 'not found' } });
  });
  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
  const port = server.address().port;
  const baseUrl = `http://127.0.0.1:${port}/v1`;
  const apiKey = 'gw-fake-key-123456';
  try {
    const health = await Gateway.gatewayHealth({ baseUrl, apiKey });
    assert.equal(health.ok, true);
    const models = await Gateway.gatewayModels({ baseUrl, apiKey });
    assert.deepEqual(models.models, ['muse']);

    const chat = await Gateway.gatewayChat({
      baseUrl, apiKey, messages: Gateway.buildGatewayDispatchMessages({
        instruction: '给全部账号派任务，只发 GitHub 和 Reddit',
        context: { materials: {}, accounts: [] },
        history: [],
      }),
    });
    const parsed = Gateway.parseGatewayPlan(chat.content, state.accounts);
    assert.ok(parsed.plan);
    assert.equal(parsed.plan.rows.length, 4); // 2 accounts x 2 platforms
    assert.ok(parsed.warnings.some((w) => w.includes('未知平台')));

    chatMode = 'reply';
    const taskChat = await Gateway.gatewayChat({
      baseUrl, apiKey,
      messages: [{ role: 'user', content: Gateway.buildTaskMessage({ accountName: 'Muse 账号 1', platformName: 'GitHub', goal: '推广', angle: '教程', instruction: '写教程' }) }],
    });
    assert.equal(Gateway.classifyGatewayReply(taskChat).kind, 'ok');

    chatMode = 'approval';
    const approvalChat = await Gateway.gatewayChat({ baseUrl, apiKey, messages: [{ role: 'user', content: 'x' }] });
    assert.equal(Gateway.classifyGatewayReply(approvalChat).kind, 'needs-human');

    chatMode = 'fail';
    await assert.rejects(
      Gateway.gatewayChat({ baseUrl, apiKey, messages: [{ role: 'user', content: 'x' }] }),
      (error) => !String(error.message).includes(apiKey),
      'error text must not leak the gateway key',
    );
    assert.ok(seenAuth.every((value) => value === `Bearer ${apiKey}`));
  } finally {
    await new Promise((resolve) => server.close(resolve));
  }

  // --- Gateway store: key encrypted at rest, never in status/state ---
  {
    const dir = await fs.mkdtemp(path.join(os.tmpdir(), 'gateway-store-'));
    const fakeSafeStorage = {
      isEncryptionAvailable: () => true,
      isAsyncEncryptionAvailable: async () => true,
      encryptStringAsync: async (value) => Buffer.from(`enc:${Buffer.from(value).toString('base64')}`),
      decryptStringAsync: async (buffer) => Buffer.from(buffer.toString().replace(/^enc:/, ''), 'base64').toString(),
    };
    const store = createGatewayStore({ userDataDir: dir, safeStorage: fakeSafeStorage });
    const status = await store.saveSettings('admin', { baseUrl: 'http://127.0.0.1:18081/v1', model: 'muse', apiKey: 'gw-store-secret-999' });
    assert.equal(status.hasKey, true);
    assert.ok(!JSON.stringify(status).includes('gw-store-secret-999'));
    const fileText = await fs.readFile(store.settingsFile, 'utf8');
    assert.ok(!fileText.includes('gw-store-secret-999'), 'key must not be plaintext on disk');
    assert.equal(await store.getApiKey('admin'), 'gw-store-secret-999');
    await assert.rejects(store.saveSettings('admin', { baseUrl: 'https://evil.example/v1' }), /loopback/);
    const generated = await store.ensureApiKey(state.accounts[0].id);
    assert.ok(generated.startsWith('gw-'));
    assert.equal(await store.ensureApiKey(state.accounts[0].id), generated);
    await store.clearOwner('admin');
    assert.equal((await store.getStatus('admin')).hasKey, false);
    await fs.rm(dir, { recursive: true, force: true });
  }

  // --- Manager: cookie file meta hides values; script has no secrets ---
  {
    const dir = await fs.mkdtemp(path.join(os.tmpdir(), 'gateway-manager-'));
    const manager = createGatewayManager({
      userDataDir: dir,
      gatewaySourceDir: path.join(__dirname, '..', 'gateway', 'muse-gateway'),
      getApiKey: async () => '',
      ensureApiKey: async () => 'gw-manager-fake',
    });
    assert.equal(manager.sourceReady(), true, 'vendored gateway source must ship');
    const meta = await manager.writeCookieFile('admin', [
      { name: 'session', value: 'FAKE-COOKIE-VALUE-1', domain: '.muse.ai', path: '/', secure: true, httpOnly: true, expirationDate: 1999999999 },
      { name: 'other', value: 'FAKE-COOKIE-VALUE-2', domain: 'muse.ai', path: '/', secure: true, httpOnly: false },
    ]);
    assert.equal(meta.count, 2);
    assert.ok(!JSON.stringify(meta).includes('FAKE-COOKIE-VALUE'), 'meta must not expose cookie values');
    const script = await manager.generateStartScript('admin', { port: 18081 });
    const scriptText = await fs.readFile(script.scriptPath, 'utf8');
    assert.ok(!scriptText.includes('FAKE-COOKIE-VALUE'));
    assert.ok(scriptText.includes('127.0.0.1'));
    assert.ok(scriptText.includes('MUSE_PRESENCE'));
    await manager.deleteCredentials('admin');
    assert.equal((await manager.cookieMeta('admin')).exists, false);
    await fs.rm(dir, { recursive: true, force: true });
  }

  console.log('GATEWAY_TEST_OK');
}

main().catch((error) => {
  console.error(error);
  process.exit(1);
});
