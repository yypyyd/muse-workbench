'use strict';

// IIFE: also loaded as a classic <script> in the renderer if needed.
(() => {

/**
 * Unofficial gateway-protocol route (experimental, opt-in per account).
 *
 * The gateway is a LOCAL sidecar (vendored muse-gateway) that exposes a
 * logged-in muse.ai session as an OpenAI-compatible API on loopback.
 * This module is the workbench-side client + pure helpers:
 * - loopback-only address validation (credentials never go to a remote host)
 * - health / models / chat calls with a mandatory local API key
 * - Admin dispatch plan parsing (same validation as API/bridge modes)
 * - queue-task message building and approval/failure classification
 * - a small concurrency limiter with one backed-off retry
 *
 * It never approves Muse permission requests, never publishes to
 * platforms, and never tries to bypass captchas, risk controls or quotas.
 */

const AdminAI = typeof module !== 'undefined' && module.exports
  ? require('./admin-ai')
  : window.AdminAI;

const DEFAULT_ADMIN_PORT = 18081;
const MAX_CONCURRENT_SENDS = 2;
const RISK_WARNING = [
  '非官方网关协议是实验功能：它用你已登录的 muse.ai 会话 Cookie，通过非官方协议把该账号变成一个本地 API。',
  '风险：协议随时可能失效；使用方式可能与服务条款冲突，可能影响账号（限流、验证、封禁）；Cookie 文件等于该账号的完整访问权，泄露等于账号被盗。',
  '只用你本人的账号，先用非主账号测试。不要把 Cookie 或网关 Key 发给任何人或粘贴到聊天里。',
  '确认后才为该账号启用；可随时关闭并删除网关凭证。',
].join('\n');

function cleanText(value, maxLength) {
  return String(value ?? '').trim().slice(0, maxLength);
}

/** Only loopback gateway addresses are allowed, ever. */
function normalizeGatewayBaseUrl(value, defaultPort = DEFAULT_ADMIN_PORT) {
  const text = String(value ?? '').trim().replace(/\/+$/, '');
  const candidate = text || `http://127.0.0.1:${defaultPort}/v1`;
  let url;
  try {
    url = new URL(candidate);
  } catch {
    throw new Error('网关地址格式不正确，例如 http://127.0.0.1:18081/v1');
  }
  if (url.protocol !== 'http:' && url.protocol !== 'https:') {
    throw new Error('网关地址只支持 http/https');
  }
  const host = url.hostname.toLowerCase().replace(/^\[|\]$/g, '');
  if (!['127.0.0.1', 'localhost', '::1'].includes(host)) {
    throw new Error('网关地址只允许本机 loopback（127.0.0.1 / localhost / ::1），拒绝把凭证发到远程地址');
  }
  if (url.username || url.password) {
    throw new Error('网关地址不能包含用户名/密码');
  }
  let pathname = url.pathname.replace(/\/+$/, '');
  if (/\/chat\/completions$/i.test(pathname)) pathname = pathname.replace(/\/chat\/completions$/i, '');
  if (!/\/v1$/i.test(pathname)) pathname = `${pathname}/v1`;
  return `${url.protocol}//${url.host}${pathname}`;
}

function gatewayOrigin(baseUrl) {
  const url = new URL(normalizeGatewayBaseUrl(baseUrl));
  return `${url.protocol}//${url.host}`;
}

function gatewayPort(baseUrl, fallback = DEFAULT_ADMIN_PORT) {
  try {
    const url = new URL(normalizeGatewayBaseUrl(baseUrl, fallback));
    return Number(url.port) || fallback;
  } catch {
    return fallback;
  }
}

/** Redact anything credential-shaped from log lines / error text. */
function redactSecrets(text, knownSecrets = []) {
  let out = String(text ?? '');
  for (const secret of knownSecrets) {
    if (secret && String(secret).length >= 6) out = out.split(String(secret)).join('[已脱敏]');
  }
  return out
    .replace(/(authorization\s*[:=]\s*bearer\s+)[^\s"']+/gi, '$1[已脱敏]')
    .replace(/((?:api[-_]?key|x-api-key|auth_token|notary_token|cookie|session[_-]?token)\s*[:=]\s*)[^\s"',;]+/gi, '$1[已脱敏]')
    .replace(/([?&](?:auth_token|notary_token|key|token)=)[^&\s"']+/gi, '$1[已脱敏]');
}

async function gatewayFetch({ baseUrl, apiKey, path: requestPath, method = 'GET', body, fetchImpl, timeoutMs = 30000 }) {
  const base = normalizeGatewayBaseUrl(baseUrl);
  const url = requestPath.startsWith('/v1/')
    ? `${gatewayOrigin(base)}${requestPath}`
    : `${gatewayOrigin(base)}${requestPath}`;
  const doFetch = fetchImpl || globalThis.fetch;
  if (typeof doFetch !== 'function') throw new Error('当前运行环境不支持 fetch');
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  let response;
  try {
    response = await doFetch(url, {
      method,
      headers: {
        ...(body ? { 'Content-Type': 'application/json' } : {}),
        ...(apiKey ? { Authorization: `Bearer ${apiKey}` } : {}),
      },
      ...(body ? { body: JSON.stringify(body) } : {}),
      signal: controller.signal,
    });
  } catch (error) {
    if (error?.name === 'AbortError') throw new Error('网关请求超时：该账号的 Muse 可能正在忙或网关未启动');
    throw new Error(`无法连接本地网关（${gatewayOrigin(base)}）：${cleanText(error?.message, 160) || '连接失败'}。请先启动该账号的网关。`);
  } finally {
    clearTimeout(timer);
  }
  const text = await response.text();
  let data = null;
  try { data = JSON.parse(text); } catch { /* handled below */ }
  if (!response.ok) {
    const detail = redactSecrets(cleanText(data?.error?.message || data?.message || data?.detail || text, 300), [apiKey]);
    const error = new Error(`网关返回 ${response.status}${detail ? `：${detail}` : ''}`);
    error.status = response.status;
    throw error;
  }
  return data ?? {};
}

async function gatewayHealth({ baseUrl, apiKey, fetchImpl }) {
  const data = await gatewayFetch({ baseUrl, apiKey, path: '/healthz', fetchImpl, timeoutMs: 8000 });
  return { ok: true, health: data };
}

async function gatewayModels({ baseUrl, apiKey, fetchImpl }) {
  const data = await gatewayFetch({ baseUrl, apiKey, path: '/v1/models', fetchImpl, timeoutMs: 15000 });
  const models = (Array.isArray(data?.data) ? data.data : [])
    .map((item) => cleanText(item?.id, 120))
    .filter(Boolean);
  return { ok: true, models };
}

/**
 * Chat through the account's own Muse session. No tools are offered, so
 * the model cannot invoke local device commands through this client; if it
 * still asks for approval/tool use we surface that instead of approving.
 */
async function gatewayChat({ baseUrl, apiKey, model = 'muse', messages, fetchImpl, timeoutMs = 300000 }) {
  const data = await gatewayFetch({
    baseUrl,
    apiKey,
    path: '/v1/chat/completions',
    method: 'POST',
    body: { model: cleanText(model, 120) || 'muse', messages, stream: false },
    fetchImpl,
    timeoutMs,
  });
  const message = data?.choices?.[0]?.message || {};
  const content = typeof message.content === 'string'
    ? message.content
    : Array.isArray(message.content)
      ? message.content.map((part) => (typeof part === 'string' ? part : part?.text || '')).join('')
      : '';
  const toolCalls = Array.isArray(message.tool_calls) ? message.tool_calls : [];
  return {
    content: cleanText(content, 20000),
    toolCalls: toolCalls.map((call) => cleanText(call?.function?.name || call?.type || 'tool', 80)),
    finishReason: cleanText(data?.choices?.[0]?.finish_reason, 60),
    usage: data?.usage || null,
    model: cleanText(data?.model, 120) || model,
  };
}

const APPROVAL_PATTERNS = [
  /permission request/i,
  /approval (?:is )?(?:required|needed|requested)/i,
  /waiting for (?:your )?(?:approval|confirmation|permission)/i,
  /please (?:approve|confirm|allow)/i,
  /需要(?:你|用户)?(?:批准|审批|确认|授权)/,
  /权限请求/,
  /等待(?:批准|确认|授权)/,
  /请(?:批准|确认是否允许|授权)/,
];

/** Classify a gateway reply: normal, needs-human (approval), or empty. */
function classifyGatewayReply({ content, toolCalls } = {}) {
  const text = String(content ?? '');
  if (Array.isArray(toolCalls) && toolCalls.length) {
    return {
      kind: 'needs-human',
      reason: `该账号 Muse 请求调用工具（${toolCalls.join('、')}）。工作台不会自动批准，请到该账号窗口处理。`,
    };
  }
  if (APPROVAL_PATTERNS.some((pattern) => pattern.test(text))) {
    return {
      kind: 'needs-human',
      reason: '该账号 Muse 正在等待批准/确认。工作台不会自动批准，请到该账号窗口处理后再继续。',
    };
  }
  if (!text.trim()) return { kind: 'empty', reason: '网关返回了空回复' };
  return { kind: 'ok', reason: '' };
}

/** Admin gateway dispatch: same context + JSON plan contract as API mode. */
function buildGatewayDispatchMessages({ instruction, context, history }) {
  return AdminAI.buildChatMessages({ instruction, context, history });
}

function parseGatewayPlan(content, accounts) {
  return AdminAI.parseModelPlan(content, accounts);
}

/** Message sent to a top-level account's Muse for one queue subtask. */
function buildTaskMessage(task) {
  const lines = [
    '这是 Muse 工作台通过本地网关发给你的子任务。请只处理这一条，不要自动发布到任何平台，也不要请求绕过验证码、手机号验证或平台风控。',
    '',
    `账号：${cleanText(task?.accountName, 120)} → 平台：${cleanText(task?.platformName, 80)}`,
    `推广目标：${cleanText(task?.goal, 500)}`,
    `专属角度：${cleanText(task?.angle, 300)}`,
    '',
    '派单指令：',
    cleanText(task?.instruction, 8000),
  ];
  if (task?.draftContent) {
    lines.push('', '待确认文案草稿（请审阅修改，不要直接发布）：', cleanText(task.draftContent, 8000));
  }
  lines.push(
    '',
    '请回复：1) 你准备的最终文案或修改建议；2) 发布前需要我确认的事项；3) 如果平台账号未注册或需要人工验证，明确说明卡在哪一步。不要声称已经发布，除非你真的完成了并能给出链接。',
  );
  return lines.join('\n');
}

/**
 * Tiny concurrency limiter (default 2) so several accounts' gateways are
 * never hammered at once. Queued work runs in order; no account-pool
 * load balancing or quota evasion.
 */
function createLimiter(maxConcurrent = MAX_CONCURRENT_SENDS) {
  const limit = Math.max(1, Math.min(4, Number(maxConcurrent) || MAX_CONCURRENT_SENDS));
  let active = 0;
  const queue = [];
  function pump() {
    while (active < limit && queue.length) {
      const job = queue.shift();
      active += 1;
      Promise.resolve()
        .then(job.fn)
        .then(job.resolve, job.reject)
        .finally(() => {
          active -= 1;
          pump();
        });
    }
  }
  return {
    run(fn) {
      return new Promise((resolve, reject) => {
        queue.push({ fn, resolve, reject });
        pump();
      });
    },
    stats() {
      return { active, queued: queue.length, limit };
    },
  };
}

function isRetryableGatewayError(error) {
  if (!error) return false;
  if ([429, 502, 503, 504].includes(Number(error.status))) return true;
  return /无法连接本地网关|请求超时/.test(String(error.message || ''));
}

/** One backed-off retry for transient failures; never a retry storm. */
async function withGatewayBackoff(fn, { sleep, delayMs = 2500 } = {}) {
  const wait = sleep || ((ms) => new Promise((resolve) => setTimeout(resolve, ms)));
  try {
    return { result: await fn(1), attempts: 1 };
  } catch (error) {
    if (!isRetryableGatewayError(error)) throw error;
    await wait(delayMs);
    return { result: await fn(2), attempts: 2 };
  }
}

const gatewayApi = {
  DEFAULT_ADMIN_PORT,
  MAX_CONCURRENT_SENDS,
  RISK_WARNING,
  normalizeGatewayBaseUrl,
  gatewayOrigin,
  gatewayPort,
  redactSecrets,
  gatewayHealth,
  gatewayModels,
  gatewayChat,
  classifyGatewayReply,
  buildGatewayDispatchMessages,
  parseGatewayPlan,
  buildTaskMessage,
  createLimiter,
  isRetryableGatewayError,
  withGatewayBackoff,
};

if (typeof module !== 'undefined' && module.exports) {
  module.exports = gatewayApi;
}
if (typeof window !== 'undefined') {
  window.WorkbenchGateway = gatewayApi;
}
})();
