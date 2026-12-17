'use strict';

/**
 * Local dispatch service layer (pure logic + validation).
 *
 * This is the single entry point for dispatch operations, shared by:
 * - the Admin AI API console,
 * - the Admin Muse bridge import,
 * - manual broadcast dispatch,
 * and, in a a future version, an MCP server that lets the Admin Muse call
 * these tools through a custom connector. Keeping validation here means
 * every caller gets the same account/platform checks.
 *
 * Functions operate on the in-memory workbench state object; persistence
 * and UI remain the caller's job. No credentials are read or returned.
 */

(() => {
  const AdminAI = typeof module !== 'undefined' && module.exports
    ? require('./admin-ai')
    : window.AdminAI;

  const TASK_STATUSES = ['待派发', '待注册', '待确认', '待发布', '已发布', '失败/暂停'];
  const OPEN_TASK_STATUSES = ['待派发', '待注册', '待确认', '待发布'];

  function normalizeGoal(text) {
    return String(text || '').replace(/\s+/g, '').toLowerCase();
  }

  function sameAccountPlatform(a, b) {
    if (Number(a?.accountId) !== Number(b?.accountId)) return false;
    if (a?.platformId && b?.platformId) return a.platformId === b.platformId;
    return Boolean(a?.platformName) && a.platformName === b?.platformName;
  }

  /**
   * Two open subtasks for the same account+platform are duplicates when
   * they carry the same goal, or when both are platform-registration
   * tasks (a platform only needs registering once, whatever the goal
   * wording). Published or failed/paused tasks never block a new one.
   */
  function isDuplicateTask(candidate, existing) {
    if (!sameAccountPlatform(candidate, existing)) return false;
    if (!OPEN_TASK_STATUSES.includes(existing?.status)) return false;
    if (!OPEN_TASK_STATUSES.includes(candidate?.status)) return false;
    if (candidate.status === '待注册' && existing.status === '待注册') return true;
    const goal = normalizeGoal(candidate.goal);
    return Boolean(goal) && goal === normalizeGoal(existing.goal);
  }

  function rowStatus(row) {
    return ['已注册', '可发布'].includes(row?.regStatus) ? '待确认' : '待注册';
  }

  /**
   * Remove duplicate open subtasks already in the queue (e.g. a manual
   * batch plus an Admin plan for the same registration). Keeps the
   * already-issued one, then the earliest. Returns the removed tasks.
   */
  function dedupeOpenTasks(state) {
    const tasks = Array.isArray(state?.tasks) ? state.tasks : [];
    const deliveryRank = { '已投递': 0, '投递中': 1, '投递失败': 2, '未投递': 3 };
    const sorted = [...tasks].sort((a, b) => {
      const rank = (deliveryRank[a.delivery?.status] ?? 3) - (deliveryRank[b.delivery?.status] ?? 3);
      if (rank) return rank;
      const at = String(a.createdAt || '').localeCompare(String(b.createdAt || ''));
      if (at) return at;
      return Number(a.id) - Number(b.id);
    });
    const kept = [];
    const removed = [];
    for (const task of sorted) {
      if (kept.some((other) => isDuplicateTask(task, other))) removed.push(task);
      else kept.push(task);
    }
    if (removed.length) {
      const removedIds = new Set(removed.map((task) => task.id));
      state.tasks = tasks.filter((task) => !removedIds.has(task.id));
    }
    return removed;
  }

  function listAccounts(state) {
    return (Array.isArray(state?.accounts) ? state.accounts : []).map((account) => ({
      id: account.id,
      name: account.name,
      role: account.role,
      persona: account.persona,
      emailAlias: account.emailAlias,
      dailyLimit: account.dailyLimit,
      loginStatus: account.loginStatus,
      platforms: (account.platforms || []).map((platform) => ({
        id: platform.id,
        name: platform.name,
        url: platform.url,
        handle: platform.handle,
        regStatus: platform.regStatus,
      })),
    }));
  }

  function getLibrary(state) {
    return { ...(state?.settings || {}) };
  }

  function listQueue(state, { status, limit = 100, includeDraft = false } = {}) {
    const tasks = (Array.isArray(state?.tasks) ? state.tasks : [])
      .filter((task) => !status || status === '全部' || task.status === status)
      .slice(0, Math.max(0, limit));
    return tasks.map((task) => ({
      id: task.id,
      batchId: task.batchId,
      goal: task.goal,
      accountId: task.accountId,
      accountName: task.accountName,
      platformId: task.platformId,
      platformName: task.platformName,
      angle: task.angle,
      status: task.status,
      publishedUrl: task.publishedUrl,
      failureReason: task.failureReason,
      source: task.source || 'manual',
      createdAt: task.createdAt,
      ...(includeDraft ? { draftContent: task.draftContent || '' } : {}),
    }));
  }

  /** Sanitized context for Admin AI / bridge / future MCP tools. */
  function getAdminContext(state) {
    return AdminAI.buildContext(state);
  }

  /** Validate a proposed dispatch action without creating anything. */
  function previewDispatch(state, action) {
    return AdminAI.validateDispatchAction(action, state?.accounts || []);
  }

  function planToAction(plan) {
    return {
      type: 'create_dispatch',
      goal: plan.goal,
      detail: plan.detail || '',
      accountScope: 'selected',
      accountIds: plan.accountIds || [...new Set((plan.rows || []).map((row) => row.accountId))],
      platforms: plan.platforms || [...new Set((plan.rows || []).map((row) => row.platformName))],
      generateDrafts: plan.generateDrafts,
      angles: (plan.rows || []).map((row) => ({
        accountId: row.accountId, platform: row.platformName, angle: row.angle,
      })),
      drafts: (plan.rows || [])
        .filter((row) => row.draftContent)
        .map((row) => ({ accountId: row.accountId, platform: row.platformName, content: row.draftContent })),
    };
  }

  /**
   * Create dispatch tasks in state after re-validating the plan/action
   * against current accounts and platforms. Returns { tasks, warnings }.
   * Throws when nothing valid can be created.
   */
  function createDispatch(state, { plan, action, source = 'manual', allocId, buildInstruction } = {}) {
    if (!state || typeof state !== 'object') throw new Error('工作台状态无效');
    const rawAction = action || (plan ? planToAction(plan) : null);
    if (!rawAction) throw new Error('缺少派单计划');
    const { plan: validated, warnings } = previewDispatch(state, rawAction);
    if (!validated || !validated.rows.length) {
      throw new Error(warnings.join(' ') || '派单计划未通过校验，没有创建任务');
    }
    state.tasks = Array.isArray(state.tasks) ? state.tasks : [];
    const keptRows = [];
    const skipped = [];
    for (const row of validated.rows) {
      const candidate = {
        accountId: row.accountId,
        platformId: row.platformId,
        platformName: row.platformName,
        goal: validated.goal,
        status: rowStatus(row),
      };
      const duplicate = state.tasks.some((task) => isDuplicateTask(candidate, task))
        || keptRows.some((kept) => isDuplicateTask(candidate, {
          accountId: kept.accountId,
          platformId: kept.platformId,
          platformName: kept.platformName,
          goal: validated.goal,
          status: rowStatus(kept),
        }));
      if (duplicate) skipped.push(row);
      else keptRows.push(row);
    }
    if (skipped.length) {
      warnings.push(`跳过 ${skipped.length} 条重复子任务（同账号同平台已有未完成任务）`);
    }
    if (!keptRows.length) {
      return { tasks: [], warnings, plan: validated, skipped };
    }
    const batchId = state.nextBatchId || 1;
    state.nextBatchId = batchId + 1;
    const tasks = AdminAI.buildTasksFromPlan({
      plan: { ...validated, rows: keptRows },
      accounts: state.accounts,
      batchId,
      allocId,
      buildInstruction,
      settings: state.settings,
      source,
    });
    state.tasks.unshift(...tasks);
    return { tasks, warnings, plan: validated, skipped };
  }

  /** Update one queue task with field validation. Returns the task. */
  function updateTask(state, taskId, patch = {}) {
    const task = (state?.tasks || []).find((item) => item.id === Number(taskId));
    if (!task) throw new Error('任务不存在');
    if (patch.status !== undefined) {
      if (!TASK_STATUSES.includes(patch.status)) throw new Error(`未知任务状态：${patch.status}`);
      task.status = patch.status;
    }
    if (patch.publishedUrl !== undefined) {
      const url = String(patch.publishedUrl || '').trim();
      if (url) {
        let parsed;
        try { parsed = new URL(url); } catch { throw new Error('发布链接格式不正确'); }
        if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') {
          throw new Error('发布链接只支持 http/https');
        }
      }
      task.publishedUrl = url;
    }
    if (patch.failureReason !== undefined) {
      task.failureReason = String(patch.failureReason || '').slice(0, 1000);
    }
    if (patch.draftContent !== undefined) {
      task.draftContent = String(patch.draftContent || '').slice(0, 12000);
    }
    if (patch.delivery !== undefined) {
      const dv = patch.delivery && typeof patch.delivery === 'object' ? patch.delivery : {};
      const allowed = ['未投递', '投递中', '已投递', '投递失败'];
      task.delivery = {
        status: allowed.includes(dv.status) ? dv.status : (task.delivery?.status || '未投递'),
        at: String(dv.at || task.delivery?.at || ''),
        error: String(dv.error || '').slice(0, 500),
      };
    }
    if (patch.gateway !== undefined) {
      const gw = patch.gateway && typeof patch.gateway === 'object' ? patch.gateway : {};
      const statuses = ['未发送', '发送中', '已回复', '需人工处理', '发送失败'];
      task.gateway = {
        status: statuses.includes(gw.status) ? gw.status : '未发送',
        reply: String(gw.reply || '').slice(0, 12000),
        error: String(gw.error || '').slice(0, 1000),
        sentAt: String(gw.sentAt || ''),
        repliedAt: String(gw.repliedAt || ''),
        attempts: Math.max(0, Number(gw.attempts) || 0),
      };
    }
    return task;
  }

  const api = {
    TASK_STATUSES,
    listAccounts,
    getLibrary,
    listQueue,
    getAdminContext,
    previewDispatch,
    createDispatch,
    dedupeOpenTasks,
    updateTask,
  };

  if (typeof module !== 'undefined' && module.exports) {
    module.exports = api;
  }
  if (typeof window !== 'undefined') {
    window.DispatchService = api;
  }
})();
