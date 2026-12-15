// BoardOps-Agent v5.3 Auth State, Main Views, Site Ops & Plugin/Tool Config Engine
import { clearQueuedPrompt, hideWorkspacePreview, populateModelPicker, renderIngestJobsBox, renderPresetMenuPopover, resetCitationViewer, setInspectorOpen, setupDialogClosedByFallback, setupInspectorResize, stopActiveFocusTimer, syncComposerActionButtons, syncSidebarAria, toggleLeftSidebar, updateDrawerBadgeCount, updateSessionContextBar } from './drawer_and_model.js';
import { clearApprovalTakeover, clearAttachments } from './messages_and_hitl.js';
import { renderSessionList, resetContextTelemetryUI, resetSessionTelemetryStats } from './sessions_and_telemetry.js';
import { STATE } from './state.js';
import { hideSlashMenu } from './stream_and_modals.js';
import { apiFetch, esc, formatApiError, hidePopoverSafe, safeJson, setupPopoverAnchorFallbacks, showToast } from './utils.js';

// ==================== 认证与身份状态管理 ====================
export function abortActiveStreamLocally({ cancelServer = false } = {}) {
  stopActiveFocusTimer();
  STATE.streamEpoch += 1;
  const runId = STATE.activeRunId;
  const ctrl = STATE.streamAbortController;
  STATE.streaming = false;
  STATE.activeRunId = null;
  STATE.streamAbortController = null;
  if (ctrl) {
    try { ctrl.abort(); } catch (_) {}
  }
  syncComposerActionButtons();
  updateSessionContextBar();
  renderSessionList();
  if (cancelServer && runId) {
    apiFetch(`/chat/runs/${encodeURIComponent(runId)}/cancel`, { method: 'POST' }).catch(() => {});
  }
}

export function resetUserWorkspaceUiState({ cancelServer = true } = {}) {
  clearQueuedPrompt();
  clearApprovalTakeover();
  abortActiveStreamLocally({ cancelServer });
  resetSessionTelemetryStats();
  STATE.authEpoch += 1;
  STATE.sessionLoadSeq += 1;
  STATE.wsReqSeq += 1;
  STATE.sessionId = null;
  STATE.sessions = [];
  STATE.sessionFilter = '';
  STATE.citationsCatalog = [];
  STATE.workspaceFiles = [];
  STATE.ingestJobs = [];
  STATE.plugins = [];
  STATE.builtinConfigs = [];
  STATE.pluginConfigs = {};
  STATE.disabledTools = [];
  STATE.savedDefaultEnabled = null;
  STATE.settingsRevision = 0;
  STATE.activePluginDetail = null;
  STATE.runtimeMcps = [];
  STATE.enabledPlugins = [];
  STATE.oamTopology = null;
  STATE.oamBundles = [];
  STATE.oamTickets = [];
  STATE.lastUserPrompt = '';
  STATE.draftsBySession.clear();
  STATE.promptHistory = [];
  STATE.promptHistoryIdx = -1;
  STATE.navigatingHistory = false;
  STATE.historySavedDraft = '';
  clearAttachments();
  hideSlashMenu();
  resetCitationViewer();
  updateDrawerBadgeCount();
  renderIngestJobsBox();
  setInspectorOpen(false);
  resetContextTelemetryUI();
  const thread = document.getElementById('chat-thread');
  const welcome = document.getElementById('welcome-view');
  if (thread && welcome) {
    thread.innerHTML = '';
    welcome.classList.remove('hidden');
    thread.appendChild(welcome);
  }
  const scrollBtn = document.getElementById('scroll-bottom-btn');
  if (scrollBtn) scrollBtn.hidden = true;
  switchMainView('chat');
  syncChatEmptyLayout();
  updateSessionContextBar();
  const sessBox = document.getElementById('session-list');
  if (sessBox) sessBox.innerHTML = '';
  const sessBadge = document.getElementById('session-count-badge');
  if (sessBadge) sessBadge.textContent = '0';
  const searchInp = document.getElementById('session-search-input');
  if (searchInp) searchInp.value = '';
  const chatInp = document.getElementById('chat-input');
  if (chatInp) {
    chatInp.value = '';
    chatInp.style.height = 'auto';
  }
  const wsList = document.getElementById('workspace-files-list');
  if (wsList) wsList.innerHTML = '<div class="text-slate-400">当前会话工作区暂无产物文件。</div>';
  hideWorkspacePreview();
  const wsPrev = document.getElementById('workspace-file-preview');
  if (wsPrev) wsPrev.dataset.sessionId = '';
  const keyList = document.getElementById('apikey-list');
  if (keyList) keyList.innerHTML = '';
  const keyBanner = document.getElementById('new-apikey-banner');
  if (keyBanner) {
    keyBanner.textContent = '';
    keyBanner.classList.add('hidden');
  }
  const mcpToken = document.getElementById('mcp-token');
  if (mcpToken) mcpToken.value = '';
  const mcpMsg = document.getElementById('mcp-modal-msg');
  if (mcpMsg) mcpMsg.textContent = '';
  document.getElementById('mcp-modal')?.classList.add('hidden');
  document.getElementById('apikey-modal')?.classList.add('hidden');
  const cmdDlg = document.getElementById('cmd-palette-dialog');
  if (cmdDlg?.open) cmdDlg.close();
  const kvHash = document.getElementById('kv-hash');
  if (kvHash) kvHash.textContent = '--';
  const kvCached = document.getElementById('kv-cached');
  if (kvCached) kvCached.textContent = '0 (0%)';
  const hint = document.getElementById('composer-hint');
  if (hint) hint.textContent = '/ 指令 · @ 引用 · Ctrl+K';
}

export async function ensureAuthenticated() {
  const r = await apiFetch('/auth/me').catch(() => null);
  if (!r) {
    document.getElementById('welcome-status-text').textContent = '后端服务连接失败，请稍后刷新重试';
    showToast('无法连接后端鉴权服务，请检查服务状态。', 'error');
    return false;
  }
  if (r.status === 401) {
    const h = await apiFetch('/health').then(x => (x.ok ? safeJson(x, {}) : {})).catch(() => ({}));
    if (h.auth_mode === 'demo_impersonate') {
      const boot = await apiFetch('/auth/demo-bootstrap', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ username: 'oncall_lead' }),
      });
      if (boot.ok) {
        const data = await safeJson(boot, {});
        applyAuthState(data);
        return true;
      }
    }
    document.getElementById('login-modal').classList.remove('hidden');
    return false;
  }
  if (!r.ok) {
    const errData = await safeJson(r, {});
    document.getElementById('welcome-status-text').textContent = `服务暂不可用（HTTP ${r.status}）`;
    showToast(`鉴权服务异常：${formatApiError(errData, r.status)}`, 'error');
    return false;
  }
  const me = await safeJson(r, {});
  const explicitDemoUser = (() => {
    try { return sessionStorage.getItem('boardops_explicit_demo_user') || ''; } catch (_) { return ''; }
  })();
  if (me.auth_mode === 'demo_impersonate' && me.principal?.role === 'guest' && explicitDemoUser !== 'guest_user') {
    const sw = await apiFetch('/auth/demo-switch', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ username: 'oncall_lead' }),
    });
    if (sw.ok) {
      const data = await safeJson(sw, {});
      applyAuthState(data);
      return true;
    }
  }
  applyAuthState(me);
  return true;
}

export function applyAuthState(data) {
  STATE.authMode = data.auth_mode || 'required';
  STATE.principal = data.principal || null;
  STATE.policy = data.policy || null;
  STATE.demoAccounts = data.demo_accounts || [];

  const isDemoMode = STATE.authMode === 'demo_impersonate' && STATE.demoAccounts.length > 0;
  const pickerWrap = document.getElementById('identity-picker-wrap');
  const picker = document.getElementById('identity-picker');
  if (pickerWrap) pickerWrap.hidden = !isDemoMode;
  if (picker) {
    picker.innerHTML = '';
    if (isDemoMode) {
      for (const acc of STATE.demoAccounts) {
        const opt = document.createElement('option');
        opt.value = acc.username;
        opt.textContent = acc.label;
        if (STATE.principal && acc.username === STATE.principal.username) opt.selected = true;
        picker.appendChild(opt);
      }
      picker.disabled = false;
    } else if (STATE.principal) {
      const opt = document.createElement('option');
      opt.value = STATE.principal.username;
      opt.textContent = `${STATE.principal.display_name} (${STATE.principal.role})`;
      picker.appendChild(opt);
      picker.disabled = true;
    }
  }

  const p = STATE.principal;
  const role = p?.role || 'guest';
  document.getElementById('insp-role-badge').textContent = role;

  const userBtn = document.getElementById('user-menu-btn');
  if (userBtn) {
    const hideUser = !p;
    userBtn.hidden = hideUser;
    userBtn.classList.toggle('hidden', hideUser);
    userBtn.classList.toggle('!hidden', hideUser);
  }
  if (p) {
    const init = (p.display_name || p.username || 'U').trim().slice(0, 2).toUpperCase();
    document.getElementById('user-avatar-initials').textContent = init;
    const railAv = document.getElementById('rail-user-avatar');
    if (railAv) railAv.textContent = init;
    document.getElementById('user-menu-label').textContent = p.username || p.display_name;
    document.getElementById('user-popover-name').textContent = p.display_name || p.username;
    document.getElementById('user-popover-role').textContent = role;
    document.getElementById('user-popover-meta').textContent = `dept=${p.dept || 'general'} · L${p.security_clearance ?? 0} · tenant=${p.tenant_id || 'default'}`;
  }

  const apiKeyBtn = document.getElementById('apikey-btn');
  if (apiKeyBtn) {
    const hideKeys = !p || role === 'guest';
    apiKeyBtn.hidden = hideKeys;
    apiKeyBtn.classList.toggle('!hidden', hideKeys);
  }
  const logoutBtn = document.getElementById('logout-btn');
  if (logoutBtn) {
    const hideLogout = !p;
    logoutBtn.hidden = hideLogout;
    logoutBtn.classList.toggle('!hidden', hideLogout);
  }
  const ragUploadBtn = document.getElementById('rag-upload-btn');
  if (ragUploadBtn) {
    const canUpload = Boolean(p && ['engineer', 'oncall_admin', 'platform_admin'].includes(role));
    ragUploadBtn.hidden = !canUpload;
  }
  const allowMcp = Boolean(STATE.policy?.allow_external_mcp_user);
  document.getElementById('add-mcp-page-btn')?.classList.toggle('hidden', !allowMcp);
  const canAdmin = Boolean(STATE.policy?.allow_admin_observability);
  for (const adminId of ['nav-admin-link', 'rail-admin-link']) {
    const adminLink = document.getElementById(adminId);
    if (adminLink) {
      adminLink.hidden = !canAdmin;
      adminLink.classList.toggle('hidden', !canAdmin);
      adminLink.classList.toggle('!hidden', !canAdmin);
    }
  }
  const menuAdminLink = document.getElementById('menu-admin-link');
  if (menuAdminLink) menuAdminLink.hidden = !canAdmin;

  if (data.quota) updateQuotaInspector(data.quota);
}

export function updateQuotaInspector(q) {
  const used = Number(q.user_used || 0);
  const lim = Number(q.user_limit || 10000000);
  const pct = Math.min(100, Math.round((used / Math.max(1, lim)) * 100));
  const widthStr = `${Math.max(2, pct)}%`;
  const usedStr = `今日已用 ${used.toLocaleString()} tok`;
  const limStr = lim >= 1000000 ? `限额 ${(lim / 1000000).toFixed(lim % 1000000 === 0 ? 0 : 1)}M` : `限额 ${Math.round(lim / 1000)}k`;
  document.getElementById('quota-bar').style.width = widthStr;
  document.getElementById('quota-used-text').textContent = usedStr;
  document.getElementById('quota-limit-text').textContent = limStr;
}

export async function onIdentitySwitch(username) {
  try { sessionStorage.setItem('boardops_explicit_demo_user', username); } catch (_) {}
  hidePopoverSafe('user-menu-popover');
  abortActiveStreamLocally({ cancelServer: true });
  const resp = await apiFetch('/auth/demo-switch', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ username }),
  });
  if (!resp.ok) {
    const err = await safeJson(resp, {});
    showToast(`切换身份失败：${formatApiError(err, resp.status)}`, 'error');
    return;
  }
  const data = await safeJson(resp, {});
  resetUserWorkspaceUiState({ cancelServer: false });
  applyAuthState(data);
  await reloadPluginsAndSessions();
  showToast(`已切换身份为 ${data.principal?.username || username}`, 'info');
}

export async function logoutSession() {
  hidePopoverSafe('user-menu-popover');
  try { sessionStorage.removeItem('boardops_explicit_demo_user'); } catch (_) {}
  resetUserWorkspaceUiState({ cancelServer: true });
  await apiFetch('/auth/logout', { method: 'POST' }).catch(() => {});
  STATE.principal = null;
  STATE.policy = null;
  for (const id of ['user-menu-btn', 'logout-btn', 'apikey-btn']) {
    const el = document.getElementById(id);
    if (el) {
      el.hidden = true;
      el.classList.add('!hidden');
    }
  }
  document.getElementById('login-pass').value = '';
  document.getElementById('login-err').textContent = '';
  if (STATE.authMode === 'required') {
    document.getElementById('login-modal').classList.remove('hidden');
  } else {
    location.reload();
  }
}

export async function submitLogin() {
  const username = document.getElementById('login-user').value.trim();
  const password = document.getElementById('login-pass').value;
  const errEl = document.getElementById('login-err');
  const submitBtn = document.querySelector('#login-form button[type="submit"]');
  errEl.textContent = '';
  if (submitBtn) submitBtn.disabled = true;
  try {
    const resp = await apiFetch('/auth/login', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ username, password }),
    });
    const data = await safeJson(resp, {});
    if (!resp.ok) {
      errEl.textContent = formatApiError(data, resp.status);
      return;
    }
    document.getElementById('login-pass').value = '';
    document.getElementById('login-modal').classList.add('hidden');
    resetUserWorkspaceUiState({ cancelServer: false });
    applyAuthState(data);
    await bootstrapAfterAuth();
  } catch (err) {
    errEl.textContent = `登录请求异常：${err?.message || '网络错误'}`;
  } finally {
    if (submitBtn) submitBtn.disabled = false;
  }
}

// ==================== 插件、MCP、动态槽位与会话列表渲染 ====================
export async function reloadPluginsAndSessions() {
  const [pluginsRes, sessRes] = await Promise.all([
    apiFetch('/plugins').then(r => (r.ok ? safeJson(r, { plugins: [], default_enabled: [], runtime_mcp_servers: [] }) : { plugins: [], default_enabled: [], runtime_mcp_servers: [] })).catch(() => ({ plugins: [], default_enabled: [], runtime_mcp_servers: [] })),
    apiFetch('/chat/sessions').then(r => (r.ok ? safeJson(r, []) : [])).catch(() => []),
  ]);
  STATE.plugins = pluginsRes.plugins || [];
  STATE.builtinConfigs = pluginsRes.builtin_configs || [];
  STATE.pluginConfigs = pluginsRes.plugin_configs || {};
  STATE.disabledTools = Array.isArray(pluginsRes.disabled_tools) ? pluginsRes.disabled_tools : [];
  STATE.savedDefaultEnabled = Array.isArray(pluginsRes.saved_default_enabled) ? pluginsRes.saved_default_enabled : null;
  STATE.settingsRevision = Number(pluginsRes.settings_revision || 0);
  STATE.runtimeMcps = pluginsRes.runtime_mcp_servers || [];
  STATE.enabledPlugins = [...(pluginsRes.default_enabled || STATE.plugins.filter(p => p.permitted !== false).map(p => p.name))];
  STATE.sessions = Array.isArray(sessRes) ? sessRes : [];
  renderBuiltinConfigList();
  renderPlugins();
  renderRuntimeMcps();
  renderToolsSummaryBadges();
  renderInspectorConstraints();
  renderDynamicComposerSlots();
  renderDynamicStartersAndSlash();
  renderSessionList();
  if (STATE.activePluginDetail) renderPluginDetailView();
}

export async function bootstrap() {
  syncSidebarAria();
  setupPopoverAnchorFallbacks();
  setupInspectorResize();
  setupDialogClosedByFallback();
  const authed = await ensureAuthenticated();
  if (!authed) return;
  await bootstrapAfterAuth();
}

export async function bootstrapAfterAuth() {
  const [healthRes, modelsRes, scenRes, presetRes] = await Promise.all([
    apiFetch('/health').then(r => safeJson(r, {})).catch(() => ({})),
    apiFetch('/models').then(r => (r.ok ? safeJson(r, { models: [] }) : { models: [] })).catch(() => ({ models: [] })),
    apiFetch('/sim/scenarios').then(r => safeJson(r, [])).catch(() => []),
    apiFetch('/multimodal/presets').then(r => safeJson(r, [])).catch(() => []),
  ]);

  const instId = healthRes.instance_id || 'api-local';
  document.getElementById('insp-instance-pill').textContent = instId;
  const kbStr = 'v' + (healthRes.kb_version || 1);
  document.getElementById('kv-kbv').textContent = kbStr;
  const sbKb = document.getElementById('sidebar-kb-badge');
  if (sbKb) sbKb.textContent = `KB ${kbStr}`;
  const modeDesc = healthRes.demo_mode
    ? '四类离线日志巡检 · 测试与现网问题定位 · 主备区受控换包'
    : `分布式私有化节点 ${instId} · 四类日志巡检 / 问题定位 / 主备区受控换包`;
  document.getElementById('welcome-status-text').textContent = modeDesc;

  populateModelPicker(modelsRes);
  renderPresetMenuPopover();

  STATE.scenarios = Array.isArray(scenRes) ? scenRes : [];
  const scenList = document.getElementById('scenario-list');
  if (scenList) {
    scenList.innerHTML = STATE.scenarios.length ? `
      <div class="px-2 pt-1 text-[10px] text-slate-400">注入仿真故障场景</div>
      ${STATE.scenarios.slice(0, 8).map(sc => `
        <button type="button" data-scenario-id="${esc(sc.scenario_id)}" class="attach-scenario-btn dsh-menu-item">
          <span class="font-mono text-[11px] truncate">${esc(sc.scenario_id)}</span>
          <span class="text-[10px] text-slate-400 font-mono shrink-0">${esc(sc.raw_event_count)}条</span>
        </button>
      `).join('')}
    ` : '';
  }
  STATE.presets = Array.isArray(presetRes) ? presetRes : [];
  const presetList = document.getElementById('preset-diagram-list');
  if (presetList) {
    presetList.innerHTML = STATE.presets.length ? `
      <div class="px-2 pt-1 text-[10px] text-slate-400">内置 TI 时序图</div>
      ${STATE.presets.map(pr => `
        <button type="button" data-preset-id="${esc(pr.preset_id)}" class="attach-preset-btn dsh-menu-item">
          <span class="text-[11px] truncate">${esc(pr.title)}</span>
          <span class="text-[10px] text-slate-400 font-mono shrink-0">图谱</span>
        </button>
      `).join('')}
    ` : '';
  }

  syncChatEmptyLayout();
  syncComposerActionButtons();
  resetContextTelemetryUI();
  await reloadPluginsAndSessions();
  refreshSiteOpsData();
}

// ==================== DSH 风格主视图切换 & 站级实时态势面板 ====================
export function syncChatEmptyLayout() {
  const viewChat = document.getElementById('view-chat');
  const welcome = document.getElementById('welcome-view');
  if (!viewChat || !welcome) return;
  const isEmpty = !welcome.classList.contains('hidden');
  viewChat.dataset.chatEmpty = isEmpty ? 'true' : 'false';
}

export function switchMainView(viewName = 'chat') {
  const allowed = new Set(['chat', 'plugins', 'site-ops']);
  const next = allowed.has(viewName) ? viewName : 'chat';
  STATE.activeMainView = next;
  for (const v of allowed) {
    const panel = document.getElementById(`view-${v}`);
    if (panel) panel.hidden = v !== next;
  }
  document.querySelectorAll('.sidebar-nav-item[data-main-view]').forEach(btn => {
    const active = btn.dataset.mainView === next;
    btn.classList.toggle('is-active', active);
    if (active) btn.setAttribute('aria-current', 'page');
    else btn.removeAttribute('aria-current');
  });
  if (next === 'plugins') {
    closePluginDetail();
    renderBuiltinConfigList();
    renderPlugins();
    renderRuntimeMcps();
    renderDynamicStartersAndSlash();
    const pCache = document.getElementById('plugins-cache-toggle');
    const uCache = document.getElementById('cache-toggle');
    if (pCache && uCache) pCache.checked = uCache.checked;
  } else if (next === 'site-ops') {
    refreshSiteOpsData();
  } else {
    syncChatEmptyLayout();
  }
  updateSessionContextBar();
  if (window.innerWidth < 768) {
    toggleLeftSidebar(false);
  }
}

export function switchPluginsSubtab(tabName = 'installed') {
  const next = tabName === 'commands' ? 'commands' : 'installed';
  STATE.pluginsSubtab = next;
  const pInstalled = document.getElementById('plugins-panel-installed');
  const pCommands = document.getElementById('plugins-panel-commands');
  const tInstalled = document.getElementById('plugins-tab-installed');
  const tCommands = document.getElementById('plugins-tab-commands');
  if (pInstalled) pInstalled.hidden = next !== 'installed';
  if (pCommands) pCommands.hidden = next !== 'commands';
  for (const [key, btn] of [['installed', tInstalled], ['commands', tCommands]]) {
    if (!btn) continue;
    const on = key === next;
    btn.classList.toggle('bg-white', on);
    btn.classList.toggle('text-slate-900', on);
    btn.classList.toggle('shadow-xs', on);
    btn.classList.toggle('text-slate-500', !on);
  }
}

export function getPluginIconTileHtml(pluginName) {
  const n = String(pluginName || '');
  if (n.includes('diagnostics')) {
    return '<span class="w-10 h-10 rounded-xl bg-white border border-slate-200/80 shadow-xs inline-flex items-center justify-center text-blue-600 shrink-0"><svg class="w-5 h-5" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.65" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M4 17l6-6-6-6M12 19h8" /></svg></span>';
  }
  if (n.includes('oam')) {
    return '<span class="w-10 h-10 rounded-xl bg-white border border-slate-200/80 shadow-xs inline-flex items-center justify-center text-amber-600 shrink-0"><svg class="w-5 h-5" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.65" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="2" y="3" width="20" height="6" rx="1.5" /><rect x="2" y="15" width="20" height="6" rx="1.5" /><path d="M6 6h.01M6 18h.01M12 9v6" /></svg></span>';
  }
  if (n.includes('rag')) {
    return '<span class="w-10 h-10 rounded-xl bg-white border border-slate-200/80 shadow-xs inline-flex items-center justify-center text-emerald-600 shrink-0"><svg class="w-5 h-5" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.65" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M4 19.5A2.5 2.5 0 0 1 6.5 17H20" /><path d="M6.5 2H20v20H6.5A2.5 2.5 0 0 1 4 19.5v-15A2.5 2.5 0 0 1 6.5 2z" /></svg></span>';
  }
  return '<span class="w-10 h-10 rounded-xl bg-white border border-slate-200/80 shadow-xs inline-flex items-center justify-center text-slate-700 shrink-0"><svg class="w-5 h-5" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.65" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="9" /><path d="M12 8v8M8 12h8" /></svg></span>';
}

export async function refreshSiteOpsData() {
  if (!STATE.principal) return;
  const [topoRes, bundlesRes, ticketsRes] = await Promise.all([
    apiFetch('/oam/topology').then(r => (r.ok ? safeJson(r, null) : null)).catch(() => null),
    apiFetch('/oam/logs/bundles').then(r => (r.ok ? safeJson(r, []) : [])).catch(() => []),
    apiFetch('/oam/tickets').then(r => (r.ok ? safeJson(r, []) : [])).catch(() => []),
  ]);
  STATE.oamTopology = topoRes;
  STATE.oamBundles = Array.isArray(bundlesRes) ? bundlesRes : [];
  STATE.oamTickets = Array.isArray(ticketsRes) ? ticketsRes : [];
  populateSiteContextPicker();
  renderSiteOpsView();
}

export function populateSiteContextPicker() {
  const lbl = document.getElementById('site-context-label');
  const pop = document.getElementById('site-context-popover');
  const siteId = STATE.oamTopology?.data?.site_id || 'SITE-CD-LAB-01';
  if (lbl) lbl.textContent = `${siteId} · 快捷上下文`;
  if (!pop) return;
  const parts = [];
  if (STATE.oamBundles.length) {
    parts.push('<div class="px-2 pt-1 pb-0.5 text-[10px] font-semibold uppercase tracking-wider text-slate-400">现网四类离线日志巡检包</div>');
    for (const b of STATE.oamBundles) {
      const prompt = `/inspect ${b.bundle_id} 请解析四类日志并输出隐患巡检报告`;
      parts.push(`
        <button type="button" role="menuitem" data-site-prompt="${esc(prompt)}" class="site-context-item dsh-menu-item">
          <span class="truncate">日志巡检 · <code class="font-mono text-slate-900">${esc(b.bundle_id)}</code></span>
          <span class="text-[10px] text-slate-400 shrink-0">/inspect</span>
        </button>
      `);
    }
  }
  if (STATE.oamTickets.length) {
    parts.push('<div class="px-2 pt-2 pb-0.5 text-[10px] font-semibold uppercase tracking-wider text-slate-400 border-t border-slate-100 mt-1">测试与现网问题单定位</div>');
    for (const t of STATE.oamTickets) {
      const prompt = `/triage ${t.ticket_id} 请联合离线日志、站级 OAM 与主备版本完成根因定界`;
      parts.push(`
        <button type="button" role="menuitem" data-site-prompt="${esc(prompt)}" class="site-context-item dsh-menu-item">
          <span class="truncate">问题单 · <code class="font-mono text-slate-900">${esc(t.ticket_id)}</code> (${esc(t.target_module)})</span>
          <span class="text-[10px] text-slate-400 shrink-0">/triage</span>
        </button>
      `);
    }
  }
  parts.push('<div class="px-2 pt-2 pb-0.5 text-[10px] font-semibold uppercase tracking-wider text-slate-400 border-t border-slate-100 mt-1">站级 OAM 控制面与换包</div>');
  parts.push(`
    <button type="button" role="menuitem" data-site-prompt="/oam DSP TOPO 请查询整站 BBU-HUB-RRU 拓扑、在线状态与 WebLMT 并发维护会话池" class="site-context-item dsh-menu-item">
      <span class="truncate">站级查询 · 整站拓扑与会话池</span>
      <span class="text-[10px] text-slate-400 shrink-0">/oam</span>
    </button>
    <button type="button" role="menuitem" data-site-prompt="/upgrade 请检查 HUB-01 的主备区版本，列出可用正式版本包并规划安全备区换包流程" class="site-context-item dsh-menu-item">
      <span class="truncate">主备换包 · HUB-01 备区升级演练</span>
      <span class="text-[10px] text-slate-400 shrink-0">/upgrade</span>
    </button>
  `);
  pop.innerHTML = parts.join('');
}

export function renderSiteOpsView() {
  const topoGrid = document.getElementById('site-topo-grid');
  const bundlesBox = document.getElementById('site-bundles-list');
  const ticketsBox = document.getElementById('site-tickets-list');
  const poolPill = document.getElementById('site-pool-pill');
  const siteIdPill = document.getElementById('site-id-pill');
  const siteDot = document.getElementById('sidebar-site-dot');

  const data = STATE.oamTopology?.data || {};
  const nodes = Array.isArray(data.topology) ? data.topology : [];
  const pool = STATE.oamTopology?.session_pool || {};

  if (siteIdPill && data.site_id) siteIdPill.textContent = data.site_id;
  if (poolPill) {
    const activeCnt = pool.active_count ?? 0;
    const maxCnt = pool.max_sessions ?? 3;
    poolPill.textContent = `WebLMT 槽位 ${activeCnt}/${maxCnt}`;
  }
  if (siteDot && nodes.length) {
    const hasDegraded = nodes.some(n => String(n.status || '').toUpperCase() === 'DEGRADED');
    const hasWarn = nodes.some(n => String(n.status || '').toUpperCase() === 'WARNING');
    siteDot.className = `w-1.5 h-1.5 rounded-full shrink-0 ${hasDegraded ? 'bg-rose-500' : (hasWarn ? 'bg-amber-400' : 'bg-emerald-500')}`;
  }

  if (topoGrid) {
    if (!nodes.length) {
      topoGrid.innerHTML = '<div class="p-4 rounded-2xl border border-slate-200/80 bg-slate-50 text-xs text-slate-400">当前角色暂未获取到站级拓扑数据。</div>';
    } else {
      topoGrid.innerHTML = nodes.map(n => {
        const st = String(n.status || 'ONLINE').toUpperCase();
        const dotCls = st === 'ONLINE' ? 'bg-emerald-500' : (st === 'WARNING' ? 'bg-amber-500' : 'bg-rose-500');
        const badgeCls = st === 'ONLINE'
          ? 'bg-emerald-50 text-emerald-700 border-emerald-200/80'
          : (st === 'WARNING' ? 'bg-amber-50 text-amber-700 border-amber-200/80' : 'bg-rose-50 text-rose-700 border-rose-200/80');
        const modId = esc(n.module_id || '--');
        const parentStr = n.parent ? `上联 ${esc(n.parent)}` : '整站根控节点';
        const childStr = (n.children || []).length ? `下联 ${esc(n.children.join(', '))}` : '终端射频单元';
        return `
          <div class="p-4 rounded-2xl border border-slate-200/90 bg-white hover:border-slate-300 transition flex flex-col justify-between gap-3 h-full">
            <div class="flex items-start justify-between gap-2">
              <div class="min-w-0">
                <div class="flex items-center gap-1.5">
                  <span class="w-2 h-2 rounded-full ${dotCls} shrink-0"></span>
                  <span class="font-mono font-semibold text-sm text-slate-900">${modId}</span>
                  <span class="px-1.5 py-0.5 rounded bg-slate-100 text-slate-500 font-mono text-[10px]">${esc(n.module_type || '')}</span>
                </div>
                <div class="text-[11px] text-slate-500 mt-1">${parentStr} · ${childStr}</div>
              </div>
              <span class="px-2 py-0.5 rounded-md border text-[10px] font-mono font-medium shrink-0 ${badgeCls}">${esc(st)}</span>
            </div>
            <div class="flex items-center justify-between pt-2 border-t border-slate-100 text-[11px]">
              <span class="font-mono text-slate-600">主区 <strong class="text-slate-900">${esc(n.active_version || '--')}</strong></span>
              <div class="flex items-center gap-1.5">
                <button type="button" data-site-prompt="${esc(`/oam 请查询 ${n.module_id} 的运行状态(DSP MODSTAT)、光口链路(DSP OPTLINK)及调试回显`)}" class="site-ops-run-btn px-2 py-1 rounded-lg bg-slate-100 hover:bg-slate-200 text-slate-700 font-medium transition">查状态</button>
                <button type="button" data-site-prompt="${esc(`/upgrade 请先查看 ${n.module_id} 的主备区版本与健康状态，给出安全备区升级建议`)}" class="site-ops-run-btn px-2 py-1 rounded-lg bg-slate-900 hover:bg-slate-800 text-white font-medium transition">主备区</button>
              </div>
            </div>
          </div>
        `;
      }).join('');
    }
  }

  if (bundlesBox) {
    bundlesBox.innerHTML = STATE.oamBundles.length ? STATE.oamBundles.map(b => `
      <div class="p-4 rounded-2xl border border-slate-200/90 bg-white hover:border-slate-300 transition space-y-2.5">
        <div class="flex items-center justify-between gap-2">
          <span class="font-mono text-xs font-semibold text-slate-900 truncate">${esc(b.bundle_id)}</span>
          <button type="button" data-site-prompt="${esc(`/inspect ${b.bundle_id} 请解析全部四类离线日志，识别内存/时钟/光口异常并生成巡检结论`)}" class="site-ops-run-btn px-2.5 py-1 rounded-lg bg-slate-900 hover:bg-slate-800 text-white text-[11px] font-medium shrink-0 transition">发起巡检</button>
        </div>
        <div class="flex flex-wrap gap-1.5">
          ${(b.files || []).map(f => `<span class="px-2 py-0.5 rounded-md bg-slate-100 text-slate-600 font-mono text-[10px]">${esc(f)}</span>`).join('')}
        </div>
      </div>
    `).join('') : '<div class="p-4 rounded-2xl border border-slate-200/80 bg-slate-50 text-xs text-slate-400">暂无内置离线日志包。</div>';
  }

  if (ticketsBox) {
    ticketsBox.innerHTML = STATE.oamTickets.length ? STATE.oamTickets.map(t => `
      <div class="p-4 rounded-2xl border border-slate-200/90 bg-white hover:border-slate-300 transition space-y-2">
        <div class="flex items-center justify-between gap-2">
          <div class="flex items-center gap-1.5 min-w-0">
            <span class="font-mono text-xs font-semibold text-slate-900">${esc(t.ticket_id)}</span>
            <span class="px-1.5 py-0.5 rounded bg-slate-100 text-slate-600 font-mono text-[10px]">${esc(t.target_module)} · ${esc(t.reported_version)}</span>
          </div>
          <button type="button" data-site-prompt="${esc(`/triage ${t.ticket_id} 请关联四类日志、站级 OAM 只读脚本与知识库版本说明输出定位报告`)}" class="site-ops-run-btn px-2.5 py-1 rounded-lg bg-slate-900 hover:bg-slate-800 text-white text-[11px] font-medium shrink-0 transition">定位取证</button>
        </div>
        <div class="text-xs text-slate-600 leading-relaxed">${esc(t.title)}</div>
        <div class="text-[10px] text-slate-400 font-mono">来源：${esc(t.source || '反馈单')} · 日志包 ${esc(t.log_bundle_id || '--')}</div>
      </div>
    `).join('') : '<div class="p-4 rounded-2xl border border-slate-200/80 bg-slate-50 text-xs text-slate-400">暂无内置问题单。</div>';
  }
}

export function renderToolsSummaryBadges() {
  const pCount = STATE.enabledPlugins.length;
  const mCount = STATE.runtimeMcps.length;
  const sb = document.getElementById('sidebar-tools-summary');
  if (sb) sb.textContent = mCount > 0 ? `${pCount} 插件 · ${mCount} 外部 MCP` : `${pCount} 个已启用插件`;
  const sbCnt = document.getElementById('sidebar-plugin-count');
  if (sbCnt) sbCnt.textContent = String(pCount + mCount);
}

export function getPermissionPresetMeta(preset = STATE.permissionPreset) {
  if (preset === 'readonly_patrol') {
    return {
      label: '只读巡检模式',
      pillText: '当前模式：只读巡检模式（写工具已自动屏蔽）',
      pillCls: 'bg-amber-50 text-amber-800 border border-amber-200/80',
      notice: '当前处于「只读巡检模式」：全部写操作与设备变更工具已确定性屏蔽，仅放行只读取证与知识检索。',
    };
  }
  if (preset === 'lab_auto_review') {
    return {
      label: '台架自动审查',
      pillText: '当前模式：台架自动审查（工作区低危自动放行）',
      pillCls: 'bg-emerald-50 text-emerald-700 border border-emerald-200/80',
      notice: '当前处于「台架自动审查模式」：隔离工作区报告写入低危放行，设备换包与变更仍强制人工审批。',
    };
  }
  return {
    label: '受控运维模式',
    pillText: '当前模式：受控运维模式（写操作审批）',
    pillCls: 'bg-slate-100 text-slate-600',
    notice: '',
  };
}

export function getToolPresetPolicy(tool, preset = STATE.permissionPreset) {
  if (!tool?.is_write) {
    return { blocked: false, label: '只读直通', cls: 'bg-blue-50 text-blue-700' };
  }
  if (preset === 'readonly_patrol') {
    return { blocked: true, label: '只读巡检已拦截', cls: 'bg-rose-50 text-rose-700 border border-rose-200/80' };
  }
  if (
    preset === 'lab_auto_review'
    && (Boolean(tool.lab_auto_review_safe) || tool.short_name === 'write_workspace_file' || tool.short_name === 'generate_debug_cli_patch')
  ) {
    return { blocked: false, label: '台架自动放行', cls: 'bg-emerald-50 text-emerald-700' };
  }
  return { blocked: false, label: '写操作需审批', cls: 'bg-amber-50 text-amber-700' };
}

export async function savePluginSettings(patch, successMsg = '插件配置已持久化保存') {
  const payload = { ...patch, expected_revision: STATE.settingsRevision };
  const resp = await apiFetch('/plugins/settings', {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  }).catch(() => null);
  if (!resp) {
    showToast('保存插件配置失败：网络异常', 'error');
    return false;
  }
  if (resp.status === 409) {
    showToast('配置已被其他窗口更新，正在同步最新版本…', 'info', 2800);
    await reloadPluginsAndSessions();
    return false;
  }
  const data = await safeJson(resp, {});
  if (!resp.ok) {
    showToast(`保存配置失败：${formatApiError(data, resp.status)}`, 'error');
    return false;
  }
  STATE.settingsRevision = Number(data.revision || STATE.settingsRevision + 1);
  STATE.pluginConfigs = data.plugin_configs || STATE.pluginConfigs;
  STATE.disabledTools = Array.isArray(data.disabled_tools) ? data.disabled_tools : STATE.disabledTools;
  if (Array.isArray(data.default_enabled_plugins)) {
    STATE.savedDefaultEnabled = data.default_enabled_plugins;
  }
  for (const sec of STATE.builtinConfigs) {
    if (STATE.pluginConfigs[sec.id]) sec.values = { ...STATE.pluginConfigs[sec.id] };
  }
  for (const p of STATE.plugins) {
    if (STATE.pluginConfigs[p.name]) p.config_values = { ...STATE.pluginConfigs[p.name] };
  }
  renderBuiltinConfigList();
  renderPlugins();
  renderToolsSummaryBadges();
  renderInspectorConstraints();
  if (STATE.activePluginDetail) renderPluginDetailView();
  if (successMsg) showToast(successMsg, 'success', 2200);
  return true;
}

export function renderBuiltinConfigList() {
  const box = document.getElementById('builtin-config-list');
  if (!box) return;
  if (!STATE.builtinConfigs.length) {
    box.innerHTML = '<div class="px-3.5 py-2.5 text-xs text-slate-400">暂无内置内核可配置项</div>';
    return;
  }
  box.innerHTML = STATE.builtinConfigs.map(sec => {
    const v = STATE.pluginConfigs[sec.id] || sec.values || {};
    const summary = sec.id === 'harness'
      ? `最多 ${v.max_agent_steps ?? 8} 步 · Spill 溢出 ${v.spill_max_inline_chars ?? 8000} 字 · 自动压缩 ${v.auto_compact_trigger_pct ?? 82}% · 默认超时 ${v.default_tool_timeout_sec ?? 30}s`
      : sec.subtitle;
    return `
      <button type="button" data-open-builtin="${esc(sec.id)}" class="builtin-config-open-btn w-full flex items-center justify-between gap-4 px-3.5 py-3 rounded-2xl hover:bg-slate-100/80 transition text-left">
        <div class="flex items-center gap-3.5 min-w-0">
          <span class="w-10 h-10 rounded-xl bg-white border border-slate-200/80 shadow-xs inline-flex items-center justify-center text-slate-700 shrink-0">
            <svg class="w-5 h-5" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="3" /><path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 1 1-2.83 2.83l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 1 1-4 0v-.09A1.65 1.65 0 0 0 9 19.4a1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 1 1-2.83-2.83l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 1 1 0-4h.09A1.65 1.65 0 0 0 4.6 9a1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 1 1 2.83-2.83l.06.06a1.65 1.65 0 0 0 1.82.33H9a1.65 1.65 0 0 0 1-1.51V3a2 2 0 1 1 4 0v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 1 1 2.83 2.83l-.06.06a1.65 1.65 0 0 0-.33 1.82V9c.26.6.85 1 1.51 1H21a2 2 0 1 1 0 4h-.09a1.65 1.65 0 0 0-1.51 1z" /></svg>
          </span>
          <div class="min-w-0">
            <div class="flex items-center gap-2 flex-wrap">
              <span class="text-sm font-semibold text-slate-900">${esc(sec.title)}</span>
              <span class="px-1.5 py-0.5 text-[10px] font-medium bg-slate-100 text-slate-600 rounded">内置内核</span>
            </div>
            <p class="text-xs text-slate-500 mt-0.5 line-clamp-2 leading-relaxed">${esc(summary)}</p>
          </div>
        </div>
        <span class="text-slate-400 text-sm shrink-0">›</span>
      </button>
    `;
  }).join('');
}

export function openPluginDetail(kind, id) {
  STATE.activePluginDetail = { kind, id };
  const listView = document.getElementById('plugins-list-view');
  const detailView = document.getElementById('plugin-detail-view');
  if (listView) listView.hidden = true;
  if (detailView) detailView.hidden = false;
  renderPluginDetailView();
}

export function closePluginDetail() {
  STATE.activePluginDetail = null;
  const listView = document.getElementById('plugins-list-view');
  const detailView = document.getElementById('plugin-detail-view');
  if (listView) listView.hidden = false;
  if (detailView) detailView.hidden = true;
}

export function collectPluginConfigFormValues(form) {
  const values = {};
  if (!form) return values;
  form.querySelectorAll('input[name]').forEach(inp => {
    const key = inp.name;
    const ftype = inp.dataset.fieldType;
    values[key] = ftype === 'boolean' ? Boolean(inp.checked) : Number(inp.value);
  });
  return values;
}

export function syncPluginConfigFormDirty(form) {
  if (!form) return;
  const saveBtn = form.querySelector('.plugin-save-btn');
  if (!saveBtn) return;
  const currentJson = JSON.stringify(collectPluginConfigFormValues(form));
  const isDirty = currentJson !== (form.dataset.initialJson || '');
  saveBtn.disabled = !isDirty;
  const hintEl = form.querySelector('.plugin-dirty-hint');
  if (hintEl) {
    hintEl.textContent = isDirty
      ? '检测到未保存更改，点击「保存配置」持久化写入（带 revision 乐观锁）。'
      : '配置已与持久化版本同步；修改参数后可点击保存。';
  }
}

export function initPluginConfigFormDirtyState() {
  const form = document.getElementById('plugin-detail-config-form');
  if (!form) return;
  form.dataset.initialJson = JSON.stringify(collectPluginConfigFormValues(form));
  syncPluginConfigFormDirty(form);
}

export function renderPluginDetailView() {
  const body = document.getElementById('plugin-detail-body');
  const revPill = document.getElementById('plugin-detail-rev-pill');
  if (revPill) revPill.textContent = `config rev ${STATE.settingsRevision}`;
  if (!body || !STATE.activePluginDetail) return;

  const { kind, id } = STATE.activePluginDetail;
  const presetMeta = getPermissionPresetMeta();
  const disabledSet = new Set(STATE.disabledTools || []);

  if (kind === 'builtin') {
    const sec = STATE.builtinConfigs.find(x => x.id === id);
    if (!sec) { closePluginDetail(); return; }
    const vals = STATE.pluginConfigs[sec.id] || sec.values || {};
    const fieldsHtml = (sec.fields || []).map(f => renderConfigFieldRow(f, vals[f.key] ?? f.default)).join('');
    body.innerHTML = `
      <div class="flex items-start justify-between gap-4 pb-4 border-b border-slate-200/80">
        <div>
          <div class="flex items-center gap-2">
            <h3 class="text-xl font-semibold text-slate-900">${esc(sec.title)}</h3>
            <span class="px-2 py-0.5 text-[10px] font-mono bg-slate-100 text-slate-600 rounded">${esc(sec.id)}</span>
          </div>
          <p class="text-xs text-slate-500 mt-1">${esc(sec.subtitle || '')}</p>
        </div>
      </div>
      <form id="plugin-detail-config-form" data-section-id="${esc(sec.id)}" class="space-y-4">
        <div class="card p-4 space-y-4">${fieldsHtml}</div>
        <div class="flex items-center justify-between gap-3">
          <span class="plugin-dirty-hint text-[11px] text-slate-400">配置已与持久化版本同步；修改参数后可点击保存。</span>
          <button type="submit" disabled class="plugin-save-btn px-4 py-2 rounded-xl bg-slate-900 hover:bg-slate-800 disabled:opacity-40 disabled:cursor-not-allowed text-white text-xs font-medium shadow-xs transition shrink-0">保存配置</button>
        </div>
      </form>
    `;
    initPluginConfigFormDirtyState();
    return;
  }

  const p = STATE.plugins.find(x => x.name === id);
  if (!p) { closePluginDetail(); return; }
  const permitted = p.permitted !== false;
  const checked = permitted && STATE.enabledPlugins.includes(p.name);
  const isRO = p.access_mode === 'read-only';
  const vals = STATE.pluginConfigs[p.name] || p.config_values || {};
  const tools = Array.isArray(p.tool_descriptors) ? p.tool_descriptors : [];
  const writeBlockedCount = STATE.permissionPreset === 'readonly_patrol'
    ? tools.filter(t => t.is_write).length
    : 0;

  const fieldsHtml = (p.config_schema || []).map(f => renderConfigFieldRow(f, vals[f.key] ?? f.default)).join('');
  const toolsHtml = tools.length ? tools.map(t => {
    const pol = getToolPresetPolicy(t);
    const isDisabledByUser = disabledSet.has(t.full_name) || disabledSet.has(t.short_name);
    const effectiveOn = !pol.blocked && !isDisabledByUser;
    const rowTone = pol.blocked
      ? 'bg-slate-50 opacity-65'
      : (isDisabledByUser ? 'bg-slate-50/80 opacity-75' : 'bg-white');
    const concText = t.is_concurrency_safe ? '可并行' : '串行屏障';
    return `
      <div class="flex items-center justify-between gap-3 px-3.5 py-2.5 rounded-xl border border-slate-200/80 ${rowTone}">
        <div class="min-w-0">
          <div class="flex items-center gap-1.5 flex-wrap">
            <span class="font-mono text-xs font-semibold ${pol.blocked ? 'line-through text-slate-400' : 'text-slate-900'}">${esc(t.short_name)}</span>
            <span class="px-1.5 py-0.5 text-[10px] rounded ${pol.cls}">${esc(pol.label)}</span>
            <span class="px-1.5 py-0.5 text-[10px] font-mono bg-slate-100 text-slate-500 rounded">${concText} · ${esc(String(Math.round(Number(t.timeout_sec || 30))))}s</span>
          </div>
          ${t.description ? `<p class="text-[11px] text-slate-500 mt-0.5 line-clamp-2">${esc(t.description)}</p>` : ''}
        </div>
        <input type="checkbox" ${effectiveOn ? 'checked' : ''} ${(!permitted || pol.blocked) ? 'disabled' : ''} data-tool-full="${esc(t.full_name)}" class="plugin-tool-toggle-cb dsh-switch-input shrink-0" title="${pol.blocked ? '当前只读巡检模式已屏蔽该写工具' : '开关此单个工具（持久化保存）'}" />
      </div>
    `;
  }).join('') : '<div class="text-xs text-slate-400">该插件未注册独立工具。</div>';

  const metaChips = [
    ...(p.skills || []).map(s => `<span class="px-2 py-1 rounded-lg bg-slate-50 border border-slate-200/80 text-[11px] font-mono text-slate-700" title="${esc(s.description || '')}">Skill · ${esc(s.name)}</span>`),
    ...(p.rules || []).map(r => `<span class="px-2 py-1 rounded-lg bg-slate-50 border border-slate-200/80 text-[11px] font-mono text-slate-700">Rule · ${esc(r.id)}</span>`),
    ...(p.hooks || []).map(h => `<span class="px-2 py-1 rounded-lg bg-emerald-50/70 border border-emerald-200/80 text-[11px] font-mono text-emerald-800">Hook · ${esc(h.id)} (${esc(h.event)})</span>`),
  ].join('');

  body.innerHTML = `
    <div class="flex items-start justify-between gap-4 pb-4 border-b border-slate-200/80 flex-wrap">
      <div class="flex items-start gap-3.5 min-w-0">
        ${getPluginIconTileHtml(p.name)}
        <div class="min-w-0">
          <div class="flex items-center gap-2 flex-wrap">
            <h3 class="text-xl font-semibold text-slate-900">${esc(p.display_name || p.name)}</h3>
            <span class="px-1.5 py-0.5 text-[10px] font-mono bg-slate-100 text-slate-600 rounded">v${esc(p.version || '5.3.0')}</span>
            <span class="px-1.5 py-0.5 text-[10px] font-medium rounded ${isRO ? 'bg-blue-50 text-blue-700' : 'bg-amber-50 text-amber-700'}">${isRO ? '只读' : '受控读写'}</span>
          </div>
          <p class="text-xs text-slate-500 mt-1">${esc(p.description || '')}</p>
        </div>
      </div>
      <label class="inline-flex items-center gap-2 text-xs text-slate-600 shrink-0 cursor-pointer">
        <span>默认启用</span>
        <input type="checkbox" ${checked ? 'checked' : ''} ${!permitted ? 'disabled' : ''} data-plugin-name="${esc(p.name)}" class="plugin-detail-enable-cb dsh-switch-input" />
      </label>
    </div>
    ${writeBlockedCount > 0 ? `<div class="px-3.5 py-2.5 rounded-xl bg-amber-50 border border-amber-200/80 text-xs text-amber-800">当前处于「${esc(presetMeta.label)}」：该插件下 <strong>${writeBlockedCount}</strong> 个写工具已被自动置灰拦截，切回受控运维模式后恢复审批放行。</div>` : ''}
    ${fieldsHtml ? `
      <form id="plugin-detail-config-form" data-section-id="${esc(p.name)}" class="space-y-3">
        <div class="text-xs font-semibold text-slate-500">插件参数配置</div>
        <div class="card p-4 space-y-4">${fieldsHtml}</div>
        <div class="flex items-center justify-between gap-3">
          <span class="plugin-dirty-hint text-[11px] text-slate-400">配置已与持久化版本同步；修改参数后可点击保存。</span>
          <button type="submit" disabled class="plugin-save-btn px-4 py-2 rounded-xl bg-slate-900 hover:bg-slate-800 disabled:opacity-40 disabled:cursor-not-allowed text-white text-xs font-medium shadow-xs transition shrink-0">保存配置</button>
        </div>
      </form>
    ` : ''}
    <div class="space-y-2.5">
      <div class="flex items-center justify-between">
        <span class="text-xs font-semibold text-slate-500">工具细粒度开关（${tools.length} 个工具）</span>
        <span class="text-[11px] text-slate-400">可单独停用高危或噪音工具，实时生效并持久化</span>
      </div>
      <div class="space-y-1.5">${toolsHtml}</div>
    </div>
    <div class="space-y-2">
      <div class="text-xs font-semibold text-slate-500">已注册 Skills / Rules / Hooks</div>
      <div class="flex flex-wrap gap-1.5">${metaChips || '<span class="text-xs text-slate-400">无</span>'}</div>
    </div>
  `;
  initPluginConfigFormDirtyState();
}

export function renderConfigFieldRow(f, currentVal) {
  if (f.type === 'boolean') {
    return `
      <label class="flex items-center justify-between gap-4 cursor-pointer">
        <div class="min-w-0">
          <div class="text-xs font-semibold text-slate-800">${esc(f.label)}</div>
          <div class="text-[11px] text-slate-500 mt-0.5">${esc(f.help || '')}</div>
        </div>
        <input type="checkbox" name="${esc(f.key)}" data-field-type="boolean" ${currentVal ? 'checked' : ''} class="dsh-switch-input shrink-0" />
      </label>
    `;
  }
  return `
    <div class="flex items-center justify-between gap-4 flex-wrap">
      <div class="min-w-0 flex-1">
        <div class="text-xs font-semibold text-slate-800">${esc(f.label)}</div>
        <div class="text-[11px] text-slate-500 mt-0.5">${esc(f.help || '')}</div>
      </div>
      <div class="inline-flex items-center gap-1.5 shrink-0">
        <input type="number" name="${esc(f.key)}" data-field-type="number" value="${esc(String(currentVal))}" min="${esc(String(f.min ?? 0))}" max="${esc(String(f.max ?? 999999))}" step="${esc(String(f.step ?? 1))}" class="w-24 px-2.5 py-1.5 rounded-lg border border-slate-200 bg-white text-xs font-mono text-slate-900 focus:outline-none focus:border-slate-400" />
        ${f.unit ? `<span class="text-[11px] text-slate-500 font-mono">${esc(f.unit)}</span>` : ''}
      </div>
    </div>
  `;
}

export function renderPlugins() {
  const pageBox = document.getElementById('plugin-page-list');
  if (pageBox) pageBox.innerHTML = '';
  const presetMeta = getPermissionPresetMeta();
  const presetPill = document.getElementById('plugins-preset-pill');
  if (presetPill) {
    presetPill.textContent = presetMeta.pillText;
    presetPill.className = `px-2.5 py-1 rounded-lg text-[11px] font-medium ${presetMeta.pillCls}`;
  }
  const disabledSet = new Set(STATE.disabledTools || []);

  for (const p of STATE.plugins) {
    const permitted = p.permitted !== false;
    const checked = permitted && STATE.enabledPlugins.includes(p.name);
    const isRO = p.access_mode === 'read-only';
    const writeCount = (p.write_tools || []).length;
    const writeBlocked = STATE.permissionPreset === 'readonly_patrol' && writeCount > 0;
    const toolList = Array.isArray(p.tool_descriptors) ? p.tool_descriptors : [];
    const disabledToolCnt = toolList.filter(t => disabledSet.has(t.full_name) || disabledSet.has(t.short_name)).length;
    const badgeCls = !permitted
      ? 'bg-slate-100 text-slate-500'
      : (writeBlocked ? 'bg-rose-50 text-rose-700' : (isRO ? 'bg-blue-50 text-blue-700' : 'bg-amber-50 text-amber-700'));
    const badgeText = !permitted
      ? '权限受限'
      : (writeBlocked ? `只读屏蔽 ${writeCount} 写工具` : (isRO ? '只读' : '受控读写'));

    if (pageBox) {
      const row = document.createElement('div');
      row.className = `flex items-center justify-between gap-3 px-3.5 py-3 rounded-2xl transition ${
        !permitted ? 'opacity-55' : 'hover:bg-slate-100/80'
      }`;
      row.innerHTML = `
        <button type="button" data-open-plugin="${esc(p.name)}" class="plugin-open-detail-btn flex-1 flex items-center gap-3.5 min-w-0 text-left">
          ${getPluginIconTileHtml(p.name)}
          <div class="min-w-0">
            <div class="flex items-center gap-2 flex-wrap">
              <span class="text-sm font-semibold text-slate-900">${esc(p.display_name || p.name)}</span>
              <span class="text-[10px] font-mono text-slate-400">${esc(p.name)}</span>
              <span class="px-1.5 py-0.5 text-[10px] font-medium rounded ${badgeCls}">${badgeText}</span>
              ${disabledToolCnt ? `<span class="px-1.5 py-0.5 text-[10px] font-mono bg-slate-100 text-slate-500 rounded">已禁用 ${disabledToolCnt} 工具</span>` : ''}
            </div>
            <p class="text-xs text-slate-500 mt-0.5 line-clamp-2 leading-relaxed">${esc(p.description || '')}</p>
            <div class="text-[10px] font-mono text-slate-400 mt-0.5">${toolList.length} Tools · ${(p.skills || []).length} Skills · ${(p.rules || []).length} Rules · ${(p.hooks || []).length} Hooks</div>
          </div>
        </button>
        <div class="flex items-center gap-2.5 shrink-0">
          <button type="button" data-open-plugin="${esc(p.name)}" class="plugin-open-detail-btn px-2 py-1 rounded-lg text-[11px] text-slate-500 hover:bg-white hover:text-slate-900 transition">配置 ›</button>
          <input type="checkbox" ${checked ? 'checked' : ''} ${!permitted ? 'disabled' : ''} data-plugin-name="${esc(p.name)}" class="plugin-toggle-cb dsh-switch-input shrink-0" />
        </div>
      `;
      pageBox.appendChild(row);
    }
  }
}

export function renderRuntimeMcps() {
  const pageBox = document.getElementById('runtime-mcp-page-list');
  if (!pageBox) return;
  if (!STATE.runtimeMcps.length) {
    pageBox.innerHTML = '<div class="px-3.5 py-3 rounded-2xl border border-dashed border-slate-200 text-xs text-slate-400">尚未热接入外部 Streamable HTTP MCP Server，点击右上角「+ 添加外部 MCP」按需接入。</div>';
    return;
  }
  pageBox.innerHTML = STATE.runtimeMcps.map(srv => `
      <div class="flex items-center justify-between gap-4 px-3.5 py-3 rounded-2xl hover:bg-slate-100/80 transition">
        <div class="flex items-center gap-3.5 min-w-0">
          <span class="w-10 h-10 rounded-xl bg-white border border-slate-200/80 shadow-xs inline-flex items-center justify-center text-slate-700 shrink-0 font-mono text-xs font-semibold">MCP</span>
          <div class="min-w-0">
            <div class="flex items-center gap-2">
              <span class="text-sm font-semibold text-slate-900 font-mono">${esc(srv.name)}</span>
              <span class="px-1.5 py-0.5 text-[10px] font-mono bg-slate-100 text-slate-600 rounded">${esc(srv.owner_scope)} · ${esc(srv.default_risk_level)}</span>
            </div>
            <p class="text-xs text-slate-500 font-mono mt-0.5 truncate">${esc(srv.url || '')}</p>
          </div>
        </div>
        <button type="button" data-mcp-id="${esc(srv.server_id)}" data-mcp-name="${esc(srv.name)}" class="mcp-disconnect-btn px-2.5 py-1 rounded-lg border border-rose-200 text-xs text-rose-600 hover:bg-rose-50 shrink-0 transition">断开</button>
      </div>
    `).join('');
}

export function togglePlugin(name, on, { persist = false } = {}) {
  if (on && !STATE.enabledPlugins.includes(name)) STATE.enabledPlugins.push(name);
  if (!on) STATE.enabledPlugins = STATE.enabledPlugins.filter(x => x !== name);
  renderPlugins();
  renderToolsSummaryBadges();
  renderInspectorConstraints();
  renderDynamicComposerSlots();
  renderDynamicStartersAndSlash();
  if (STATE.activePluginDetail) renderPluginDetailView();
  if (persist) {
    savePluginSettings(
      { default_enabled_plugins: [...STATE.enabledPlugins] },
      '已保存为全局默认插件配置，刷新不丢失',
    );
  } else {
    showToast(`当前会话已临时${on ? '启用' : '停用'} ${name}（全局默认不变）`, 'info', 2000);
  }
}

export function renderDynamicComposerSlots() {
  const activeSpecs = STATE.plugins.filter(p => STATE.enabledPlugins.includes(p.name));
  const slotTypes = new Set();
  for (const p of activeSpecs) {
    for (const sl of (p.composer_slots || [])) slotTypes.add(sl.type);
  }
  const hasImg = slotTypes.has('image_upload');
  const hasPreset = slotTypes.has('preset_picker');
  const hasScen = slotTypes.has('scenario_picker');
  document.getElementById('slot-image-btn')?.classList.toggle('hidden', !hasImg);
  document.getElementById('preset-diagram-list')?.classList.toggle('hidden', !hasPreset);
  document.getElementById('scenario-list')?.classList.toggle('hidden', !hasScen);
  const hwSec = document.getElementById('hardware-slots-section');
  if (hwSec) hwSec.hidden = !(hasPreset || hasScen);
}

export function getDynamicSlashItems() {
  const cmdItems = [];
  const skillItems = [];
  const pluginItems = [];
  const activeSpecs = STATE.plugins.filter(p => STATE.enabledPlugins.includes(p.name));
  for (const p of activeSpecs) {
    for (const sc of (p.slash_commands || [])) {
      cmdItems.push({ group: '指令', cmd: `${sc.command} `, desc: sc.description, badge: p.name });
    }
    for (const sk of (p.skills || [])) {
      skillItems.push({
        group: '技能',
        cmd: `/skill:${sk.name} `,
        insertText: `/use ${p.name} 请按技能 ${sk.name} 规范执行：`,
        desc: sk.description || `${p.display_name || p.name} 领域技能`,
        badge: p.name,
      });
    }
    pluginItems.push({ group: '插件', cmd: `/use ${p.name} `, desc: `显式指定使用 ${p.display_name || p.name}`, badge: p.access_mode === 'read-only' ? '只读' : '读写' });
  }
  cmdItems.push({ group: '指令', cmd: '/compact', desc: '一键压缩当前多轮历史为精炼上下文锚点', badge: '内置' });
  return [...cmdItems, ...skillItems, ...pluginItems];
}

export function renderDynamicStartersAndSlash() {
  const activeSpecs = STATE.plugins.filter(p => STATE.enabledPlugins.includes(p.name));
  const cmdGrid = document.getElementById('plugins-commands-grid');
  const cmdCards = [];
  for (const p of activeSpecs) {
    for (const sc of (p.slash_commands || [])) {
      cmdCards.push(`
        <button type="button" data-slash-cmd="${esc(sc.command)} " class="plugins-cmd-btn text-left p-3.5 rounded-2xl border border-slate-200/90 bg-white hover:bg-slate-50 hover:border-slate-300 transition space-y-1">
          <div class="flex items-center justify-between gap-2">
            <span class="font-mono text-xs font-semibold text-slate-900">${esc(sc.command)}</span>
            <span class="text-[10px] font-mono text-slate-400">${esc(p.name)}</span>
          </div>
          <div class="text-xs text-slate-500">${esc(sc.description || '')}</div>
        </button>
      `);
    }
  }
  if (cmdGrid) {
    cmdCards.push(`
      <button type="button" data-slash-cmd="/compact" class="plugins-cmd-btn text-left p-3.5 rounded-2xl border border-slate-200/90 bg-white hover:bg-slate-50 hover:border-slate-300 transition space-y-1">
        <div class="flex items-center justify-between gap-2">
          <span class="font-mono text-xs font-semibold text-slate-900">/compact</span>
          <span class="text-[10px] font-mono text-slate-400">harness</span>
        </div>
        <div class="text-xs text-slate-500">一键压缩当前多轮历史为精炼上下文锚点，释放 Token 预算</div>
      </button>
    `);
    cmdGrid.innerHTML = cmdCards.join('');
  }

  const grid = document.getElementById('starter-grid');
  const starters = [];
  for (const p of activeSpecs) {
    for (const st of (p.starter_prompts || [])) starters.push({ ...st, plugin: p.name });
  }
  if (!starters.length) {
    starters.push(
      { title: '微内核架构工程问答', subtitle: '0 插件纯净对话模式', prompt: '请用简洁架构对比表说明微内核 Agent Harness 与传统硬编码工作流的区别。', plugin: 'builtin' },
      { title: '跨会话长期记忆沉淀', subtitle: '按租户与用户 PG RLS 隔离', prompt: '请帮我记住：我习惯所有技术汇报都使用「结论先行 + Markdown 表格」格式。', plugin: 'builtin' }
    );
  }
  STATE.starters = starters.slice(0, 4);
  if (grid) {
    grid.innerHTML = STATE.starters.map((st, idx) => `
      <button type="button" data-starter-idx="${idx}" title="${esc(st.subtitle || st.prompt || '')}" class="starter-card-btn inline-flex items-center gap-2 px-3.5 py-2 rounded-full bg-sidebar hover:bg-slate-200/70 border border-slate-200/80 text-xs text-slate-700 hover:text-slate-950 transition">
        <span class="w-1.5 h-1.5 rounded-full bg-slate-400 shrink-0"></span>
        <span class="truncate max-w-[240px]">${esc(st.title)}</span>
      </button>
    `).join('');
  }
}

export function renderInspectorConstraints() {
  const box = document.getElementById('insp-constraints');
  const active = STATE.plugins.filter(p => STATE.enabledPlugins.includes(p.name));
  if (!active.length) {
    const emptyHtml = '<div class="text-slate-500">当前仅运行微内核内置原语（纯净通用模式）</div>';
    if (box) box.innerHTML = emptyHtml;
    return;
  }
  const items = [];
  for (const p of active) {
    for (const r of (p.rules || [])) {
      items.push(`<div class="flex items-center justify-between gap-2 flex-wrap bg-slate-50 px-2.5 py-1.5 rounded-lg border border-slate-200/80"><span class="font-mono text-[10.5px] text-slate-700 leading-snug break-words" title="${esc(r.id)}">${esc(r.id)}</span><span class="text-[10px] font-mono text-slate-500 shrink-0">Rule</span></div>`);
    }
    for (const h of (p.hooks || [])) {
      items.push(`<div class="flex items-center justify-between gap-2 flex-wrap bg-slate-50 px-2.5 py-1.5 rounded-lg border border-slate-200/80"><span class="font-mono text-[10.5px] text-slate-700 leading-snug break-words" title="${esc(h.id)}">${esc(h.id)}</span><span class="text-[10px] font-mono text-emerald-700 font-medium shrink-0">${esc(h.event)}</span></div>`);
    }
  }
  const html = items.join('');
  if (box) box.innerHTML = html;
}
