'use strict';

const assert = require('node:assert/strict');
const {
  dirtyTrackedFiles,
  decideUpdate,
  depsChanged,
  electronInstallState,
  INSTALL_TIMEOUT_MS,
  buildHeartbeat,
  sendHeartbeat,
  fetchRemoteHead,
  createUpdateChecker,
} = require('../update-checker');

async function main() {
  // Lockfile formatting churn and untracked files never block updates.
  assert.deepEqual(dirtyTrackedFiles(' M package-lock.json\n?? notes.txt\n'), []);
  assert.deepEqual(dirtyTrackedFiles(' M main.js\n'), ['main.js']);
  assert.deepEqual(dirtyTrackedFiles(''), []);

  assert.equal(decideUpdate({ localSha: 'a', remoteSha: 'a', dirtyFiles: [] }), 'up-to-date');
  assert.equal(decideUpdate({ localSha: 'a', remoteSha: 'b', dirtyFiles: [] }), 'update-available');
  assert.equal(decideUpdate({ localSha: 'a', remoteSha: 'b', dirtyFiles: ['main.js'] }), 'blocked-dirty');
  assert.equal(decideUpdate({ localSha: '', remoteSha: 'b', dirtyFiles: [] }), 'unknown');

  assert.equal(depsChanged(['main.js', 'package.json']), true);
  assert.equal(depsChanged(['renderer/app.js']), false);
  assert.equal(depsChanged([]), false);

  const heartbeat = buildHeartbeat({ sha: 'abc1234', version: '0.4.6', machine: 'PC-1', now: new Date('2026-12-17T05:00:00Z') });
  assert.deepEqual(heartbeat, { sha: 'abc1234', version: '0.4.6', machine: 'PC-1', updatedAt: '2026-12-17T05:00:00.000Z' });

  // Heartbeat creates the branch on first use, then PUTs the file.
  const calls = [];
  const fakeFetch = async (url, options = {}) => {
    calls.push({ url, method: options.method || 'GET' });
    if (url.endsWith('/git/ref/heads/heartbeat')) return { ok: false, status: 404, json: async () => ({}) };
    if (url.endsWith('/git/refs')) return { ok: true, status: 201, json: async () => ({}) };
    if (url.includes('/contents/status/heartbeat.json?ref=heartbeat')) return { ok: false, status: 404, json: async () => ({}) };
    if (url.endsWith('/contents/status/heartbeat.json')) return { ok: true, status: 201, json: async () => ({}) };
    return { ok: false, status: 500, json: async () => ({}) };
  };
  assert.deepEqual(await sendHeartbeat({ fetchFn: fakeFetch, token: 'test-token', heartbeat, mainSha: 'abc1234' }), { ok: true, reason: '' });
  assert.deepEqual(calls.map((c) => c.method), ['GET', 'POST', 'GET', 'PUT']);
  assert.deepEqual(await sendHeartbeat({ fetchFn: fakeFetch, token: '', heartbeat, mainSha: 'abc1234' }), { ok: false, reason: 'no-token' });

  // A rejected token falls back to an unauthenticated check (public repo).
  const authCalls = [];
  const flakyAuthFetch = async (url, options = {}) => {
    authCalls.push(Boolean(options.headers?.Authorization));
    if (options.headers?.Authorization) return { ok: false, status: 401, json: async () => ({}), headers: { get: () => '' } };
    return { ok: true, status: 200, json: async () => ({ sha: 'feedface' }), headers: { get: () => 'etag-1' } };
  };
  const remote = await fetchRemoteHead(flakyAuthFetch, { token: 'stale-token' });
  assert.equal(remote.sha, 'feedface');
  assert.deepEqual(authCalls, [true, false]);

  // Checker: clean tree + newer remote -> apply pulls and installs on deps change.
  const gitCalls = [];
  const execFileFn = async (cmd, args) => {
    gitCalls.push([cmd, ...args].join(' '));
    if (args[0] === 'rev-parse') return { stdout: gitCalls.filter((c) => c.includes('pull')).length ? 'newsha\n' : 'oldsha\n' };
    if (args[0] === 'status') return { stdout: ' M package-lock.json\n' };
    if (args[0] === 'diff') return { stdout: 'package.json\nmain.js\n' };
    return { stdout: '' };
  };
  const checker = createUpdateChecker({
    appDir: '/tmp/checkout',
    execFileFn,
    fetchFn: async () => ({ ok: true, json: async () => ({ sha: 'newsha' }) }),
    version: '0.4.6',
    machine: 'PC-1',
  });
  const checked = await checker.check();
  assert.equal(checked.state, 'update-available');
  const applied = await checker.apply();
  assert.equal(applied.ok, true);
  assert.equal(applied.installed, true);
  assert.ok(gitCalls.some((c) => c.includes('pull --ff-only')));
  assert.ok(gitCalls.some((c) => c.startsWith('npm')));

  // Dirty tree blocks apply.
  const dirtyChecker = createUpdateChecker({
    appDir: '/tmp/checkout',
    execFileFn: async (cmd, args) => ({ stdout: args[0] === 'status' ? ' M main.js\n' : 'oldsha\n' }),
    fetchFn: async () => ({ ok: true, json: async () => ({ sha: 'newsha' }) }),
    version: '0.4.6',
    machine: 'PC-1',
  });
  assert.equal((await dirtyChecker.check()).state, 'blocked-dirty');
  assert.equal((await dirtyChecker.apply()).ok, false);

  // ETag conditional requests: second poll sends If-None-Match and a
  // 304 reuses the cached sha (304s do not consume rate limit).
  const etagChecker = createUpdateChecker({
    appDir: '/tmp/checkout',
    execFileFn: async (cmd, args) => ({ stdout: args[0] === 'status' ? '' : 'newsha\n' }),
    fetchFn: async (url, options = {}) => {
      if (options.headers?.['If-None-Match'] === '"etag-1"') {
        return { ok: false, status: 304, headers: { get: () => '"etag-1"' }, json: async () => ({}) };
      }
      return { ok: true, status: 200, headers: { get: () => '"etag-1"' }, json: async () => ({ sha: 'newsha' }) };
    },
    version: '0.4.6',
    machine: 'PC-1',
  });
  assert.equal((await etagChecker.check()).state, 'up-to-date');
  assert.equal((await etagChecker.check()).state, 'up-to-date');

  // Electron install state: a pulled checkout whose installed Electron
  // lags package.json still owes an install.
  assert.equal(electronInstallState({ desiredSpec: '^45.8.1', installedVersion: '45.8.1', packageReadable: true }), 'ok');
  assert.equal(electronInstallState({ desiredSpec: '^45.8.1', installedVersion: '35.7.5', packageReadable: true }), 'mismatch');
  assert.equal(electronInstallState({ desiredSpec: '^45.8.1', installedVersion: '', packageReadable: true }), 'mismatch');
  assert.equal(electronInstallState({ desiredSpec: '^45.8.1', installedVersion: '35.7.5', packageReadable: false }), 'unknown');
  assert.equal(electronInstallState({ desiredSpec: '', installedVersion: '', packageReadable: true }), 'unknown');

  // Install-pending: shas match but Electron is stale -> check reports
  // install-pending and apply installs (with the long install timeout)
  // after renaming the running dist aside.
  let installedElectron = '35.7.5';
  const installCalls = [];
  const renameCalls = [];
  const pendingChecker = createUpdateChecker({
    appDir: '/tmp/checkout',
    execFileFn: async (cmd, args, opts) => {
      installCalls.push({ cmd, args, opts });
      if (String(cmd).startsWith('npm')) {
        installedElectron = '45.8.1';
        return { stdout: '' };
      }
      return { stdout: args[0] === 'status' ? '' : 'samesha\n' };
    },
    fetchFn: async () => ({ ok: true, json: async () => ({ sha: 'samesha' }) }),
    version: '0.4.9',
    machine: 'PC-1',
    readFileFn: async (file) => {
      if (file.endsWith('node_modules/electron/package.json') || file.endsWith('node_modules\\electron\\package.json')) {
        return JSON.stringify({ version: installedElectron });
      }
      if (file.endsWith('package.json')) return JSON.stringify({ devDependencies: { electron: '^45.8.1' } });
      throw new Error('missing');
    },
    renameFn: async (from, to) => { renameCalls.push([from, to]); },
  });
  assert.equal((await pendingChecker.check()).state, 'install-pending');
  const pendingApplied = await pendingChecker.apply();
  assert.equal(pendingApplied.ok, true);
  assert.equal(pendingApplied.installed, true);
  assert.equal(renameCalls.length, 1);
  const npmCall = installCalls.find((c) => String(c.cmd).startsWith('npm'));
  assert.equal(npmCall.opts.timeout, INSTALL_TIMEOUT_MS);
  assert.equal((await pendingChecker.check()).state, 'up-to-date');

  // A failed install reports install-failed instead of throwing, so the
  // next cycle can retry instead of believing it is up to date.
  const failingChecker = createUpdateChecker({
    appDir: '/tmp/checkout',
    execFileFn: async (cmd, args) => {
      if (String(cmd).startsWith('npm')) throw new Error('ETIMEDOUT');
      return { stdout: args[0] === 'status' ? '' : 'samesha\n' };
    },
    fetchFn: async () => ({ ok: true, json: async () => ({ sha: 'samesha' }) }),
    version: '0.4.9',
    machine: 'PC-1',
    readFileFn: async (file) => {
      if (file.includes('node_modules')) return JSON.stringify({ version: '35.7.5' });
      return JSON.stringify({ devDependencies: { electron: '^45.8.1' } });
    },
    renameFn: async () => {},
  });
  const failedApplied = await failingChecker.apply();
  assert.equal(failedApplied.ok, false);
  assert.equal(failedApplied.reason, 'install-failed');
  assert.equal((await failingChecker.check()).state, 'install-pending');

  console.log('UPDATE_CHECKER_TEST_OK');
}

main().catch((error) => {
  console.error(error);
  process.exit(1);
});
