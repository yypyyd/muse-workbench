'use strict';

/**
 * Local gateway sidecar management (main process / Node only).
 *
 * The vendored muse-gateway Python source ships in resources/gateway.
 * Windows Python cannot be cross-packaged from the Linux build VM, so the
 * workbench manages the sidecar with the user's own Python 3.11+:
 * detect Python -> create a venv under userData -> pip install the pinned
 * requirements (only after explicit user confirmation) -> spawn one
 * sidecar per owner on its own loopback port with its own state dir,
 * cookie file and random local key.
 *
 * Hardening applied at spawn time:
 * - binds 127.0.0.1 only, mandatory API key passed via environment
 * - MUSE_PRESENCE=0 (no read-only file commands for account chats)
 * - MUSE_MEDIA_PROXY=0 (no media fetching), MUSE_PREWARM=0
 * - MUSE_MAX_CONNS=2, MUSE_AGENT_DISCIPLINE=0
 * - stdout/stderr captured into a redacted, capped in-memory log
 *
 * Cookie files live in userData/gateway/<owner>/cookies-muse.txt and are
 * only ever described to the renderer by domain/count/mtime, never values.
 */

const fs = require('node:fs/promises');
const fsSync = require('node:fs');
const path = require('node:path');
const { spawn, execFile } = require('node:child_process');
const Gateway = require('./gateway');
const { ownerKey } = require('./gateway-store');

const MAX_LOG_LINES = 200;

function createGatewayManager({ userDataDir, gatewaySourceDir, getApiKey, ensureApiKey }) {
  const rootDir = path.join(userDataDir, 'gateway');
  const runtimeDir = path.join(rootDir, 'runtime');
  const venvDir = path.join(runtimeDir, '.venv');
  const processes = new Map(); // ownerKey -> { child, port, startedAt, logs: [] }

  function ownerDir(owner) {
    return path.join(rootDir, ownerKey(owner));
  }
  function cookieFile(owner) {
    return path.join(ownerDir(owner), 'cookies-muse.txt');
  }
  function stateDir(owner) {
    return path.join(ownerDir(owner), 'state');
  }
  function venvPython() {
    return process.platform === 'win32'
      ? path.join(venvDir, 'Scripts', 'python.exe')
      : path.join(venvDir, 'bin', 'python');
  }
  function sourceReady() {
    return fsSync.existsSync(path.join(gatewaySourceDir, 'server.py'));
  }
  function venvReady() {
    return fsSync.existsSync(venvPython());
  }

  function runCapture(command, args, { timeoutMs = 15000, env } = {}) {
    return new Promise((resolve) => {
      execFile(command, args, { timeout: timeoutMs, windowsHide: true, env: env || process.env }, (error, stdout, stderr) => {
        resolve({
          ok: !error,
          code: error?.code ?? 0,
          stdout: String(stdout || ''),
          stderr: String(stderr || ''),
        });
      });
    });
  }

  /** Find a Python 3.11+ interpreter. Returns { command, args, version } | null. */
  async function detectPython() {
    const candidates = process.platform === 'win32'
      ? [['py', ['-3']], ['python', []], ['python3', []]]
      : [['python3', []], ['python', []]];
    for (const [command, prefix] of candidates) {
      const result = await runCapture(command, [...prefix, '--version']);
      const match = `${result.stdout} ${result.stderr}`.match(/Python\s+(\d+)\.(\d+)(?:\.(\d+))?/);
      if (result.ok && match) {
        const major = Number(match[1]);
        const minor = Number(match[2]);
        if (major > 3 || (major === 3 && minor >= 11)) {
          return { command, args: prefix, version: `${major}.${minor}.${match[3] || 0}` };
        }
      }
    }
    return null;
  }

  function pushLog(owner, line, knownSecrets = []) {
    const entry = processes.get(ownerKey(owner));
    if (!entry) return;
    const clean = Gateway.redactSecrets(String(line).trimEnd(), knownSecrets).slice(0, 500);
    if (!clean) return;
    entry.logs.push(clean);
    if (entry.logs.length > MAX_LOG_LINES) entry.logs.splice(0, entry.logs.length - MAX_LOG_LINES);
  }

  async function cookieMeta(owner) {
    const file = cookieFile(owner);
    try {
      const stat = await fs.stat(file);
      const content = await fs.readFile(file, 'utf8');
      const domainCounts = {};
      let count = 0;
      for (const rawLine of content.split(/\r?\n/)) {
        const line = rawLine.startsWith('#HttpOnly_') ? rawLine.slice('#HttpOnly_'.length) : rawLine;
        if (!line.trim() || line.startsWith('#')) continue;
        const parts = line.split('\t');
        if (parts.length >= 7) {
          count += 1;
          const domain = parts[0].replace(/^\./, '').toLowerCase();
          domainCounts[domain] = (domainCounts[domain] || 0) + 1;
        }
      }
      return { exists: true, count, domainCounts, updatedAt: stat.mtime.toISOString() };
    } catch {
      return { exists: false, count: 0, domainCounts: {}, updatedAt: '' };
    }
  }

  /** Write a Netscape cookie file for one owner. Values never leave main. */
  async function writeCookieFile(owner, cookies) {
    const dir = ownerDir(owner);
    await fs.mkdir(dir, { recursive: true });
    const lines = ['# Netscape HTTP Cookie File', '# Written by Muse Workbench for the local gateway sidecar. Treat as a full account credential.'];
    for (const cookie of cookies) {
      const domain = String(cookie.domain || '').toLowerCase();
      const includeSub = domain.startsWith('.') ? 'TRUE' : 'FALSE';
      const expires = Number(cookie.expirationDate) > 0 ? Math.floor(Number(cookie.expirationDate)) : 0;
      const prefix = cookie.httpOnly ? '#HttpOnly_' : '';
      lines.push([
        `${prefix}${domain}`,
        includeSub,
        cookie.path || '/',
        cookie.secure ? 'TRUE' : 'FALSE',
        String(expires),
        cookie.name,
        cookie.value,
      ].join('\t'));
    }
    const file = cookieFile(owner);
    const tmp = `${file}.tmp`;
    await fs.writeFile(tmp, `${lines.join('\n')}\n`, { encoding: 'utf8', mode: 0o600 });
    await fs.rename(tmp, file);
    try { await fs.chmod(file, 0o600); } catch { /* Windows ACLs differ */ }
    return cookieMeta(owner);
  }

  async function deleteCredentials(owner) {
    await stop(owner);
    const dir = ownerDir(owner);
    await fs.rm(cookieFile(owner), { force: true }).catch(() => {});
    await fs.rm(stateDir(owner), { recursive: true, force: true }).catch(() => {});
    await fs.rm(path.join(dir, 'media'), { recursive: true, force: true }).catch(() => {});
    return cookieMeta(owner);
  }

  /**
   * Create the venv and install gateway dependencies. Downloads from PyPI;
   * call only after the user explicitly confirms the install step.
   */
  async function installRuntime(onLog) {
    if (!sourceReady()) throw new Error('网关源码缺失（resources/gateway），请重新安装工作台');
    const python = await detectPython();
    if (!python) {
      throw new Error('未检测到 Python 3.11+。请先从 python.org 安装 Python（勾选 Add to PATH），或使用生成的启动脚本手动运行网关。');
    }
    await fs.mkdir(runtimeDir, { recursive: true });
    if (!venvReady()) {
      onLog?.(`使用 Python ${python.version} 创建虚拟环境…`);
      const created = await runCapture(python.command, [...python.args, '-m', 'venv', venvDir], { timeoutMs: 180000 });
      if (!created.ok) throw new Error(`创建虚拟环境失败：${Gateway.redactSecrets(created.stderr).slice(0, 300)}`);
    }
    onLog?.('安装网关依赖（fastapi / uvicorn / cryptography / websockets / requests，来自 PyPI）…');
    const installed = await runCapture(venvPython(), [
      '-m', 'pip', 'install', '--disable-pip-version-check',
      '-r', path.join(gatewaySourceDir, 'requirements.txt'),
    ], { timeoutMs: 600000 });
    if (!installed.ok) {
      throw new Error(`依赖安装失败：${Gateway.redactSecrets(installed.stderr || installed.stdout).slice(0, 400)}`);
    }
    onLog?.('网关运行环境就绪。');
    return { ok: true, pythonVersion: python.version };
  }

  function sidecarEnv(owner, apiKey) {
    return {
      ...process.env,
      PYTHONUNBUFFERED: '1',
      MUSE_API_KEY: apiKey,
      MUSE_COOKIES: cookieFile(owner),
      MUSE_STATE_DIR: stateDir(owner),
      MUSE_MEDIA_CACHE_DIR: path.join(ownerDir(owner), 'media'),
      MUSE_PRESENCE: '0',
      MUSE_MEDIA_PROXY: '0',
      MUSE_PREWARM: '0',
      MUSE_MAX_CONNS: '2',
      MUSE_AGENT_DISCIPLINE: '0',
      MUSE_SESSION: 'auto',
    };
  }

  async function start(owner, { port } = {}) {
    const key = ownerKey(owner);
    const existing = processes.get(key);
    if (existing && !existing.child.killed && existing.child.exitCode === null) {
      return { ok: true, alreadyRunning: true, port: existing.port, pid: existing.child.pid };
    }
    if (!sourceReady()) throw new Error('网关源码缺失（resources/gateway），请重新安装工作台');
    if (!venvReady()) throw new Error('网关运行环境未安装：先点「安装网关运行环境」（需要 Python 3.11+，会从 PyPI 下载依赖）');
    const meta = await cookieMeta(owner);
    if (!meta.exists || !meta.count) {
      throw new Error('该账号还没有网关 Cookie：先从嵌入分区导出，或选择本地 Cookie 文件。Cookie 等于完整账号凭证，只存本机。');
    }
    const listenPort = Math.max(1024, Math.min(65535, Number(port) || Gateway.DEFAULT_ADMIN_PORT));
    const apiKey = await ensureApiKey(owner);
    await fs.mkdir(stateDir(owner), { recursive: true });
    const child = spawn(venvPython(), [
      path.join(gatewaySourceDir, 'server.py'),
      '--host', '127.0.0.1',
      '--port', String(listenPort),
      '--cookies', cookieFile(owner),
    ], {
      cwd: ownerDir(owner),
      env: sidecarEnv(owner, apiKey),
      windowsHide: true,
      stdio: ['ignore', 'pipe', 'pipe'],
    });
    const entry = { child, port: listenPort, startedAt: new Date().toISOString(), logs: [] };
    processes.set(key, entry);
    const onData = (chunk) => {
      for (const line of String(chunk).split(/\r?\n/)) pushLog(owner, line, [apiKey]);
    };
    child.stdout.on('data', onData);
    child.stderr.on('data', onData);
    child.on('exit', (code) => {
      pushLog(owner, `[workbench] 网关进程已退出（code=${code}）`, [apiKey]);
    });
    child.on('error', (error) => {
      pushLog(owner, `[workbench] 网关进程启动失败：${error.message}`, [apiKey]);
    });
    // Give it a moment to bind / fail fast (e.g. port in use, bad cookies).
    await new Promise((resolve) => setTimeout(resolve, 1200));
    if (child.exitCode !== null) {
      const tail = entry.logs.slice(-5).join('；');
      processes.delete(key);
      throw new Error(`网关启动失败${tail ? `：${tail}` : ''}`);
    }
    return { ok: true, port: listenPort, pid: child.pid };
  }

  async function stop(owner) {
    const key = ownerKey(owner);
    const entry = processes.get(key);
    if (!entry) return { ok: true, wasRunning: false };
    processes.delete(key);
    const { child } = entry;
    if (child.exitCode === null && !child.killed) {
      child.kill();
      await Promise.race([
        new Promise((resolve) => child.once('exit', resolve)),
        new Promise((resolve) => setTimeout(resolve, 3000)),
      ]);
      if (child.exitCode === null) {
        try { child.kill('SIGKILL'); } catch { /* already gone */ }
      }
    }
    return { ok: true, wasRunning: true };
  }

  async function stopAll() {
    await Promise.all([...processes.keys()].map((key) => stop(key.replace(/^account-/, ''))));
  }

  function status(owner) {
    const entry = processes.get(ownerKey(owner));
    const running = Boolean(entry && entry.child.exitCode === null && !entry.child.killed);
    return {
      running,
      port: running ? entry.port : null,
      pid: running ? entry.child.pid : null,
      startedAt: running ? entry.startedAt : '',
      logs: entry ? entry.logs.slice(-60) : [],
    };
  }

  /**
   * Generate a manual start script (wizard fallback when Python/venv is
   * unavailable in-app). The script contains no cookie values; the key is
   * read from an environment variable the user sets, never written out.
   */
  async function generateStartScript(owner, { port } = {}) {
    const dir = ownerDir(owner);
    await fs.mkdir(dir, { recursive: true });
    const listenPort = Math.max(1024, Math.min(65535, Number(port) || Gateway.DEFAULT_ADMIN_PORT));
    const isWin = process.platform === 'win32';
    const scriptPath = path.join(dir, isWin ? 'start-gateway.cmd' : 'start-gateway.sh');
    const python = venvReady() ? venvPython() : (isWin ? 'py -3' : 'python3');
    const lines = isWin
      ? [
        '@echo off',
        'rem Muse Workbench local gateway (unofficial, experimental). Loopback only.',
        'rem Set MUSE_API_KEY to the gateway key saved in the workbench before running,',
        'rem or let the gateway generate one into its state dir on first boot.',
        `set MUSE_COOKIES=${cookieFile(owner)}`,
        `set MUSE_STATE_DIR=${stateDir(owner)}`,
        'set MUSE_PRESENCE=0',
        'set MUSE_MEDIA_PROXY=0',
        'set MUSE_PREWARM=0',
        'set MUSE_MAX_CONNS=2',
        'set MUSE_AGENT_DISCIPLINE=0',
        `"${python}" "${path.join(gatewaySourceDir, 'server.py')}" --host 127.0.0.1 --port ${listenPort} --cookies "%MUSE_COOKIES%"`,
        'pause',
      ]
      : [
        '#!/bin/sh',
        '# Muse Workbench local gateway (unofficial, experimental). Loopback only.',
        `export MUSE_COOKIES="${cookieFile(owner)}"`,
        `export MUSE_STATE_DIR="${stateDir(owner)}"`,
        'export MUSE_PRESENCE=0 MUSE_MEDIA_PROXY=0 MUSE_PREWARM=0 MUSE_MAX_CONNS=2 MUSE_AGENT_DISCIPLINE=0',
        `exec "${python}" "${path.join(gatewaySourceDir, 'server.py')}" --host 127.0.0.1 --port ${listenPort} --cookies "$MUSE_COOKIES"`,
      ];
    await fs.writeFile(scriptPath, `${lines.join(isWin ? '\r\n' : '\n')}\n`, 'utf8');
    return { ok: true, scriptPath };
  }

  return {
    rootDir,
    ownerDir,
    cookieFile,
    sourceReady,
    venvReady,
    detectPython,
    cookieMeta,
    writeCookieFile,
    deleteCredentials,
    installRuntime,
    start,
    stop,
    stopAll,
    status,
    generateStartScript,
  };
}

module.exports = { createGatewayManager };
