# Muse 工作台 · 聊天内交互预览

单文件、可点击的桌面工作台预览，用来在打包 Windows 版之前先在聊天里确认界面和流程，避免反复下载。

## 重新生成（一条命令）

在项目根目录执行：

```bash
node preview/build-preview.js
```

产物：`~/workspace/your_files/muse-desktop-workbench/preview/workbench-preview.html`
（自包含、无外部资源、< 1MB，可直接用作聊天内 HTML widget。）

## 验证（无头点击全流程）

```bash
xvfb-run -a npx electron --no-sandbox preview/verify-preview.js
```

会依次验证：空状态（只有 Admin）→ 新增 Muse 两次 → Admin AI 输入指令生成计划 → 确认派单 → 队列出现子任务和模拟文案 → 网关实验面板 → 账号设置，并把截图保存到预览 HTML 同目录。

## 原理与边界

- 界面直接复用桌面版 `renderer/` 与共享逻辑模块（`state.js`、`admin-ai.js`、`dispatch-service.js`、`gateway.js`），所以预览和桌面版长得一样、流程一致。
- `preview/shim.js` 实现与 `preload.js` 相同的 `window.workbench` 接口，但全部本地模拟：数据只存在浏览器/聊天 widget 状态；浏览器区是模拟页面（不嵌 iframe、不真登录）；Cookie 导入/导出不读取任何真实文件或 Cookie；Admin AI 与网关返回本地模拟结果；Key 输入框禁用，不要填真实凭证。
- 预览顶部有「交互预览 · 数据只存在此浏览器 · 非桌面版」标识和「重置预览」按钮。
- 真实 Windows、Python 网关和真实 Muse 账号行为仍需在桌面版验证，预览不能替代。
- 每发新版前：先跑桌面版检查/测试/冒烟，再跑上面两条命令，把预览发到聊天里确认，最后再打包 Windows zip。
