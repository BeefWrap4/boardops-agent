// BoardOps-Agent v5.3 Console Frontend Entry (Native ES Modules · CSP strict zero inline handlers)
import { bootstrap, closePluginDetail, collectPluginConfigFormValues, getDynamicSlashItems, logoutSession, onIdentitySwitch, openPluginDetail, refreshSiteOpsData, reloadPluginsAndSessions, savePluginSettings, submitLogin, switchMainView, switchPluginsSubtab, syncPluginConfigFormDirty, togglePlugin } from './app/auth_and_plugins.js';
import { clearQueuedPrompt, exportCurrentSessionMarkdown, getActiveSessionTitle, hideWorkspacePreview, inspectCitation, mergeQueuedIntoComposer, previewWorkspaceFile, refreshWorkspaceFiles, renderWorkspacePreviewContent, saveCurrentComposerDraft, selectModelByKey, setInspectorOpen, setPermissionPreset, switchDrawerTab, syncComposerActionButtons, syncSidebarAria, toggleInspector, toggleLeftSidebar, uploadKnowledgeDoc } from './app/drawer_and_model.js';
import { attachImageFile, clearAttachments, onImageSelected, onPresetDiagramPick, onScenarioPick, submitInChatApproval } from './app/messages_and_hitl.js';
import { deleteSession, forkCurrentSession, loadSession, openSessionRowMenu, openSessionTrajectory, refreshSessionTrajectory, renameSessionFlow, renderSessionList, startNewSession, switchSessionSubtab, togglePinSession } from './app/sessions_and_telemetry.js';
import { STATE, SUPPORTS_FIELD_SIZING } from './app/state.js';
import { applyAutocompleteItem, buildCommandPaletteItems, cancelCurrentRun, closeApiKeyModal, closeMcpModal, createApiKey, disconnectRuntimeMcp, executeCommandPaletteItem, getAtMentionItems, hasBlockingModalOpen, hideSlashMenu, insertSlash, openApiKeyModal, openCommandPalette, openMcpModal, renderCommandPaletteList, renderSlashMenu, revokeApiKey, runCompact, scrollToBottom, sendCurrentMessage, sendStarter, submitConnectMcp, updateScrollBottomPill } from './app/stream_and_modals.js';
import { copyCodeBlock, copyTextWithFeedback, hidePopoverSafe, showToast } from './app/utils.js';

// ==================== 静态 DOM 事件绑定（零 inline handler） ====================
document.getElementById('model-menu-popover')?.addEventListener('click', e => {
  const btn = e.target.closest('.model-menu-item');
  if (btn && btn.dataset.modelKey) selectModelByKey(btn.dataset.modelKey, { save: true, toast: true });
});
document.getElementById('preset-menu-popover')?.addEventListener('click', e => {
  const btn = e.target.closest('.preset-menu-item');
  if (btn && btn.dataset.presetVal) setPermissionPreset(btn.dataset.presetVal, { showNotice: true });
});
document.getElementById('site-context-popover')?.addEventListener('click', e => {
  const btn = e.target.closest('.site-context-item');
  if (!btn || !btn.dataset.sitePrompt) return;
  hidePopoverSafe('site-context-popover');
  insertSlash(btn.dataset.sitePrompt);
});
document.getElementById('attach-menu-popover')?.addEventListener('click', e => {
  const pBtn = e.target.closest('.attach-preset-btn');
  if (pBtn && pBtn.dataset.presetId) {
    onPresetDiagramPick(pBtn.dataset.presetId);
    return;
  }
  const sBtn = e.target.closest('.attach-scenario-btn');
  if (sBtn && sBtn.dataset.scenarioId) {
    onScenarioPick(sBtn.dataset.scenarioId);
  }
});
document.getElementById('ctx-pop-compact-btn')?.addEventListener('click', () => {
  hidePopoverSafe('context-meter-popover');
  runCompact();
});
document.getElementById('approval-takeover-reject')?.addEventListener('click', () => {
  const ap = STATE.activeApprovalTakeover;
  if (ap && ap.targetId) submitInChatApproval(ap.sessionId || STATE.sessionId || '', ap.targetId, false);
});
document.getElementById('approval-takeover-approve')?.addEventListener('click', () => {
  const ap = STATE.activeApprovalTakeover;
  if (ap && ap.targetId) submitInChatApproval(ap.sessionId || STATE.sessionId || '', ap.targetId, true);
});
document.getElementById('session-tab-chat')?.addEventListener('click', () => switchSessionSubtab('chat'));
document.getElementById('session-tab-trajectory')?.addEventListener('click', () => switchSessionSubtab('trajectory'));
document.getElementById('session-trajectory-back-btn')?.addEventListener('click', () => switchSessionSubtab('chat'));
document.getElementById('session-trajectory-refresh-btn')?.addEventListener('click', () => refreshSessionTrajectory());
document.getElementById('rail-expand-btn')?.addEventListener('click', () => toggleLeftSidebar(true));
document.getElementById('rail-new-session-btn')?.addEventListener('click', startNewSession);
document.getElementById('rail-plugins-btn')?.addEventListener('click', () => switchMainView('plugins'));
document.getElementById('rail-site-ops-btn')?.addEventListener('click', () => switchMainView('site-ops'));
document.getElementById('drawer-open-trajectory-btn')?.addEventListener('click', () => openSessionTrajectory());
document.getElementById('drawer-compact-btn')?.addEventListener('click', runCompact);
document.getElementById('rail-search-btn')?.addEventListener('click', () => {
  toggleLeftSidebar(true);
  const wrap = document.getElementById('session-search-wrap');
  if (wrap) wrap.hidden = false;
  setTimeout(() => document.getElementById('session-search-input')?.focus(), 60);
});
document.getElementById('rail-user-btn')?.addEventListener('click', () => {
  toggleLeftSidebar(true);
  setTimeout(() => document.getElementById('user-menu-btn')?.click(), 60);
});
document.getElementById('ws-mode-md')?.addEventListener('click', () => renderWorkspacePreviewContent('md'));
document.getElementById('ws-mode-raw')?.addEventListener('click', () => renderWorkspacePreviewContent('raw'));
document.getElementById('session-row-menu-popover')?.addEventListener('click', async e => {
  const btn = e.target.closest('[data-row-action]');
  const target = STATE.sessionMenuTarget;
  if (!btn || !target) return;
  hidePopoverSafe('session-row-menu-popover');
  const act = btn.dataset.rowAction;
  if (act === 'pin') {
    await togglePinSession(target.session_id, !target.pinned);
  } else if (act === 'rename') {
    await renameSessionFlow(target.session_id, target.title || '新对话');
  } else if (act === 'fork') {
    await forkCurrentSession(null, target.session_id);
  } else if (act === 'copy-id') {
    try {
      await navigator.clipboard.writeText(String(target.session_id));
      showToast(`已复制 Session ID：${target.session_id}`, 'success', 1800);
    } catch (_) {
      showToast(`Session ID：${target.session_id}`, 'info', 2600);
    }
  } else if (act === 'delete') {
    await deleteSession(target.session_id, target.title || '新对话');
  }
});
document.getElementById('identity-picker')?.addEventListener('change', e => onIdentitySwitch(e.target.value));
document.getElementById('apikey-btn')?.addEventListener('click', openApiKeyModal);
document.getElementById('logout-btn')?.addEventListener('click', logoutSession);
document.getElementById('toggle-inspector-btn')?.addEventListener('click', toggleInspector);
document.getElementById('close-inspector-btn')?.addEventListener('click', () => setInspectorOpen(false));
document.getElementById('toggle-sidebar-btn')?.addEventListener('click', () => toggleLeftSidebar());
document.getElementById('cmd-palette-btn')?.addEventListener('click', openCommandPalette);
document.getElementById('cmd-palette-close')?.addEventListener('click', () => document.getElementById('cmd-palette-dialog')?.close());
document.getElementById('cmd-palette-input')?.addEventListener('input', e => {
  STATE.cmdActiveIdx = 0;
  STATE.cmdItems = buildCommandPaletteItems(e.target.value || '');
  renderCommandPaletteList();
});
document.getElementById('cmd-palette-dialog')?.addEventListener('keydown', e => {
  if (!STATE.cmdItems.length) return;
  if (e.isComposing || e.keyCode === 229) return;
  if (e.key === 'ArrowDown') {
    e.preventDefault();
    STATE.cmdActiveIdx = (STATE.cmdActiveIdx + 1) % STATE.cmdItems.length;
    renderCommandPaletteList();
  } else if (e.key === 'ArrowUp') {
    e.preventDefault();
    STATE.cmdActiveIdx = (STATE.cmdActiveIdx - 1 + STATE.cmdItems.length) % STATE.cmdItems.length;
    renderCommandPaletteList();
  } else if (e.key === 'Enter' && e.target?.id === 'cmd-palette-input') {
    e.preventDefault();
    executeCommandPaletteItem(STATE.cmdActiveIdx);
  }
});
document.getElementById('cmd-palette-list')?.addEventListener('click', e => {
  const btn = e.target.closest('.cmd-item');
  if (!btn || btn.dataset.cmdIdx == null) return;
  executeCommandPaletteItem(Number(btn.dataset.cmdIdx));
});
document.getElementById('session-title-trigger')?.addEventListener('click', () => {
  if (STATE.sessionId) renameSessionFlow(STATE.sessionId, getActiveSessionTitle());
});
document.getElementById('fork-session-btn')?.addEventListener('click', () => forkCurrentSession());
document.getElementById('export-session-btn')?.addEventListener('click', exportCurrentSessionMarkdown);
document.getElementById('edit-queued-btn')?.addEventListener('click', () => {
  if (mergeQueuedIntoComposer()) {
    document.getElementById('chat-input')?.focus();
  }
});
document.getElementById('cancel-queued-btn')?.addEventListener('click', clearQueuedPrompt);
document.getElementById('queue-btn')?.addEventListener('click', sendCurrentMessage);
document.getElementById('citation-list-strip')?.addEventListener('click', e => {
  const btn = e.target.closest('.drawer-cite-pill');
  if (!btn || btn.dataset.drawerCiteIdx == null) return;
  const idx = Number(btn.dataset.drawerCiteIdx);
  const obj = STATE.citationsCatalog[idx];
  if (obj) inspectCitation(obj, idx);
});
document.getElementById('workspace-preview-copy')?.addEventListener('click', e => {
  const previewEl = document.getElementById('workspace-file-preview');
  const txt = previewEl?.dataset.fullText || previewEl?.textContent || '';
  copyTextWithFeedback(e.currentTarget, txt, '已复制 ✓');
});
document.getElementById('workspace-preview-close')?.addEventListener('click', hideWorkspacePreview);
document.getElementById('sidebar-open-tools-btn')?.addEventListener('click', () => {
  switchMainView('plugins');
});
document.getElementById('canvas-expand-sidebar-btn')?.addEventListener('click', () => toggleLeftSidebar(true));
document.getElementById('nav-view-plugins')?.addEventListener('click', () => switchMainView('plugins'));
document.getElementById('nav-view-site-ops')?.addEventListener('click', () => switchMainView('site-ops'));
document.getElementById('toggle-session-search-btn')?.addEventListener('click', () => {
  const wrap = document.getElementById('session-search-wrap');
  if (!wrap) return;
  wrap.hidden = !wrap.hidden;
  if (!wrap.hidden) document.getElementById('session-search-input')?.focus();
});
document.getElementById('plugins-refresh-btn')?.addEventListener('click', async () => {
  await reloadPluginsAndSessions();
  showToast('已刷新插件与外部 MCP 目录', 'success', 1800);
});
document.getElementById('add-mcp-page-btn')?.addEventListener('click', openMcpModal);
document.getElementById('plugins-tab-installed')?.addEventListener('click', () => switchPluginsSubtab('installed'));
document.getElementById('plugins-tab-commands')?.addEventListener('click', () => switchPluginsSubtab('commands'));
document.getElementById('plugins-cache-toggle')?.addEventListener('change', e => {
  const uCache = document.getElementById('cache-toggle');
  if (uCache) uCache.checked = e.target.checked;
});
document.getElementById('cache-toggle')?.addEventListener('change', e => {
  const pCache = document.getElementById('plugins-cache-toggle');
  if (pCache) pCache.checked = e.target.checked;
});
document.getElementById('plugin-page-list')?.addEventListener('change', e => {
  const cb = e.target.closest('.plugin-toggle-cb');
  if (cb && cb.dataset.pluginName) togglePlugin(cb.dataset.pluginName, cb.checked, { persist: true });
});
document.getElementById('plugin-page-list')?.addEventListener('click', e => {
  const openBtn = e.target.closest('.plugin-open-detail-btn');
  if (openBtn && openBtn.dataset.openPlugin) openPluginDetail('plugin', openBtn.dataset.openPlugin);
});
document.getElementById('builtin-config-list')?.addEventListener('click', e => {
  const openBtn = e.target.closest('.builtin-config-open-btn');
  if (openBtn && openBtn.dataset.openBuiltin) openPluginDetail('builtin', openBtn.dataset.openBuiltin);
});
document.getElementById('plugin-detail-back-btn')?.addEventListener('click', closePluginDetail);
document.getElementById('plugin-detail-body')?.addEventListener('input', e => {
  const form = e.target.closest('#plugin-detail-config-form');
  if (form) syncPluginConfigFormDirty(form);
});
document.getElementById('plugin-detail-body')?.addEventListener('change', e => {
  const form = e.target.closest('#plugin-detail-config-form');
  if (form) {
    syncPluginConfigFormDirty(form);
    return;
  }
  const enableCb = e.target.closest('.plugin-detail-enable-cb');
  if (enableCb && enableCb.dataset.pluginName) {
    togglePlugin(enableCb.dataset.pluginName, enableCb.checked, { persist: true });
    return;
  }
  const toolCb = e.target.closest('.plugin-tool-toggle-cb');
  if (toolCb && toolCb.dataset.toolFull) {
    const fullName = toolCb.dataset.toolFull;
    const nextDisabled = new Set(STATE.disabledTools || []);
    if (toolCb.checked) nextDisabled.delete(fullName);
    else nextDisabled.add(fullName);
    STATE.disabledTools = Array.from(nextDisabled).sort();
    savePluginSettings(
      { disabled_tools: STATE.disabledTools },
      toolCb.checked ? `已恢复工具 ${fullName}` : `已单独禁用工具 ${fullName}`,
    );
  }
});
document.getElementById('plugin-detail-body')?.addEventListener('submit', e => {
  const form = e.target.closest('#plugin-detail-config-form');
  if (!form) return;
  e.preventDefault();
  const secId = form.dataset.sectionId;
  if (!secId) return;
  const values = collectPluginConfigFormValues(form);
  savePluginSettings({ plugin_configs: { [secId]: values } }, '参数配置已持久化保存');
});
document.getElementById('runtime-mcp-page-list')?.addEventListener('click', e => {
  const btn = e.target.closest('.mcp-disconnect-btn');
  if (btn && btn.dataset.mcpId) disconnectRuntimeMcp(btn.dataset.mcpId, btn.dataset.mcpName || '');
});
document.getElementById('plugins-commands-grid')?.addEventListener('click', e => {
  const btn = e.target.closest('.plugins-cmd-btn');
  if (btn && btn.dataset.slashCmd) insertSlash(btn.dataset.slashCmd);
});
document.getElementById('site-ops-refresh-btn')?.addEventListener('click', async () => {
  await refreshSiteOpsData();
  showToast('已刷新站级拓扑与离线日志目录', 'success', 1800);
});
document.getElementById('view-site-ops')?.addEventListener('click', e => {
  const btn = e.target.closest('.site-ops-run-btn');
  if (btn && btn.dataset.sitePrompt) sendStarter(btn.dataset.sitePrompt);
});
document.getElementById('new-session-btn')?.addEventListener('click', startNewSession);
document.getElementById('session-search-input')?.addEventListener('input', e => {
  STATE.sessionFilter = e.target.value || '';
  renderSessionList();
});
document.getElementById('slot-image-btn')?.addEventListener('click', () => document.getElementById('image-file-input')?.click());
document.getElementById('image-file-input')?.addEventListener('change', onImageSelected);
document.getElementById('rag-upload-btn')?.addEventListener('click', () => {
  hidePopoverSafe('attach-menu-popover');
  document.getElementById('rag-doc-file-input')?.click();
});
document.getElementById('rag-doc-file-input')?.addEventListener('change', e => {
  const f = e.target.files?.[0];
  e.target.value = '';
  if (f) uploadKnowledgeDoc(f);
});
document.getElementById('stop-btn')?.addEventListener('click', cancelCurrentRun);
document.getElementById('send-btn')?.addEventListener('click', sendCurrentMessage);
document.getElementById('scroll-bottom-btn')?.addEventListener('click', () => scrollToBottom(true));
document.getElementById('chat-scroll')?.addEventListener('scroll', updateScrollBottomPill, { passive: true });
document.getElementById('refresh-workspace-btn')?.addEventListener('click', refreshWorkspaceFiles);
document.getElementById('mcp-modal-close')?.addEventListener('click', closeMcpModal);
document.getElementById('mcp-modal-cancel')?.addEventListener('click', closeMcpModal);
document.getElementById('mcp-modal-submit')?.addEventListener('click', submitConnectMcp);
document.getElementById('apikey-modal-close')?.addEventListener('click', closeApiKeyModal);
document.getElementById('apikey-create-btn')?.addEventListener('click', createApiKey);
document.getElementById('rename-dialog-cancel')?.addEventListener('click', () => {
  document.getElementById('rename-dialog')?.close('cancel');
});
document.getElementById('login-form')?.addEventListener('submit', e => { e.preventDefault(); submitLogin(); });
document.addEventListener('keydown', e => {
  if ((e.ctrlKey || e.metaKey) && !e.shiftKey && !e.altKey) {
    const k = e.key.toLowerCase();
    if (k === 'k') {
      if (!STATE.principal || hasBlockingModalOpen()) return;
      e.preventDefault();
      openCommandPalette();
      return;
    }
    if (k === 'b' && STATE.principal && !hasBlockingModalOpen()) {
      const ae = document.activeElement;
      const inOtherField = ae && (ae.tagName === 'INPUT' || ae.tagName === 'TEXTAREA') && ae.id !== 'chat-input';
      if (inOtherField) return;
      e.preventDefault();
      toggleLeftSidebar();
      return;
    }
    if (e.key === '.' && STATE.principal && !hasBlockingModalOpen()) {
      e.preventDefault();
      toggleInspector();
      return;
    }
  }
  if (e.key !== 'Escape') return;
  if (!document.getElementById('mcp-modal')?.classList.contains('hidden')) closeMcpModal();
  if (!document.getElementById('apikey-modal')?.classList.contains('hidden')) closeApiKeyModal();
  if (window.innerWidth < 768 && !document.getElementById('left-sidebar')?.classList.contains('hidden')) {
    toggleLeftSidebar(false);
  }
});

window.addEventListener('resize', syncSidebarAria);
document.addEventListener('click', e => {
  if (window.innerWidth >= 768) return;
  const sb = document.getElementById('left-sidebar');
  if (!sb || sb.classList.contains('hidden')) return;
  const toggleBtn = document.getElementById('toggle-sidebar-btn');
  const expandBtn = document.getElementById('canvas-expand-sidebar-btn');
  if (sb.contains(e.target) || toggleBtn?.contains(e.target) || expandBtn?.contains(e.target)) return;
  toggleLeftSidebar(false);
});

// 右侧双 Tab 切换与无障碍键盘方向键
document.getElementById('drawer-tab-artifacts')?.addEventListener('click', () => switchDrawerTab('artifacts'));
document.getElementById('drawer-tab-telemetry')?.addEventListener('click', () => switchDrawerTab('telemetry'));
document.querySelector('#inspector-rail [role="tablist"]')?.addEventListener('keydown', e => {
  if (!['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(e.key)) return;
  e.preventDefault();
  const next = STATE.activeDrawerTab === 'artifacts' ? 'telemetry' : 'artifacts';
  switchDrawerTab(next);
  document.getElementById(next === 'artifacts' ? 'drawer-tab-artifacts' : 'drawer-tab-telemetry')?.focus();
});

// 输入框：IME 选词保护 + / 指令与 @ 引用菜单键盘导航 + 历史回溯 + 自动增高 + Ctrl+V 贴图 + 拖拽上传
const chatInput = document.getElementById('chat-input');
chatInput?.addEventListener('keydown', e => {
  if (e.isComposing || e.keyCode === 229) return;
  const menuOpen = !document.getElementById('slash-menu')?.classList.contains('hidden') && STATE.slashItems.length > 0;
  if (menuOpen) {
    if (e.key === 'ArrowDown') {
      e.preventDefault();
      STATE.slashActiveIdx = (STATE.slashActiveIdx + 1) % STATE.slashItems.length;
      renderSlashMenu(STATE.slashItems, STATE.autocompleteMode || '/');
      return;
    }
    if (e.key === 'ArrowUp') {
      e.preventDefault();
      STATE.slashActiveIdx = (STATE.slashActiveIdx - 1 + STATE.slashItems.length) % STATE.slashItems.length;
      renderSlashMenu(STATE.slashItems, STATE.autocompleteMode || '/');
      return;
    }
    if (e.key === 'Tab' || (e.key === 'Enter' && !e.shiftKey)) {
      e.preventDefault();
      const chosen = STATE.slashItems[STATE.slashActiveIdx];
      if (chosen) applyAutocompleteItem(chosen);
      return;
    }
    if (e.key === 'Escape') {
      e.preventDefault();
      hideSlashMenu();
      return;
    }
  }
  // Claude Code / 终端 Harness 风格：空输入框或历史浏览态按 ↑/↓ 回溯本会话已发送提示词（绝不覆盖手工编辑内容）
  if (!menuOpen && STATE.promptHistory.length > 0 && !e.shiftKey && !e.ctrlKey && !e.metaKey && !e.altKey) {
    if (e.key === 'ArrowUp' && (chatInput.value === '' || STATE.navigatingHistory)) {
      if (!STATE.navigatingHistory) {
        STATE.historySavedDraft = chatInput.value;
        STATE.promptHistoryIdx = STATE.promptHistory.length;
      }
      if (STATE.promptHistoryIdx > 0) {
        e.preventDefault();
        STATE.navigatingHistory = true;
        STATE.promptHistoryIdx -= 1;
        chatInput.value = STATE.promptHistory[STATE.promptHistoryIdx] || '';
        syncComposerActionButtons();
        return;
      }
    }
    if (e.key === 'ArrowDown' && STATE.navigatingHistory) {
      e.preventDefault();
      if (STATE.promptHistoryIdx + 1 < STATE.promptHistory.length) {
        STATE.promptHistoryIdx += 1;
        chatInput.value = STATE.promptHistory[STATE.promptHistoryIdx] || '';
      } else {
        STATE.promptHistoryIdx = STATE.promptHistory.length;
        STATE.navigatingHistory = false;
        chatInput.value = STATE.historySavedDraft || '';
      }
      syncComposerActionButtons();
      return;
    }
  }
  if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) {
    e.preventDefault();
    sendCurrentMessage();
  }
});

chatInput?.addEventListener('input', () => {
  STATE.navigatingHistory = false;
  STATE.promptHistoryIdx = STATE.promptHistory.length;
  if (!SUPPORTS_FIELD_SIZING) {
    chatInput.style.height = 'auto';
    chatInput.style.height = `${Math.min(chatInput.scrollHeight, 176)}px`;
  }
  saveCurrentComposerDraft();
  syncComposerActionButtons();
  const val = chatInput.value;
  const cursor = typeof chatInput.selectionStart === 'number' ? chatInput.selectionStart : val.length;
  const beforeCursor = val.slice(0, cursor);
  if (/^\/\S*$/.test(beforeCursor) || /^\/use\s+\S*$/i.test(beforeCursor)) {
    const allItems = getDynamicSlashItems();
    const filtered = allItems.filter(x => x.cmd.toLowerCase().startsWith(beforeCursor.toLowerCase())).slice(0, 14);
    if (filtered.length) {
      STATE.slashActiveIdx = 0;
      renderSlashMenu(filtered, '/');
      return;
    }
  }
  const atMatch = beforeCursor.match(/(?:^|\s)@([^\s@]*)$/);
  if (atMatch) {
    const items = getAtMentionItems(atMatch[1] || '');
    STATE.slashActiveIdx = 0;
    renderSlashMenu(items, '@');
    return;
  }
  hideSlashMenu();
});

chatInput?.addEventListener('paste', e => {
  const items = e.clipboardData?.items;
  if (!items) return;
  for (const item of items) {
    if (item.kind === 'file' && item.type.startsWith('image/')) {
      const f = item.getAsFile();
      if (f) {
        e.preventDefault();
        attachImageFile(f, '已从剪贴板粘贴图片');
        return;
      }
    }
  }
});

const composerBox = document.getElementById('composer-box');
composerBox?.addEventListener('dragover', e => {
  e.preventDefault();
  composerBox.classList.add('composer-dragover');
});
composerBox?.addEventListener('dragleave', e => {
  if (e.relatedTarget && composerBox.contains(e.relatedTarget)) return;
  composerBox.classList.remove('composer-dragover');
});
composerBox?.addEventListener('drop', e => {
  e.preventDefault();
  composerBox.classList.remove('composer-dragover');
  const f = e.dataTransfer?.files?.[0];
  if (!f) return;
  if (f.type && f.type.startsWith('image/')) {
    attachImageFile(f, `已附加图片：${f.name}`);
  } else {
    uploadKnowledgeDoc(f);
  }
});

// 事件委托：Starter、会话、对话线程、工作区、API Key
document.getElementById('starter-grid')?.addEventListener('click', e => {
  const btn = e.target.closest('.starter-card-btn');
  if (!btn) return;
  const item = STATE.starters[Number(btn.dataset.starterIdx)];
  if (item && item.prompt) sendStarter(item.prompt);
});
document.getElementById('session-list')?.addEventListener('click', e => {
  const moreBtn = e.target.closest('.session-more-btn');
  if (moreBtn && moreBtn.dataset.menuSessionId) {
    e.stopPropagation();
    const sess = STATE.sessions.find(x => x.session_id === moreBtn.dataset.menuSessionId);
    if (sess) openSessionRowMenu(moreBtn, sess);
    return;
  }
  const selBtn = e.target.closest('.session-select-btn');
  if (selBtn && selBtn.dataset.sessionId) loadSession(selBtn.dataset.sessionId);
});
document.getElementById('slash-menu')?.addEventListener('click', e => {
  const btn = e.target.closest('.slash-menu-btn');
  if (!btn) return;
  const idx = btn.dataset.slashIdx != null ? Number(btn.dataset.slashIdx) : -1;
  if (idx >= 0 && STATE.slashItems[idx]) {
    applyAutocompleteItem(STATE.slashItems[idx]);
  } else if (btn.dataset.slashCmd) {
    insertSlash(btn.dataset.slashCmd);
  }
});
document.getElementById('composer-attachments')?.addEventListener('click', e => {
  if (e.target.closest('.clear-attach-btn')) clearAttachments();
});
document.getElementById('chat-thread')?.addEventListener('click', e => {
  const wrapBtn = e.target.closest('.toggle-wrap-btn');
  if (wrapBtn) {
    const pre = wrapBtn.closest('.code-wrap')?.querySelector('pre');
    if (pre) {
      const wrapped = pre.classList.toggle('code-wrapped');
      wrapBtn.textContent = wrapped ? '不换行' : '换行';
    }
    return;
  }
  const copyBtn = e.target.closest('.copy-code-btn');
  if (copyBtn) {
    copyCodeBlock(copyBtn);
    return;
  }
  const copyOutBtn = e.target.closest('.copy-step-out-btn');
  if (copyOutBtn) {
    copyTextWithFeedback(copyOutBtn, copyOutBtn.dataset.copyText || '', '已复制 ✓');
    return;
  }
  const trajBtn = e.target.closest('.step-view-trajectory-btn');
  if (trajBtn) {
    openSessionTrajectory(trajBtn.dataset.callId || '');
    return;
  }
  const artBtn = e.target.closest('.turn-artifact-btn');
  if (artBtn && artBtn.dataset.artifactPath) {
    previewWorkspaceFile(artBtn.dataset.artifactPath);
    return;
  }
  const citeBtn = e.target.closest('.citation-pill-btn');
  if (citeBtn && citeBtn.dataset.citationIdx != null) {
    const idx = Number(citeBtn.dataset.citationIdx);
    const obj = STATE.citationsCatalog[idx];
    if (obj) inspectCitation(obj, idx);
    return;
  }
  const spillBtn = e.target.closest('.spill-open-btn');
  if (spillBtn && spillBtn.dataset.spillPath) {
    setInspectorOpen(true, 'artifacts');
    previewWorkspaceFile(spillBtn.dataset.spillPath);
    return;
  }
  const appBtn = e.target.closest('.approval-action-btn');
  if (appBtn && appBtn.dataset.approveTid) {
    submitInChatApproval(
      appBtn.dataset.approveSid || STATE.sessionId || '',
      appBtn.dataset.approveTid,
      appBtn.dataset.approveOk === 'true',
    );
  }
});
document.getElementById('workspace-files-list')?.addEventListener('click', e => {
  const prevBtn = e.target.closest('.ws-preview-btn');
  if (prevBtn && prevBtn.dataset.wsPreview) previewWorkspaceFile(prevBtn.dataset.wsPreview);
});
document.getElementById('apikey-list')?.addEventListener('click', e => {
  const btn = e.target.closest('.apikey-revoke-btn');
  if (btn && btn.dataset.revokeKeyId) revokeApiKey(btn.dataset.revokeKeyId, btn.dataset.revokeKeyName || '');
});

bootstrap();
