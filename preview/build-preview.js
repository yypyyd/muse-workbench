'use strict';

/**
 * Build the single-file clickable preview of the Muse desktop workbench.
 *
 * Usage (from the project root):
 *   node preview/build-preview.js
 *
 * Output:
 *   ~/workspace/your_files/muse-desktop-workbench/preview/workbench-preview.html
 *
 * It inlines the real renderer (index.html + styles.css + app.js) plus the
 * shared logic modules (state/admin-ai/dispatch-service/gateway) and the web
 * shim in preview/shim.js, so the preview looks and flows like the desktop
 * app while every backend call is simulated locally. No external resources.
 */

const fs = require('fs');
const os = require('os');
const path = require('path');

const root = path.resolve(__dirname, '..');
const outFile = process.argv[2]
  ? path.resolve(process.argv[2])
  : path.join(os.homedir(), 'workspace/your_files/muse-desktop-workbench/preview/workbench-preview.html');

function read(rel) {
  return fs.readFileSync(path.join(root, rel), 'utf8');
}

function inlineScript(code) {
  return `<script>\n${code.replaceAll('</script', '<\\/script')}\n</script>`;
}

let html = read('renderer/index.html');

// Inline scripts need the desktop CSP removed; the preview loads nothing external.
html = html.replace(/<meta http-equiv="Content-Security-Policy"[^>]*>\n?/, '');
html = html.replace('<title>Muse 工作台</title>', '<title>Muse 工作台（交互预览）</title>');
html = html.replace(
  '<link rel="stylesheet" href="styles.css">',
  `<style>\n${read('renderer/styles.css')}\n${read('preview/preview.css')}\n</style>`,
);

const banner = `
  <div class="preview-banner" role="note">
    <span>交互预览 · 数据只存在此浏览器 · 非桌面版 <small>不会真的登录账号、不会读取 Cookie、不要填真实 Key；点按钮可以完整试流程</small></span>
    <button type="button" id="previewResetBtn">重置预览</button>
  </div>`;
html = html.replace('<body>', `<body>${banner}`);

const scripts = [
  'state.js',
  'admin-ai.js',
  'dispatch-service.js',
  'gateway.js',
  'handbook.js',
  'preview/shim.js',
  'renderer/app.js',
].map((rel) => inlineScript(read(rel))).join('\n');

html = html.replace(
  /<script src="\.\.\/state\.js"><\/script>[\s\S]*?<script src="app\.js"><\/script>/,
  () => scripts,
);

if (/<script[^>]+src=|<link[^>]+href=/i.test(html)) {
  throw new Error('Preview still references external resources; refusing to write.');
}
if (!html.includes('window.workbench') || !html.includes('交互预览')) {
  throw new Error('Preview shim/banner missing; refusing to write.');
}

fs.mkdirSync(path.dirname(outFile), { recursive: true });
fs.writeFileSync(outFile, html);
const bytes = Buffer.byteLength(html);
console.log(`PREVIEW_BUILT ${outFile} ${bytes} bytes (${(bytes / 1024).toFixed(1)} KiB)`);
if (bytes >= 1024 * 1024) {
  throw new Error(`Preview is ${bytes} bytes, over the 1MB widget limit.`);
}
