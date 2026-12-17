'use strict';

/**
 * Headless click-through verification for the single-file preview.
 *
 * Usage (from the project root, Linux/Xvfb):
 *   xvfb-run -a npx electron --no-sandbox preview/verify-preview.js
 *
 * Loads the built preview HTML, clicks through: empty state -> add Muse
 * (cookie import modal, cancel creates nothing, confirm creates) x2
 * -> Admin AI instruction -> plan preview -> confirm -> queue tasks ->
 * gateway panel -> account settings. Saves screenshots next to the preview
 * HTML and prints PREVIEW_VERIFY_OK with assertion details.
 */

const fs = require('fs');
const os = require('os');
const path = require('path');
const { app, BrowserWindow } = require('electron');

const previewHtml = path.join(
  os.homedir(),
  'workspace/your_files/muse-desktop-workbench/preview/workbench-preview.html',
);
const shotDir = path.dirname(previewHtml);
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

async function waitFor(win, expression, label, timeoutMs = 10000) {
  const started = Date.now();
  while (Date.now() - started < timeoutMs) {
    const ok = await win.webContents.executeJavaScript(`Boolean(${expression})`);
    if (ok) return;
    await sleep(150);
  }
  throw new Error(`Timed out waiting for: ${label}`);
}

async function shot(win, name) {
  await sleep(500);
  const image = await win.webContents.capturePage();
  const file = path.join(shotDir, name);
  fs.writeFileSync(file, image.toPNG());
  return file;
}

app.whenReady().then(async () => {
  const win = new BrowserWindow({
    width: 1500,
    height: 950,
    show: false,
    webPreferences: { sandbox: true, contextIsolation: true, nodeIntegration: false },
  });
  const checks = {};
  try {
    await win.loadFile(previewHtml);
    await waitFor(win, `document.querySelector('#addAccountBtn') && document.body.textContent.includes('还没有 Muse 窗口')`, 'empty state');
    checks.emptyAccounts = await win.webContents.executeJavaScript(
      `document.querySelectorAll('[data-account]').length`,
    );
    checks.cleanupToast = await win.webContents.executeJavaScript(
      `document.querySelector('#toast')?.textContent.includes('已自动清理 3 个未导入 Cookie 的旧占位账号') || false`,
    );
    checks.previewBanner = await win.webContents.executeJavaScript(
      `document.body.textContent.includes('交互预览 · 数据只存在此浏览器 · 非桌面版')`,
    );
    checks.platformButtons = await win.webContents.executeJavaScript(
      `document.querySelectorAll('.platform-row [data-platform]').length`,
    );
    checks.greenTitleBar = await win.webContents.executeJavaScript(
      `Boolean(document.querySelector('#viewHeaders, .view-header, .view-headers'))`,
    );
    await shot(win, 'workbench-preview-empty.png');

    // Cookie-first add flow: clicking add opens the import preview modal
    // and must NOT create an account card yet.
    await win.webContents.executeJavaScript(`document.querySelector('#addAccountBtn').click()`);
    await waitFor(win, `!document.querySelector('#cookieModalBackdrop')?.classList.contains('hidden')`, 'cookie import modal');
    checks.importModalTarget = await win.webContents.executeJavaScript(
      `document.querySelector('#cookieModalBody')?.textContent.includes('新建 Muse')`,
    );
    checks.accountsBeforeImport = await win.webContents.executeJavaScript(
      `document.querySelectorAll('[data-account]').length`,
    );
    await shot(win, 'workbench-preview-import.png');
    // Cancel -> still no account.
    await win.webContents.executeJavaScript(`document.querySelector('#cookieCancelBtn').click()`);
    await sleep(500);
    checks.accountsAfterCancel = await win.webContents.executeJavaScript(
      `document.querySelectorAll('[data-account]').length`,
    );
    // Add again and confirm the import -> account 1 appears.
    await win.webContents.executeJavaScript(`document.querySelector('#addAccountBtn').click()`);
    await waitFor(win, `!document.querySelector('#cookieModalBackdrop')?.classList.contains('hidden')`, 'cookie import modal again');
    await win.webContents.executeJavaScript(`document.querySelector('#cookieConfirmBtn').click()`);
    await waitFor(win, `document.querySelectorAll('[data-account]').length === 1`, 'one account after import');
    checks.loginStatusImported = await win.webContents.executeJavaScript(
      `document.body.textContent.includes('登录 · 已导入 Cookie')`,
    );
    // Second Muse the same way.
    await win.webContents.executeJavaScript(`document.querySelector('#addAccountBtn').click()`);
    await waitFor(win, `!document.querySelector('#cookieModalBackdrop')?.classList.contains('hidden')`, 'cookie import modal 2');
    await win.webContents.executeJavaScript(`document.querySelector('#cookieConfirmBtn').click()`);
    await waitFor(win, `document.querySelectorAll('[data-account]').length === 2`, 'two accounts');
    await waitFor(win, `document.querySelector('.preview-browser')`, 'mock browser');
    checks.twoAccounts = true;
    checks.cardDeleteButtons = await win.webContents.executeJavaScript(
      `document.querySelectorAll('[data-delete-account]').length`,
    );
    // Manual delete from the card (confirm auto-accepted) removes one account.
    await win.webContents.executeJavaScript(`(() => { window.confirm = () => true; return true; })()`);
    await win.webContents.executeJavaScript(
      `document.querySelector('[data-delete-account]').click()`,
    );
    await waitFor(win, `document.querySelectorAll('[data-account]').length === 1`, 'one account after card delete');
    checks.accountsAfterCardDelete = 1;
    // Re-add so the Admin AI dispatch below still has two accounts (6 rows).
    await win.webContents.executeJavaScript(`document.querySelector('#addAccountBtn').click()`);
    await waitFor(win, `!document.querySelector('#cookieModalBackdrop')?.classList.contains('hidden')`, 'cookie import modal 3');
    await win.webContents.executeJavaScript(`document.querySelector('#cookieConfirmBtn').click()`);
    await waitFor(win, `document.querySelectorAll('[data-account]').length === 2`, 'two accounts again');
    checks.mockBrowserText = await win.webContents.executeJavaScript(
      `document.querySelector('.preview-browser')?.textContent.includes('模拟')`,
    );
    await shot(win, 'workbench-preview-accounts.png');

    await win.webContents.executeJavaScript(
      `document.querySelector('[data-panel="adminAi"]').click()`,
    );
    await waitFor(win, `document.querySelector('#adminAiInput')`, 'Admin AI panel');
    checks.keyInputDisabled = await win.webContents.executeJavaScript(
      `document.querySelector('#aiApiKeyInput')?.disabled === true`,
    );
    await win.webContents.executeJavaScript(`(() => {
      const input = document.querySelector('#adminAiInput');
      input.value = '给全部账号派一个任务：推广 Claude Code 接入，重点讲价格和稳定性，只发 GitHub、DEV.to、Reddit';
      input.dispatchEvent(new Event('input', { bubbles: true }));
      document.querySelector('#adminAiSendBtn').click();
    })()`);
    await waitFor(win, `document.querySelector('#confirmPlanBtn')`, 'plan preview');
    checks.planRows = await win.webContents.executeJavaScript(
      `document.querySelectorAll('.plan-row').length`,
    );
    checks.planDraftsChecked = await win.webContents.executeJavaScript(
      `document.querySelector('#planGenerateDrafts')?.checked === true`,
    );
    await shot(win, 'workbench-preview-plan.png');

    await win.webContents.executeJavaScript(`document.querySelector('#confirmPlanBtn').click()`);
    await waitFor(win, `document.querySelector('#drawerTitle')?.textContent.includes('发布队列') && document.querySelectorAll('[data-task]').length > 0`, 'queue tasks');
    await sleep(600);
    checks.queueTasks = await win.webContents.executeJavaScript(
      `document.querySelectorAll('[data-task]').length`,
    );
    checks.queueDrafts = await win.webContents.executeJavaScript(
      `[...document.querySelectorAll('[data-task-field="draftContent"]')].filter((el) => el.value.includes('预览模拟文案')).length`,
    );
    checks.draftSample = await win.webContents.executeJavaScript(
      `document.querySelector('[data-task-field="draftContent"]')?.value.slice(0, 80) || ''`,
    );
    await shot(win, 'workbench-preview-queue.png');

    await win.webContents.executeJavaScript(`document.querySelector('#closeDrawerBtn').click()`);
    await sleep(300);
    await win.webContents.executeJavaScript(
      `document.querySelector('[data-panel="gateway"]').click()`,
    );
    await waitFor(win, `document.querySelector('#gatewayPanel')`, 'gateway panel');
    checks.gatewayPanel = true;
    checks.gatewayKeyDisabled = await win.webContents.executeJavaScript(
      `[...document.querySelectorAll('[data-gateway-api-key]')].every((el) => el.disabled)`,
    );
    await shot(win, 'workbench-preview-gateway.png');

    await win.webContents.executeJavaScript(`document.querySelector('#closeDrawerBtn').click()`);
    await sleep(300);
    await win.webContents.executeJavaScript(
      `document.querySelector('[data-panel="settings"]').click()`,
    );
    await waitFor(
      win,
      `document.querySelector('#drawerTitle')?.textContent.includes('账号管理')`,
      'settings panel',
    );
    checks.settingsPanel = true;
    await shot(win, 'workbench-preview-settings.png');

    const passed = checks.emptyAccounts === 0
      && checks.cleanupToast
      && checks.cardDeleteButtons === 2
      && checks.accountsAfterCardDelete === 1
      && checks.importModalTarget
      && checks.accountsBeforeImport === 0
      && checks.accountsAfterCancel === 0
      && checks.loginStatusImported
      && checks.previewBanner
      && checks.platformButtons === 0
      && !checks.greenTitleBar
      && checks.twoAccounts
      && checks.mockBrowserText
      && checks.keyInputDisabled
      && checks.planRows === 6
      && checks.planDraftsChecked
      && checks.queueTasks === 6
      && checks.queueDrafts === 6
      && checks.gatewayPanel
      && checks.gatewayKeyDisabled
      && checks.settingsPanel;
    console.log(`PREVIEW_VERIFY_${passed ? 'OK' : 'FAILED'} ${JSON.stringify(checks)}`);
    app.exit(passed ? 0 : 1);
  } catch (error) {
    console.error('PREVIEW_VERIFY_FAILED', error);
    console.error(JSON.stringify(checks));
    try { await shot(win, 'workbench-preview-failed.png'); } catch { /* ignore */ }
    app.exit(1);
  }
});
