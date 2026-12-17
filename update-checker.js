'use strict';

/**
 * Source-run auto-update loop (main process / Node only).
 *
 * The workbench polls the public GitHub repo for a newer main commit,
 * fast-forwards the local checkout when the tree is clean, reinstalls
 * dependencies when they changed, and (optionally) writes a heartbeat
 * file to a dedicated `heartbeat` branch so the maintainer can confirm
 * the local copy actually updated. The heartbeat token is a fine-grained
 * PAT limited to this repo's Contents; it is only ever sent to
 * api.github.com in an Authorization header and never logged.
 */

const REPO = 'yypyyd/muse-workbench';
const API_BASE = `https://api.github.com/repos/${REPO}`;
const HEARTBEAT_BRANCH = 'heartbeat';
const HEARTBEAT_PATH = 'status/heartbeat.json';
const CHECK_INTERVAL_MS = 30 * 1000;
// A first-time Electron major upgrade downloads ~150 MB; the generic
// 3-minute command timeout killed installs mid-flight and left the
// checkout pulled but not installed. Installs get their own budget.
const INSTALL_TIMEOUT_MS = 15 * 60 * 1000;
const INSTALL_RETRY_DELAY_MS = 5 * 60 * 1000;

function shortSha(sha) {
  return String(sha || '').slice(0, 7);
}

/** Porcelain lines that count as real local edits. Lockfile churn from
 * `npm install` reformatting is not an edit worth blocking updates for. */
function dirtyTrackedFiles(porcelain) {
  return String(porcelain || '')
    .split(/\r?\n/)
    .map((line) => line.trimEnd())
    .filter((line) => line.trim())
    .filter((line) => !line.trimStart().startsWith('??'))
    // Strip the two-column porcelain status code (leading space may
    // already be trimmed by callers, so match it loosely).
    .map((line) => line.replace(/^\s*[MADRCU?!]{1,2}\s+/, '').trim())
    .filter((file) => file && file !== 'package-lock.json');
}

function decideUpdate({ localSha, remoteSha, dirtyFiles }) {
  if (!localSha || !remoteSha) return 'unknown';
  if (localSha === remoteSha) return 'up-to-date';
  if (Array.isArray(dirtyFiles) && dirtyFiles.length > 0) return 'blocked-dirty';
  return 'update-available';
}

function depsChanged(changedFiles) {
  return (changedFiles || []).some((file) => file === 'package.json' || file === 'package-lock.json');
}

/** Base x.y.z version named by a semver range like ^45.8.1, or ''. */
function baseVersion(spec) {
  const match = String(spec || '').match(/(\d+)\.(\d+)\.(\d+)/);
  return match ? `${match[1]}.${match[2]}.${match[3]}` : '';
}

/**
 * Whether the installed Electron matches the version package.json asks
 * for. 'mismatch' means an install is still owed even when the git
 * checkout is already at the remote head (e.g. a previous install was
 * killed by a timeout or a locked binary). 'unknown' (no readable
 * package.json / no electron dependency) never blocks anything.
 */
function electronInstallState({ desiredSpec = '', installedVersion = '', packageReadable = false } = {}) {
  if (!packageReadable) return 'unknown';
  const desired = baseVersion(desiredSpec);
  if (!desired) return 'unknown';
  if (!installedVersion) return 'mismatch';
  return baseVersion(installedVersion) === desired ? 'ok' : 'mismatch';
}

function buildHeartbeat({ sha, version, machine, now }) {
  return {
    sha: String(sha || ''),
    version: String(version || ''),
    machine: String(machine || '').slice(0, 64),
    updatedAt: (now instanceof Date ? now : new Date()).toISOString(),
  };
}

/**
 * Fetch the remote main head. Uses ETag conditional requests (304s do
 * not count against GitHub's rate limit) and the heartbeat token when
 * available (5000 req/hour authenticated vs 60 unauthenticated), so a
 * 60-second poll stays comfortably within limits.
 */
async function fetchRemoteHead(fetchFn, { token = '', etag = '', lastSha = '' } = {}) {
  const headers = { Accept: 'application/vnd.github+json', 'User-Agent': 'muse-workbench-update-check' };
  if (token) headers.Authorization = `Bearer ${token}`;
  if (etag) headers['If-None-Match'] = etag;
  let response = await fetchFn(`${API_BASE}/commits/main`, { headers });
  if (response && response.status === 304) return { sha: lastSha, etag, notModified: true };
  if (response && (response.status === 401 || response.status === 403) && token) {
    // A stale or unreadable token must not wedge updates on a public
    // repo: retry once without credentials.
    const retryHeaders = { Accept: 'application/vnd.github+json', 'User-Agent': 'muse-workbench-update-check' };
    if (etag) retryHeaders['If-None-Match'] = etag;
    response = await fetchFn(`${API_BASE}/commits/main`, { headers: retryHeaders });
    if (response && response.status === 304) return { sha: lastSha, etag, notModified: true };
  }
  if (!response || !response.ok) throw new Error(`remote head check failed: ${response ? response.status : 'no response'}`);
  const data = await response.json();
  let nextEtag = etag;
  try {
    nextEtag = response.headers?.get?.('etag') || etag;
  } catch { /* headers unavailable in tests */ }
  return { sha: String(data?.sha || ''), etag: nextEtag, notModified: false };
}

async function githubApi(fetchFn, token, method, urlPath, body) {
  const response = await fetchFn(`${API_BASE}${urlPath}`, {
    method,
    headers: {
      Accept: 'application/vnd.github+json',
      'User-Agent': 'muse-workbench-heartbeat',
      Authorization: `Bearer ${token}`,
      ...(body ? { 'Content-Type': 'application/json' } : {}),
    },
    ...(body ? { body: JSON.stringify(body) } : {}),
  });
  return response;
}

/** Write status/heartbeat.json on the heartbeat branch (created on first
 * use). Returns true on success; failures are reported as false, never
 * thrown with token material attached. */
async function sendHeartbeat({ fetchFn, token, heartbeat, mainSha }) {
  if (!token) return { ok: false, reason: 'no-token' };
  try {
    let ref = await githubApi(fetchFn, token, 'GET', `/git/ref/heads/${HEARTBEAT_BRANCH}`);
    if (ref.status === 404) {
      if (!mainSha) return false;
      ref = await githubApi(fetchFn, token, 'POST', '/git/refs', {
        ref: `refs/heads/${HEARTBEAT_BRANCH}`,
        sha: mainSha,
      });
      if (!ref.ok) return { ok: false, reason: `ref-create-${ref.status}` };
    } else if (!ref.ok) {
      return { ok: false, reason: `ref-${ref.status}` };
    }
    let existingSha = '';
    const existing = await githubApi(fetchFn, token, 'GET', `/contents/${HEARTBEAT_PATH}?ref=${HEARTBEAT_BRANCH}`);
    if (existing.ok) {
      const data = await existing.json();
      existingSha = String(data?.sha || '');
    }
    const content = Buffer.from(`${JSON.stringify(heartbeat, null, 2)}\n`, 'utf8').toString('base64');
    const putBody = (sha) => ({
      message: `heartbeat: ${shortSha(heartbeat.sha)} v${heartbeat.version}`,
      content,
      branch: HEARTBEAT_BRANCH,
      ...(sha ? { sha } : {}),
    });
    let put = await githubApi(fetchFn, token, 'PUT', `/contents/${HEARTBEAT_PATH}`, putBody(existingSha));
    if (!put.ok && (put.status === 409 || put.status === 422)) {
      // Someone (or an overlapping cycle) wrote first: refresh the blob
      // sha and retry once instead of failing until the next cycle.
      const fresh = await githubApi(fetchFn, token, 'GET', `/contents/${HEARTBEAT_PATH}?ref=${HEARTBEAT_BRANCH}`);
      const freshSha = fresh.ok ? String((await fresh.json())?.sha || '') : '';
      put = await githubApi(fetchFn, token, 'PUT', `/contents/${HEARTBEAT_PATH}`, putBody(freshSha));
    }
    return put.ok ? { ok: true, reason: '' } : { ok: false, reason: `put-${put.status}` };
  } catch {
    return { ok: false, reason: 'network' };
  }
}

/**
 * Create the checker bound to a checkout directory. execFileFn runs a
 * command and resolves { stdout }; fetchFn is fetch-compatible.
 */
function createUpdateChecker({ appDir, execFileFn, fetchFn, version, machine, readFileFn, renameFn, readdirFn, rmFn }) {
  const fsPromises = require('node:fs/promises');
  const path = require('node:path');
  const readFile = readFileFn || ((file) => fsPromises.readFile(file, 'utf8'));
  const rename = renameFn || ((from, to) => fsPromises.rename(from, to));
  const readdir = readdirFn || ((dir) => fsPromises.readdir(dir));
  const rm = rmFn || ((target) => fsPromises.rm(target, { recursive: true, force: true }));

  async function getElectronState() {
    let pkg = null;
    try {
      pkg = JSON.parse(await readFile(path.join(appDir, 'package.json')));
    } catch {
      return 'unknown';
    }
    const desiredSpec = pkg?.devDependencies?.electron || pkg?.dependencies?.electron || '';
    let installedVersion = '';
    try {
      const installed = JSON.parse(await readFile(path.join(appDir, 'node_modules', 'electron', 'package.json')));
      installedVersion = String(installed?.version || '');
    } catch { /* not installed yet */ }
    return electronInstallState({ desiredSpec, installedVersion, packageReadable: true });
  }

  /** Remove electron dist directories renamed aside by earlier installs. */
  async function cleanupOldElectronDists() {
    const electronDir = path.join(appDir, 'node_modules', 'electron');
    let entries = [];
    try {
      entries = await readdir(electronDir);
    } catch {
      return;
    }
    for (const entry of entries) {
      if (String(entry).startsWith('dist.old-')) {
        await rm(path.join(electronDir, entry)).catch(() => {});
      }
    }
  }
  async function git(args) {
    const { stdout } = await execFileFn('git', args, { cwd: appDir });
    return String(stdout || '').trim();
  }

  async function getLocalHead() {
    try {
      return await git(['rev-parse', 'HEAD']);
    } catch {
      return '';
    }
  }

  async function getDirtyFiles() {
    try {
      return dirtyTrackedFiles(await git(['status', '--porcelain']));
    } catch {
      return ['<git status failed>'];
    }
  }

  const remoteCache = { etag: '', sha: '' };

  async function check(token = '') {
    const localSha = await getLocalHead();
    if (!localSha) return { state: 'not-a-git-checkout', localSha: '', remoteSha: '' };
    let remoteSha = '';
    try {
      const remote = await fetchRemoteHead(fetchFn, { token, etag: remoteCache.etag, lastSha: remoteCache.sha });
      remoteSha = remote.sha;
      remoteCache.etag = remote.etag;
      remoteCache.sha = remote.sha;
    } catch {
      return { state: 'check-failed', localSha, remoteSha: '' };
    }
    const dirtyFiles = await getDirtyFiles();
    let state = decideUpdate({ localSha, remoteSha, dirtyFiles });
    // A pulled-but-not-installed checkout (install killed earlier)
    // still owes an install even though the shas match.
    if (state === 'up-to-date' && (await getElectronState()) === 'mismatch') {
      state = 'install-pending';
    }
    return {
      state,
      localSha,
      remoteSha,
      dirtyFiles,
    };
  }

  /** Fast-forward pull + dependency reinstall when needed. Callers must
   * have checked decideUpdate first; this re-verifies cleanliness. */
  async function apply() {
    const dirtyFiles = await getDirtyFiles();
    if (dirtyFiles.length > 0) return { ok: false, reason: 'blocked-dirty', dirtyFiles };
    const before = await getLocalHead();
    // Discard lockfile formatting churn so the fast-forward never conflicts.
    await git(['checkout', '--', 'package-lock.json']).catch(() => {});
    try {
      await git(['fetch', 'origin', 'main']);
      await git(['pull', '--ff-only', 'origin', 'main']);
    } catch (error) {
      return { ok: false, reason: 'pull-failed', before, after: before, error: String(error?.message || error).slice(0, 200) };
    }
    const after = await getLocalHead();
    let changed = [];
    if (before && after && before !== after) {
      changed = (await git(['diff', '--name-only', before, after])).split(/\r?\n/).filter(Boolean);
    }
    const electronState = await getElectronState();
    let installed = false;
    if (depsChanged(changed) || electronState === 'mismatch') {
      if (electronState === 'mismatch') {
        // The running Electron binary lives in node_modules/electron/dist
        // and Windows will not let npm overwrite it in place. Renaming
        // the directory is allowed for a running executable, so move it
        // aside and let the install extract a fresh dist. The renamed
        // copy is cleaned up on the next start.
        const distDir = path.join(appDir, 'node_modules', 'electron', 'dist');
        await rename(distDir, `${distDir}.old-${Date.now()}`).catch(() => {});
      }
      const npm = process.platform === 'win32' ? 'npm.cmd' : 'npm';
      try {
        await execFileFn(npm, ['install', '--no-audit', '--no-fund'], {
          cwd: appDir,
          shell: process.platform === 'win32',
          timeout: INSTALL_TIMEOUT_MS,
          maxBuffer: 16 * 1024 * 1024,
        });
      } catch (error) {
        return { ok: false, reason: 'install-failed', before, after, changed, error: String(error?.message || error).slice(0, 200) };
      }
      installed = true;
      if ((await getElectronState()) === 'mismatch') {
        return { ok: false, reason: 'install-failed', before, after, changed, error: 'electron version still mismatched after install' };
      }
    }
    return { ok: true, before, after, changed, installed };
  }

  async function heartbeat(token) {
    const sha = await getLocalHead();
    if (!sha) return false;
    return sendHeartbeat({
      fetchFn,
      token,
      mainSha: sha,
      heartbeat: buildHeartbeat({ sha, version, machine }),
    });
  }

  return { check, apply, heartbeat, getLocalHead, getElectronState, cleanupOldElectronDists };
}

const updateCheckerApi = {
  REPO,
  HEARTBEAT_BRANCH,
  HEARTBEAT_PATH,
  CHECK_INTERVAL_MS,
  INSTALL_TIMEOUT_MS,
  INSTALL_RETRY_DELAY_MS,
  shortSha,
  dirtyTrackedFiles,
  decideUpdate,
  depsChanged,
  baseVersion,
  electronInstallState,
  buildHeartbeat,
  fetchRemoteHead,
  sendHeartbeat,
  createUpdateChecker,
};

if (typeof module !== 'undefined' && module.exports) {
  module.exports = updateCheckerApi;
}
