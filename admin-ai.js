'use strict';

// IIFE: this file is also loaded as a classic <script> in the renderer,
// where top-level const names would collide with renderer/app.js.
(() => {

/**
 * Admin AI console core logic.
 *
 * Pure / Node-testable: local command parsing, sanitized context building,
 * structured plan parsing+validation, dispatch row/task building, and an
 * OpenAI-compatible Chat Completions client (fetch injected for tests).
 * No API key, cookie, or password is ever placed in context or history.
 */

const PLATFORM_FORMATS = {
  GitHub: '示例仓库 / README / Gist，代码可直接运行，推广信息放在 README 的相关链接里',
  'DEV.to': '英文技术文章，标题具体、带代码块和标签',
  开源中国: '中文技术博客，面向国内开发者，讲清接入步骤和注意事项',
  Reddit: '讨论帖，先抛真实问题或经验再自然提及，严格遵守版规的自推广限制',
  Discord: '社区频道里的经验分享和答疑，不刷屏、不私信推销',
  Bluesky: '短帖串（thread），第一条抓人，后续逐条展开',
  Medium: '英文长文，讲背景与取舍，结构完整',
  Substack: '订阅通讯风格，像写给同行的一封信',
  Mastodon: '短帖加话题标签，语气真诚、参与社区话题',
};

const ANGLES = [
  '成本对比向：算一笔真实的账，对比官方与中转的支出',
  '踩坑复盘向：先讲遇到的问题和排查过程，再给解法',
  '工具清单向：放进开发者工具箱盘点里自然带出',
  '效率工作流向：展示它如何融入日常开发流程',
  '新手避坑向：写给第一次用中转站的人',
  '进阶玩法向：多模型切换、路由与额度管理技巧',
  '稳定性观察向：延迟与可用性的真实使用体验',
  '团队协作向：小团队共用与分配额度的管理方式',
  '迁移指南向：从官方或其他渠道平滑切换的步骤',
  '场景实测向：用一个具体项目验证接入效果',
  '常见问题向：整理高频疑问并逐条回答',
  '版本更新向：围绕模型上线或功能变化写更新说明',
  '价格透明向：把计费方式和注意事项讲清楚',
  '代码示例向：用最小可运行示例带读者上手',
  '观点讨论向：抛出一个值得讨论的取舍问题',
  '经验分享向：以同行聊天的方式分享使用心得',
  '教程拆解向：把接入过程拆成可照做的步骤',
  '对比评测向：从延迟、价格、稳定性三个维度横向比较',
];

const MAX_GOAL_LENGTH = 500;
const MAX_DETAIL_LENGTH = 2000;
const MAX_REPLY_LENGTH = 4000;
const MAX_DRAFT_LENGTH = 12000;

function cleanText(value, maxLength) {
  return String(value ?? '').trim().slice(0, maxLength);
}

function stripSecrets(value) {
  if (Array.isArray(value)) return value.map(stripSecrets);
  if (!value || typeof value !== 'object') return value;
  const out = {};
  for (const [key, item] of Object.entries(value)) {
    if (/^(api[-_]?key|gateway[-_]?key|authorization|password|cookie|cookies|secret|token|auth[-_]?token)$/i.test(key)) continue;
    out[key] = stripSecrets(item);
  }
  return out;
}

/** Sanitized context sent to the model. Never includes credentials. */
function buildContext(state) {
  const settings = state?.settings || {};
  const tasks = Array.isArray(state?.tasks) ? state.tasks : [];
  const statusCounts = {};
  for (const task of tasks) {
    const status = String(task?.status || '未知');
    statusCounts[status] = (statusCounts[status] || 0) + 1;
  }
  return stripSecrets({
    materials: {
      stationName: cleanText(settings.stationName, 200),
      stationUrl: cleanText(settings.stationUrl, 500),
      domain: cleanText(settings.domain, 200),
      models: cleanText(settings.models, 500),
      priceAdvantage: cleanText(settings.priceAdvantage, 500),
      campaign: cleanText(settings.campaign, 500),
      notes: cleanText(settings.notes, 1500),
    },
    accounts: (Array.isArray(state?.accounts) ? state.accounts : []).map((account) => ({
      id: account.id,
      name: cleanText(account.name, 120),
      role: cleanText(account.role, 200),
      persona: cleanText(account.persona, 500),
      dailyLimit: Math.max(0, Number(account.dailyLimit) || 0),
      platforms: (Array.isArray(account.platforms) ? account.platforms : []).map((platform) => ({
        name: cleanText(platform.name, 80),
        registrationStatus: cleanText(platform.regStatus, 40),
      })),
    })),
    queueSummary: {
      total: tasks.length,
      statusCounts,
      recentGoals: [...new Set(tasks.slice(0, 20).map((t) => cleanText(t?.goal, 160)).filter(Boolean))].slice(0, 5),
    },
  });
}

function accountByIdOrName(accounts, value) {
  if (Number.isFinite(value) || /^\d+$/.test(String(value))) {
    const byId = accounts.find((a) => a.id === Number(value));
    if (byId) return byId;
  }
  const name = String(value ?? '').trim().toLowerCase();
  return accounts.find((a) => String(a.name || '').trim().toLowerCase() === name) || null;
}

/**
 * Validate a model-proposed dispatch action against real accounts/platforms.
 * Unknown accounts/platforms are dropped with warnings; nothing is invented.
 */
function validateDispatchAction(rawAction, accounts) {
  const warnings = [];
  const safeAccounts = Array.isArray(accounts) ? accounts : [];
  if (!rawAction || typeof rawAction !== 'object') return { plan: null, warnings };
  const type = String(rawAction.type || rawAction.action || '').trim();
  if (type !== 'create_dispatch') return { plan: null, warnings };

  const goal = cleanText(rawAction.goal, MAX_GOAL_LENGTH);
  if (!goal) {
    warnings.push('模型给出的派单计划缺少推广目标，已忽略该计划。');
    return { plan: null, warnings };
  }
  const detail = cleanText(rawAction.detail, MAX_DETAIL_LENGTH);

  let selected = [];
  const scope = String(rawAction.accountScope || '').trim().toLowerCase();
  const rawIds = Array.isArray(rawAction.accountIds) ? rawAction.accountIds : [];
  const rawNames = Array.isArray(rawAction.accountNames) ? rawAction.accountNames : [];
  if (scope === 'all' || (!rawIds.length && !rawNames.length && scope !== 'selected')) {
    selected = [...safeAccounts];
  } else {
    const seen = new Set();
    for (const value of [...rawIds, ...rawNames]) {
      const account = accountByIdOrName(safeAccounts, value);
      if (!account) {
        warnings.push(`未知账号「${cleanText(value, 80)}」已忽略。`);
      } else if (!seen.has(account.id)) {
        seen.add(account.id);
        selected.push(account);
      }
    }
  }
  if (!selected.length) {
    warnings.push('派单计划没有匹配到任何现有账号，已忽略该计划。');
    return { plan: null, warnings };
  }

  const knownPlatformNames = new Map();
  for (const account of safeAccounts) {
    for (const platform of account.platforms || []) {
      knownPlatformNames.set(String(platform.name).trim().toLowerCase(), platform.name);
    }
  }
  let platforms = null; // null = all platforms bound to each selected account
  if (Array.isArray(rawAction.platforms) && rawAction.platforms.length) {
    platforms = [];
    for (const value of rawAction.platforms) {
      const canonical = knownPlatformNames.get(String(value).trim().toLowerCase());
      if (!canonical) warnings.push(`未知平台「${cleanText(value, 80)}」已忽略。`);
      else if (!platforms.includes(canonical)) platforms.push(canonical);
    }
    if (!platforms.length) {
      warnings.push('派单计划里的平台都不存在，已忽略该计划。');
      return { plan: null, warnings };
    }
  }

  const rows = buildDispatchRows({ accounts: selected, platforms, goal });
  // Optional per-subtask angles / drafts (Admin Muse bridge or API model).
  const rowByKey = new Map(rows.map((row) => [`${row.accountId}|${row.platformName.toLowerCase()}`, row]));
  if (Array.isArray(rawAction.angles)) {
    for (const item of rawAction.angles) {
      const row = rowByKey.get(`${Number(item?.accountId)}|${String(item?.platform || '').trim().toLowerCase()}`);
      const angle = cleanText(item?.angle, 300);
      if (row && angle) row.angle = angle;
      else if (!row) warnings.push('计划里有一条角度对应未知账号/平台，已忽略。');
    }
  }
  if (Array.isArray(rawAction.drafts)) {
    for (const item of rawAction.drafts) {
      const row = rowByKey.get(`${Number(item?.accountId)}|${String(item?.platform || '').trim().toLowerCase()}`);
      const body = cleanText(item?.content, MAX_DRAFT_LENGTH);
      if (row && body) {
        const title = cleanText(item?.title, 300);
        row.draftContent = title ? `${title}\n\n${body}` : body;
      } else if (!row) {
        warnings.push('计划里有一条文案草稿对应未知账号/平台，已忽略。');
      }
    }
  }
  if (!rows.length) {
    warnings.push('所选账号在所选平台上没有绑定记录，无法生成子任务。');
    return { plan: null, warnings };
  }

  return {
    plan: {
      type: 'create_dispatch',
      goal,
      detail,
      accountIds: selected.map((a) => a.id),
      accountNames: selected.map((a) => a.name),
      platforms,
      generateDrafts: rawAction.generateDrafts !== false,
      rows,
    },
    warnings,
  };
}

function angleSeed(text) {
  let hash = 0;
  for (const ch of String(text || '')) hash = ((hash * 31) + ch.charCodeAt(0)) >>> 0;
  return hash % ANGLES.length;
}

/** Expand account × platform rows, each with a differentiated angle. */
function buildDispatchRows({ accounts, platforms, goal, seed }) {
  const rows = [];
  const start = Number.isFinite(seed) ? seed : angleSeed(goal);
  for (const account of accounts || []) {
    for (const platform of account.platforms || []) {
      if (platforms && !platforms.includes(platform.name)) continue;
      rows.push({
        accountId: account.id,
        accountName: account.name,
        platformId: platform.id,
        platformName: platform.name,
        regStatus: platform.regStatus,
        angle: ANGLES[(start + rows.length) % ANGLES.length],
      });
    }
  }
  return rows;
}

function extractJsonObject(content) {
  const text = String(content ?? '').trim();
  if (!text) return null;
  const fenced = text.match(/```(?:json)?\s*([\s\S]*?)```/i);
  // Chat pages may inject line breaks into rendered JSON; a newline-stripped
  // variant keeps such replies parseable.
  const squashed = text.replace(/[\r\n]+/g, '');
  const candidates = [fenced?.[1], text, squashed].filter(Boolean);
  for (const candidate of candidates) {
    try {
      const parsed = JSON.parse(candidate.trim());
      if (parsed && typeof parsed === 'object') return parsed;
    } catch { /* try substring below */ }
    const first = candidate.indexOf('{');
    const last = candidate.lastIndexOf('}');
    if (first >= 0 && last > first) {
      try {
        const parsed = JSON.parse(candidate.slice(first, last + 1));
        if (parsed && typeof parsed === 'object') return parsed;
      } catch { /* not JSON */ }
    }
  }
  return null;
}

/**
 * Parse a model reply into { reply, plan, warnings }.
 * Any parse/validation failure degrades to a plain-text reply with no plan,
 * so a malformed model response can never create tasks.
 */
function parseModelPlan(content, accounts) {
  const parsed = extractJsonObject(content);
  if (!parsed) {
    return { reply: cleanText(content, MAX_REPLY_LENGTH), plan: null, warnings: [] };
  }
  const reply = cleanText(parsed.reply || parsed.message || '', MAX_REPLY_LENGTH);
  const rawAction = parsed.action && typeof parsed.action === 'object' ? parsed.action : null;
  if (!rawAction || ['none', 'answer', ''].includes(String(rawAction.type || '').trim().toLowerCase())) {
    return { reply: reply || cleanText(content, MAX_REPLY_LENGTH), plan: null, warnings: [] };
  }
  const { plan, warnings } = validateDispatchAction(rawAction, accounts);
  return {
    reply: reply || (plan ? '我整理了一个派单计划，请确认后再创建子任务。' : '这个计划无法执行，请调整后再试。'),
    plan,
    warnings,
  };
}

/** Local fallback: “广播：…” / “派单：…” → all accounts × all platforms. */
function parseLocalCommand(text, accounts) {
  const match = String(text ?? '').trim().match(/^(?:广播|派单)\s*[:：]\s*([\s\S]*)$/);
  if (!match) return null;
  const goal = cleanText(match[1], MAX_GOAL_LENGTH);
  if (!goal) return { reply: '派单目标不能为空，例如：广播：推广新模型接入', plan: null, warnings: [] };
  const safeAccounts = Array.isArray(accounts) ? accounts : [];
  if (!safeAccounts.length) {
    return { reply: '还没有顶层账号，先新增账号再派单。', plan: null, warnings: [] };
  }
  const { plan, warnings } = validateDispatchAction(
    { type: 'create_dispatch', goal, detail: '', accountScope: 'all', platforms: [], generateDrafts: false },
    safeAccounts,
  );
  return {
    reply: plan
      ? `已按本地指令生成广播计划：全部 ${safeAccounts.length} 个账号 × 各自全部平台。配置 Admin AI 的 API 后，可以用自然语言指定账号/平台并生成文案草稿。`
      : '本地指令无法生成派单计划。',
    plan,
    warnings,
  };
}

function buildChatMessages({ instruction, context, history }) {
  const recent = (Array.isArray(history) ? history : [])
    .slice(-8)
    .map((item) => `${item.role === 'user' ? '用户' : 'Admin'}：${cleanText(item.content, 1000)}`)
    .join('\n');
  const system = [
    '你是 Muse 工作台的 Admin AI 控制台助手，负责理解用户指令并提出派单计划。',
    '你不能远程控制其他 Muse 账号，也不能自动发布；你只能提出计划，用户确认后工作台才会创建子任务。',
    '只输出一个 JSON 对象，不要输出 Markdown 或额外文字，格式：',
    '{"reply":"给用户看的简短回复","action":{"type":"create_dispatch","goal":"推广目标","detail":"补充要求","accountScope":"all 或 selected","accountIds":[账号id],"platforms":["平台名"],"generateDrafts":true}}',
    '如果用户不是要派单，或信息不足，输出 {"reply":"...","action":{"type":"none"}}。',
    'accountIds 和 platforms 只能使用上下文里真实存在的账号 id 与平台名；用户没限定平台时 platforms 输出空数组表示全部平台；没限定账号时 accountScope 输出 all。',
    '资料库为空时不要编造中转站名称、价格、模型或活动，在 reply 里提醒先补资料库，但仍可按用户给的目标提出计划。',
  ].join('\n');
  const user = [
    '工作台上下文（JSON）：',
    JSON.stringify(context || {}),
    recent ? `\n最近对话：\n${recent}` : '',
    `\n用户指令：${cleanText(instruction, 2000)}`,
  ].join('\n');
  return [
    { role: 'system', content: system },
    { role: 'user', content: user },
  ];
}

function buildDraftMessages({ context, tasks }) {
  const system = [
    '你是推广文案助手。为每个子任务写一份可直接审阅的待确认草稿，角度、人设、平台形式必须彼此差异化，不能复制同一篇。',
    '只使用资料库中的事实；资料库缺失的信息不要编造，用占位说明提醒补充。',
    '只输出一个 JSON 对象：{"drafts":[{"accountId":1,"platform":"GitHub","title":"标题","content":"正文"}]}，不要输出 Markdown。',
    '写作要具体、真实、有信息量，按账号人设和平台风格自然表达，不要写成生硬广告；直接给出可用终稿。',
  ].join('\n');
  const user = [
    '资料库（JSON）：',
    JSON.stringify(context?.materials || {}),
    '\n子任务（JSON）：',
    JSON.stringify((tasks || []).map((task) => ({
      accountId: task.accountId,
      accountName: task.accountName,
      persona: task.persona || '',
      platform: task.platformName,
      platformFormat: PLATFORM_FORMATS[task.platformName] || '按平台规范改写',
      goal: task.goal,
      detail: task.detail || '',
      angle: task.angle,
    }))),
  ].join('\n');
  return [
    { role: 'system', content: system },
    { role: 'user', content: user },
  ];
}

/** Validate model drafts against the tasks they were requested for. */
function parseDrafts(content, tasks) {
  const parsed = extractJsonObject(content);
  const rawDrafts = Array.isArray(parsed?.drafts) ? parsed.drafts : [];
  const wanted = new Map((tasks || []).map((task) => [`${task.accountId}|${String(task.platformName).toLowerCase()}`, task]));
  const drafts = [];
  const seen = new Set();
  for (const raw of rawDrafts) {
    const key = `${Number(raw?.accountId)}|${String(raw?.platform || '').trim().toLowerCase()}`;
    const task = wanted.get(key);
    if (!task || seen.has(key)) continue;
    const body = cleanText(raw?.content, MAX_DRAFT_LENGTH);
    if (!body) continue;
    seen.add(key);
    const title = cleanText(raw?.title, 300);
    drafts.push({
      accountId: task.accountId,
      platformId: task.platformId,
      platformName: task.platformName,
      draftContent: title ? `${title}\n\n${body}` : body,
    });
  }
  return drafts;
}

function normalizeBaseUrl(value) {
  const text = String(value ?? '').trim().replace(/\/+$/, '');
  if (!text) return '';
  let url;
  try {
    url = new URL(text);
  } catch {
    throw new Error('Base URL 格式不正确，例如 https://your-relay.example/v1');
  }
  if (url.protocol !== 'http:' && url.protocol !== 'https:') {
    throw new Error('Base URL 只支持 http/https');
  }
  return url.href.replace(/\/+$/, '');
}

function chatCompletionsUrl(baseUrl) {
  const base = normalizeBaseUrl(baseUrl);
  if (!base) throw new Error('请先填写 Base URL');
  if (/\/chat\/completions$/i.test(base)) return base;
  if (/\/v1$/i.test(base)) return `${base}/chat/completions`;
  return `${base}/v1/chat/completions`;
}

function messageContentToText(content) {
  if (typeof content === 'string') return content;
  if (Array.isArray(content)) {
    return content.map((part) => (typeof part === 'string' ? part : part?.text || '')).join('');
  }
  return '';
}

/**
 * OpenAI-compatible Chat Completions call. Works with relay APIs that
 * implement POST {base}/chat/completions; no vendor function-calling needed.
 */
async function callChatCompletion({ baseUrl, apiKey, model, messages, fetchImpl, timeoutMs = 60000, maxTokens }) {
  const url = chatCompletionsUrl(baseUrl);
  const modelName = cleanText(model, 200);
  if (!modelName) throw new Error('请先填写模型名');
  const doFetch = fetchImpl || globalThis.fetch;
  if (typeof doFetch !== 'function') throw new Error('当前运行环境不支持 fetch');
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  let response;
  try {
    response = await doFetch(url, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        ...(apiKey ? { Authorization: `Bearer ${apiKey}` } : {}),
      },
      body: JSON.stringify({
        model: modelName,
        messages,
        temperature: 0.4,
        ...(Number.isFinite(maxTokens) ? { max_tokens: maxTokens } : {}),
      }),
      signal: controller.signal,
    });
  } catch (error) {
    if (error?.name === 'AbortError') throw new Error('API 请求超时，请检查 Base URL 或稍后重试');
    throw new Error(`无法连接 API：${cleanText(error?.message, 200) || '网络错误'}`);
  } finally {
    clearTimeout(timer);
  }
  const text = await response.text();
  let data = null;
  try { data = JSON.parse(text); } catch { /* handled below */ }
  if (!response.ok) {
    const detail = cleanText(data?.error?.message || data?.message || text, 300);
    throw new Error(`API 返回 ${response.status}${detail ? `：${detail}` : ''}`);
  }
  const content = messageContentToText(data?.choices?.[0]?.message?.content);
  if (!content) throw new Error('API 返回了空内容，请检查模型名和接口兼容性');
  return { content, usage: data?.usage || null, model: data?.model || modelName };
}

/** Build queue tasks from a confirmed plan. Instruction builder injected. */
function buildTasksFromPlan({ plan, accounts, batchId, allocId, buildInstruction, settings, source }) {
  const byId = new Map((accounts || []).map((a) => [a.id, a]));
  return (plan?.rows || []).map((row) => {
    const account = byId.get(row.accountId);
    const platform = account?.platforms?.find((p) => p.id === row.platformId)
      || account?.platforms?.find((p) => p.name === row.platformName);
    return {
      id: allocId(),
      batchId,
      goal: plan.goal,
      detail: plan.detail || '',
      accountId: row.accountId,
      platformId: row.platformId,
      accountName: row.accountName,
      platformName: row.platformName,
      angle: row.angle,
      status: ['已注册', '可发布'].includes(row.regStatus) ? '待确认' : '待注册',
      publishedUrl: '',
      failureReason: '',
      draftContent: row.draftContent || '',
      instruction: account && platform && typeof buildInstruction === 'function'
        ? buildInstruction({ account, platform, goal: plan.goal, detail: plan.detail || '', angle: row.angle, settings })
        : `${row.accountName} → ${row.platformName}\n\n推广目标：${plan.goal}\n专属角度：${row.angle}\n\n发布前把最终文案发我确认；完成后回报发布链接。`,
      source: source || 'admin-ai',
      gateway: { status: '未发送', reply: '', error: '', sentAt: '', repliedAt: '', attempts: 0 },
      delivery: { status: '未投递', at: '', error: '' },
      createdAt: new Date().toISOString(),
    };
  });
}


/**
 * Admin Muse bridge: the Muse logged in inside the Admin window cannot
 * operate the local workbench (no official control channel), so the bridge
 * is copy-out / copy-back: copy this context pack into that Muse's chat,
 * then import its JSON plan reply for the same preview-confirm flow.
 * The pack contains no cookies, passwords, or API keys.
 */
function buildAdminClaudeContextPack({ state, instruction }) {
  const context = buildContext(state || {});
  const userInstruction = cleanText(instruction, 2000) || '（在这里补充你这次的推广指令）';
  return [
    '你是 Muse 工作台的 Admin，请根据下面的工作台上下文，为我生成一个派单计划。',
    '注意：你不能直接操作我的本地工作台，也不要声称已经派单或发布；我会把你的计划复制回工作台预览确认后再创建子任务。',
    '我确认计划后，工作台会自动把每条子任务指令投递到对应账号的 Muse 窗口，你不需要联系账号 Muse，也不要让我转发。',
    '',
    '【我的指令】',
    userInstruction,
    '',
    '【工作台上下文 JSON】（资料库、账号/平台/注册状态、队列摘要；不含 Cookie、密码或 API Key）',
    JSON.stringify(context, null, 2),
    '',
    '【返回格式要求】',
    '只返回一个 JSON 对象，不要输出 Markdown 代码块以外的说明文字，结构如下：',
    '{"reply":"给我的简短说明","action":{"type":"create_dispatch","goal":"推广目标","detail":"补充要求","accountScope":"all 或 selected","accountIds":[账号id],"platforms":["平台名"],"angles":[{"accountId":1,"platform":"GitHub","angle":"该子任务专属角度"}],"drafts":[{"accountId":1,"platform":"GitHub","title":"标题","content":"待确认文案草稿"}]}}',
    '- accountIds、platforms、angles、drafts 只能使用上下文里真实存在的账号 id 和平台名。',
    '- 没限定账号时 accountScope 用 "all"；没限定平台时 platforms 用空数组（表示各账号全部平台）。',
    '- 每个子任务的角度和文案必须差异化（账号人设 + 平台形式），不要复制同一篇；drafts 可省略，省略则工作台只按角度生成指令。',
    '- 资料库缺失的信息不要编造价格、模型或活动；信息不足以派单时返回 {"reply":"说明缺什么","action":{"type":"none"}}。',
    '- 文案要具体、差异化、可直接使用，符合账号人设和平台风格；未确认的价格、模型或活动不要编造。',
  ].join('\n');
}

/**
 * Parse a pasted Admin Muse reply. Unlike the API path (which degrades to
 * plain text), import failures return a clear error and never create tasks.
 */
function parseAdminClaudeReply(content, accounts) {
  const text = String(content ?? '').trim();
  if (!text) {
    return { reply: '', plan: null, warnings: [], error: '回复内容为空，请先粘贴 Admin Muse 的回复。' };
  }
  const parsed = extractJsonObject(text);
  if (!parsed) {
    return {
      reply: '',
      plan: null,
      warnings: [],
      error: '没有在回复中找到 JSON 计划。请确认 Admin Muse 按上下文包要求的 JSON 结构返回，再整段复制回来。',
    };
  }
  const result = parseModelPlan(text, accounts);
  if (!result.plan) {
    const actionType = String(parsed.action?.type || '').trim().toLowerCase();
    return {
      ...result,
      error: actionType === 'none' || actionType === 'answer'
        ? 'Admin Muse 没有给出派单计划（action 为 none）。请看它的 reply 说明，补齐信息后再试。'
        : '回复里的计划未通过校验，没有创建任何任务。' + (result.warnings.length ? ` ${result.warnings.join(' ')}` : ''),
    };
  }
  return { ...result, error: '' };
}

const adminAiApi = {
  PLATFORM_FORMATS,
  ANGLES,
  stripSecrets,
  buildContext,
  validateDispatchAction,
  buildDispatchRows,
  extractJsonObject,
  parseModelPlan,
  parseLocalCommand,
  buildChatMessages,
  buildDraftMessages,
  parseDrafts,
  normalizeBaseUrl,
  chatCompletionsUrl,
  callChatCompletion,
  buildTasksFromPlan,
  buildAdminClaudeContextPack,
  parseAdminClaudeReply,
};

if (typeof module !== 'undefined' && module.exports) {
  module.exports = adminAiApi;
}
if (typeof window !== 'undefined') {
  window.AdminAI = adminAiApi;
}
})();
