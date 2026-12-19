'use strict';

const { contextBridge, ipcRenderer } = require('electron');

contextBridge.exposeInMainWorld('workbench', {
  loadData: () => ipcRenderer.invoke('data:load'),
  saveData: (state) => ipcRenderer.invoke('data:save', state),
  dataPath: () => ipcRenderer.invoke('data:path'),
  showBrowser: (layout) => ipcRenderer.invoke('browser:show', layout),
  hideBrowser: () => ipcRenderer.invoke('browser:hide'),
  navigateBrowser: (payload) => ipcRenderer.invoke('browser:navigate', payload),
  browserAction: (payload) => ipcRenderer.invoke('browser:action', payload),
  sendChatMessage: (payload) => ipcRenderer.invoke('browser:send-chat', payload),
  syncWorkspaceHandbook: (payload) => ipcRenderer.invoke('handbook:workspace-write', payload),
  fetchHandbookSource: (payload) => ipcRenderer.invoke('handbook:fetch-source', payload),
  closeBrowser: (key, tabId) => ipcRenderer.invoke('browser:close', { key, tabId }),
  clearPartition: (partition) => ipcRenderer.invoke('browser:clear-partition', { partition }),
  openExternal: (url) => ipcRenderer.invoke('browser:open-external', { url }),
  previewCookieImport: (payload) => ipcRenderer.invoke('cookies:preview-import', payload),
  confirmCookieImport: (importId) => ipcRenderer.invoke('cookies:confirm-import', { importId }),
  confirmBatchCookieImport: (payload) => ipcRenderer.invoke('cookies:confirm-batch-import', payload),
  cancelCookieImport: (importId) => ipcRenderer.invoke('cookies:cancel-import', { importId }),
  copyText: (text) => ipcRenderer.invoke('clipboard:copy', { text }),
  readClipboard: () => ipcRenderer.invoke('clipboard:read'),
  readChatJson: (payload) => ipcRenderer.invoke('browser:read-chat-json', payload),
  aiGetSettings: () => ipcRenderer.invoke('ai:get-settings'),
  aiSaveSettings: (payload) => ipcRenderer.invoke('ai:save-settings', payload),
  aiTestConnection: (payload) => ipcRenderer.invoke('ai:test-connection', payload),
  aiChat: (payload) => ipcRenderer.invoke('ai:chat', payload),
  aiGenerateDrafts: (payload) => ipcRenderer.invoke('ai:generate-drafts', payload),
  gatewayGetStatus: (owner) => ipcRenderer.invoke('gateway:get-status', { owner }),
  gatewaySaveSettings: (payload) => ipcRenderer.invoke('gateway:save-settings', payload),
  gatewayHealth: (payload) => ipcRenderer.invoke('gateway:health', payload),
  gatewayTestChat: (payload) => ipcRenderer.invoke('gateway:test-chat', payload),
  gatewayAdminDispatch: (payload) => ipcRenderer.invoke('gateway:admin-dispatch', payload),
  gatewaySendTask: (payload) => ipcRenderer.invoke('gateway:send-task', payload),
  gatewayCookieExport: (payload) => ipcRenderer.invoke('gateway:cookie-export-partition', payload),
  gatewayCookieImport: (owner) => ipcRenderer.invoke('gateway:cookie-import-file', { owner }),
  gatewayDeleteCredentials: (owner) => ipcRenderer.invoke('gateway:delete-credentials', { owner }),
  gatewayInstallRuntime: () => ipcRenderer.invoke('gateway:install-runtime'),
  gatewaySidecarStart: (payload) => ipcRenderer.invoke('gateway:sidecar-start', payload),
  gatewaySidecarStop: (owner) => ipcRenderer.invoke('gateway:sidecar-stop', { owner }),
  gatewayGenerateScript: (payload) => ipcRenderer.invoke('gateway:generate-script', payload),
  gatewayOpenFolder: (owner) => ipcRenderer.invoke('gateway:open-folder', { owner }),
  updateStatus: () => ipcRenderer.invoke('update:get-status'),
  updateCheck: () => ipcRenderer.invoke('update:check'),
  updateApply: () => ipcRenderer.invoke('update:apply'),
  heartbeatStatus: () => ipcRenderer.invoke('heartbeat:status'),
  heartbeatSetToken: (token) => ipcRenderer.invoke('heartbeat:set-token', { token }),
  onUpdateStatus: (callback) => {
    const listener = (_event, payload) => callback(payload);
    ipcRenderer.on('update:status', listener);
    return () => ipcRenderer.removeListener('update:status', listener);
  },
  onBrowserState: (callback) => {
    const listener = (_event, payload) => callback(payload);
    ipcRenderer.on('browser:state', listener);
    return () => ipcRenderer.removeListener('browser:state', listener);
  },
  onBrowserShortcut: (callback) => {
    const listener = (_event, payload) => callback(payload);
    ipcRenderer.on('browser:shortcut', listener);
    return () => ipcRenderer.removeListener('browser:shortcut', listener);
  },
  onBrowserLoadError: (callback) => {
    const listener = (_event, payload) => callback(payload);
    ipcRenderer.on('browser:load-error', listener);
    return () => ipcRenderer.removeListener('browser:load-error', listener);
  },
});
