// BoardOps-Agent v5.3 Session Management, Context Gauge, Event Ledger & Fork
import { abortActiveStreamLocally, renderDynamicComposerSlots, renderDynamicStartersAndSlash, renderInspectorConstraints, renderPlugins, renderToolsSummaryBadges, switchMainView, syncChatEmptyLayout } from './auth_and_plugins.js';
import { clearQueuedPrompt, refreshWorkspaceFiles, renderCitationListStrip, resetCitationViewer, restoreComposerDraft, saveCurrentComposerDraft, updateDrawerBadgeCount, updateSessionContextBar } from './drawer_and_model.js';
import { appendUserBubble, clearApprovalTakeover, createAssistantTurn, hydrateSavedAssistantTurn, showApprovalTakeover } from './messages_and_hitl.js';
import { STATE } from './state.js';
import { scrollToBottom } from './stream_and_modals.js';
import { apiFetch, askConfirm, askRename, esc, formatApiError, safeJson, showToast } from './utils.js';

export function getSessionTimeBucket(sess) {
  const raw = sess?.updated_at ?? sess?.created_at;
  if (!raw) return '最近对话';
  let tsMs = 0;
  if (typeof raw === 'number') tsMs = raw < 1e12 ? raw * 1000 : raw;
  else {
    const parsed = Date.parse(String(raw));
    tsMs = Number.isFinite(parsed) ? parsed : 0;
  }
  if (!tsMs) return '最近对话';
  const now = new Date();
  const startToday = new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime();
  const diffDays = (startToday - tsMs) / 86400000;
  if (tsMs >= startToday) return '今天';
  if (diffDays <= 1) return '昨天';
  if (diffDays <= 7) return '近 7 天';
  return '更早';
}

export async function togglePinSession(sid, nextPinned) {
  const resp = await apiFetch(`/chat/sessions/${encodeURIComponent(sid)}`, {
    method: 'PATCH',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ pinned: Boolean(nextPinned) }),
  }).catch(() => null);
  if (!resp || !resp.ok) {
    const err = resp ? await safeJson(resp, {}) : {};
    showToast(`更新置顶状态失败：${formatApiError(err, resp?.status || 500)}`, 'error');
    return;
  }
  await refreshSessions();
  showToast(nextPinned ? '已置顶该会话' : '已取消置顶', 'success', 1800);
}

export function openSessionRowMenu(anchorBtn, sess) {
  const pop = document.getElementById('session-row-menu-popover');
  if (!pop || !sess) return;
  STATE.sessionMenuTarget = sess;
  const pinned = Boolean(sess.pinned);
  pop.innerHTML = `
    <button type="button" role="menuitem" data-row-action="pin" class="dsh-menu-item">
      <span>${pinned ? '取消置顶' : '置顶会话'}</span>
      <span class="text-slate-400">📌</span>
    </button>
    <button type="button" role="menuitem" data-row-action="rename" class="dsh-menu-item">
      <span>重命名</span>
      <span class="text-slate-400">✎</span>
    </button>
    <button type="button" role="menuitem" data-row-action="fork" class="dsh-menu-item">
      <span>分叉会话</span>
      <span class="text-slate-400">⑂</span>
    </button>
    <button type="button" role="menuitem" data-row-action="copy-id" class="dsh-menu-item">
      <span>复制 Session ID</span>
      <span class="text-slate-400 font-mono text-[10px]">ID</span>
    </button>
    <hr class="my-1 border-slate-100" />
    <button type="button" role="menuitem" data-row-action="delete" class="dsh-menu-item text-rose-600 hover:bg-rose-50 hover:text-rose-700">
      <span>删除会话</span>
      <span>✕</span>
    </button>
  `;
  if (typeof pop.showPopover === 'function') {
    try { pop.showPopover(); } catch (_) {}
    const r = anchorBtn.getBoundingClientRect();
    pop.style.position = 'fixed';
    pop.style.margin = '0';
    pop.style.inset = 'auto';
    const pw = pop.offsetWidth || 192;
    const ph = pop.offsetHeight || 180;
    const left = Math.max(8, Math.min(r.right + 4, window.innerWidth - pw - 8));
    const top = Math.max(8, Math.min(r.top, window.innerHeight - ph - 8));
    pop.style.left = `${left}px`;
    pop.style.top = `${top}px`;
  }
}

export function renderSessionList() {
  const box = document.getElementById('session-list');
  const q = STATE.sessionFilter.trim().toLowerCase();
  const filtered = q
    ? STATE.sessions.filter(s => String(s.title || '').toLowerCase().includes(q))
    : STATE.sessions;
  document.getElementById('session-count-badge').textContent = String(filtered.length);
  if (!filtered.length) {
    box.innerHTML = q
      ? '<div class="text-xs text-slate-400 px-2 py-4 text-center">无匹配的历史会话</div>'
      : '<div class="text-xs text-slate-400 px-2 py-4 text-center">当前账号暂无历史对话，直接提问即可自动持久化隔离</div>';
    return;
  }
  const groups = new Map();
  for (const s of filtered) {
    const bucket = s.pinned ? '已置顶' : getSessionTimeBucket(s);
    if (!groups.has(bucket)) groups.set(bucket, []);
    groups.get(bucket).push(s);
  }
  const orderedKeys = [];
  if (groups.has('已置顶')) orderedKeys.push('已置顶');
  for (const k of groups.keys()) {
    if (k !== '已置顶') orderedKeys.push(k);
  }
  const htmlParts = [];
  const multiGroup = orderedKeys.length > 1 || groups.has('已置顶');
  for (const bucket of orderedKeys) {
    const list = groups.get(bucket) || [];
    if (multiGroup) {
      htmlParts.push(`<div class="px-2 pt-2 pb-1 text-[10px] font-semibold text-slate-400">${esc(bucket)}</div>`);
    }
    for (const s of list) {
      const active = s.session_id === STATE.sessionId;
      const isLive = active && STATE.streaming;
      const pendingApp = Number(s.pending_approval_count || 0) > 0;
      htmlParts.push(`
        <div class="session-row group flex items-center justify-between gap-1 px-1.5 py-0.5 rounded-lg transition ${
          active ? 'bg-slate-200/80 text-slate-950 font-medium' : 'hover:bg-slate-200/45 text-slate-700'
        }">
          <button type="button" class="session-select-btn min-w-0 flex-1 text-left px-1.5 py-1.5 rounded-md focus:outline-none focus-visible:ring-2 focus-visible:ring-slate-900" data-session-id="${esc(s.session_id)}" ${active ? 'aria-current="page"' : ''}>
            <div class="flex items-center justify-between gap-1.5 min-w-0">
              <div class="flex items-center gap-1.5 min-w-0">
                ${pendingApp ? '<span class="w-2 h-2 rounded-full bg-amber-500 animate-pulse shrink-0" title="有待处理的人工审批"></span>' : (isLive ? '<span class="w-1.5 h-1.5 rounded-full bg-slate-900 animate-pulse shrink-0" title="运行中"></span>' : '')}
                ${s.pinned ? '<span class="text-[10px] text-slate-400 shrink-0" aria-hidden="true">📌</span>' : ''}
                <span class="text-[13px] truncate">${esc(s.title || '新对话')}</span>
              </div>
              ${pendingApp
                ? '<span class="px-1.5 py-0.5 rounded bg-amber-100 text-amber-800 text-[9px] font-medium shrink-0 group-hover:hidden">待审批</span>'
                : `<span class="text-[10px] text-slate-400 font-mono shrink-0 group-hover:hidden">${s.message_count || 0}条</span>`}
            </div>
          </button>
          <button type="button" data-menu-session-id="${esc(s.session_id)}" class="session-more-btn hidden group-hover:inline-flex group-focus-within:inline-flex w-6 h-6 rounded-md items-center justify-center text-slate-400 hover:text-slate-900 hover:bg-slate-200/80 shrink-0 transition" title="会话操作（置顶 / 重命名 / 分叉 / 删除）" aria-label="更多会话操作">⋯</button>
        </div>
      `);
    }
  }
  box.innerHTML = htmlParts.join('');
}

export async function refreshSessions() {
  STATE.sessions = await apiFetch('/chat/sessions').then(r => (r.ok ? safeJson(r, []) : [])).catch(() => []);
  renderSessionList();
  updateSessionContextBar();
}

export function startNewSession() {
  saveCurrentComposerDraft();
  clearQueuedPrompt();
  clearApprovalTakeover();
  abortActiveStreamLocally({ cancelServer: false });
  STATE.sessionLoadSeq += 1;
  STATE.sessionId = null;
  STATE.lastUserPrompt = '';
  STATE.citationsCatalog = [];
  STATE.workspaceFiles = [];
  resetSessionTelemetryStats();
  updateDrawerBadgeCount();
  resetCitationViewer();
  const thread = document.getElementById('chat-thread');
  const welcome = document.getElementById('welcome-view');
  thread.innerHTML = '';
  welcome.classList.remove('hidden');
  thread.appendChild(welcome);
  const scrollBtn = document.getElementById('scroll-bottom-btn');
  if (scrollBtn) scrollBtn.hidden = true;
  switchSessionSubtab('chat');
  switchMainView('chat');
  syncChatEmptyLayout();
  resetContextTelemetryUI();
  restoreComposerDraft(null);
  updateSessionContextBar();
  renderSessionList();
  refreshWorkspaceFiles();
  document.getElementById('chat-input')?.focus();
}

export async function renameSessionFlow(sid, currentTitle) {
  const newTitle = await askRename(currentTitle);
  if (!newTitle || newTitle === currentTitle) return;
  const resp = await apiFetch(`/chat/sessions/${encodeURIComponent(sid)}`, {
    method: 'PATCH',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ title: newTitle }),
  });
  if (!resp.ok) {
    const err = await safeJson(resp, {});
    showToast(`重命名失败：${formatApiError(err, resp.status)}`, 'error');
    return;
  }
  await refreshSessions();
  showToast('会话标题已更新', 'success', 2000);
}

export async function deleteSession(sid, title = '') {
  const ok = await askConfirm({
    title: '删除历史会话？',
    desc: `确认删除「${title || sid}」及其全部持久化消息记录？该操作不可撤销。`,
    confirmText: '确认删除',
  });
  if (!ok) return;
  if (STATE.sessionId === sid) {
    abortActiveStreamLocally({ cancelServer: true });
  }
  const resp = await apiFetch(`/chat/sessions/${encodeURIComponent(sid)}`, { method: 'DELETE' });
  if (!resp.ok) {
    const err = await safeJson(resp, {});
    showToast(`删除会话失败：${formatApiError(err, resp.status)}`, 'error');
    return;
  }
  if (STATE.sessionId === sid) startNewSession();
  await refreshSessions();
  showToast('已删除会话', 'info', 2200);
}

export async function loadSession(sid) {
  saveCurrentComposerDraft();
  clearQueuedPrompt();
  clearApprovalTakeover();
  abortActiveStreamLocally({ cancelServer: false });
  const loadSeq = ++STATE.sessionLoadSeq;
  const resp = await apiFetch(`/chat/sessions/${encodeURIComponent(sid)}/messages`).catch(() => null);
  if (loadSeq !== STATE.sessionLoadSeq) return;
  if (!resp || !resp.ok) {
    showToast('加载历史会话失败', 'error');
    return;
  }
  const data = await safeJson(resp, {});
  if (loadSeq !== STATE.sessionLoadSeq) return;
  STATE.sessionId = sid;
  STATE.citationsCatalog = [];
  resetSessionTelemetryStats();
  resetCitationViewer();
  restoreComposerDraft(sid);

  // 窄屏下选中会话后自动收起覆盖侧栏
  if (window.innerWidth < 768) {
    const sb = document.getElementById('left-sidebar');
    if (sb) {
      sb.classList.add('hidden');
      sb.classList.remove('flex');
    }
    document.getElementById('toggle-sidebar-btn')?.setAttribute('aria-expanded', 'false');
  }

  // 恢复该会话持久化的插件勾选集合（与当前角色允许集合取交集；支持恢复 0 插件纯对话会话）
  const sessMeta = data.session || {};
  if (Array.isArray(sessMeta.enabled_plugins)) {
    const permittedNames = new Set(STATE.plugins.filter(p => p.permitted !== false).map(p => p.name));
    const restored = sessMeta.enabled_plugins.filter(n => permittedNames.has(n));
    if (restored.length > 0 || sessMeta.enabled_plugins.length === 0) {
      STATE.enabledPlugins = restored;
      renderPlugins();
      renderToolsSummaryBadges();
      renderInspectorConstraints();
      renderDynamicComposerSlots();
      renderDynamicStartersAndSlash();
    }
  }

  const thread = document.getElementById('chat-thread');
  const welcome = document.getElementById('welcome-view');
  welcome.classList.add('hidden');
  thread.innerHTML = '';
  thread.appendChild(welcome);
  switchSessionSubtab('chat');
  switchMainView('chat');
  syncChatEmptyLayout();
  const savedMsgs = data.messages || [];
  const resolvedApprovalIds = new Set();
  for (const m of savedMsgs) {
    for (const blk of (m.blocks || [])) {
      if (blk.type === 'approval_receipt') {
        const rid = blk.checkpoint_id || blk.thread_id;
        if (rid) resolvedApprovalIds.add(String(rid));
      }
    }
  }
  let lastUserTxt = '';
  let lastTurn = null;
  for (const m of savedMsgs) {
    if (m.role === 'user') {
      lastUserTxt = m.content || '';
      appendUserBubble(m.content, m.blocks || [], m.id || null);
    } else {
      const turn = createAssistantTurn(lastUserTxt);
      hydrateSavedAssistantTurn(turn, m, resolvedApprovalIds);
      lastTurn = turn;
    }
  }
  const pendingCkpts = Array.isArray(data.pending_checkpoints) ? data.pending_checkpoints : [];
  if (pendingCkpts.length > 0 && !STATE.activeApprovalTakeover) {
    showApprovalTakeover(pendingCkpts[0], sid, lastTurn);
  }
  if (savedMsgs.length > 0 && data.context_telemetry) {
    updateContextInspector(data.context_telemetry, { hasMessages: true });
  } else {
    resetContextTelemetryUI();
  }
  updateSessionTelemetryBar();
  updateDrawerBadgeCount();
  renderCitationListStrip();
  updateSessionContextBar({ awaitingApproval: pendingCkpts.length > 0 });
  renderSessionList();
  refreshWorkspaceFiles();
  scrollToBottom(true);
}

export function resetSessionTelemetryStats() {
  STATE.sessionTelemetry = {
    turns: 0,
    steps: 0,
    modelMs: 0,
    toolMs: 0,
    ttftMs: 0,
    inputTokens: 0,
    outputTokens: 0,
    cachedTokens: 0,
  };
  updateSessionTelemetryBar();
}

export function recordSessionTurnTelemetry(meta, stepCount = 0) {
  if (!meta) return;
  const st = STATE.sessionTelemetry;
  st.turns += 1;
  st.steps += Number(stepCount || 0);
  const timing = meta.timing || {};
  st.modelMs += Number(timing.model_ms || meta.latency_ms || 0);
  st.toolMs += Number(timing.tool_ms || 0);
  if (Number(timing.ttft_ms || 0) > 0) st.ttftMs = Number(timing.ttft_ms);
  st.inputTokens += Number(meta.input_tokens || 0);
  st.outputTokens += Number(meta.output_tokens || 0);
  st.cachedTokens += Number(meta.cached_tokens || 0);
}

export function updateSessionTelemetryBar() {
  const bar = document.getElementById('composer-telemetry-bar');
  const st = STATE.sessionTelemetry;
  if (!bar) return;
  const show = st.turns > 0 || STATE.streaming;
  bar.hidden = !show;
  if (!show) return;
  const setTxt = (id, v) => { const el = document.getElementById(id); if (el) el.textContent = String(v); };
  const totalTok = st.inputTokens + st.outputTokens;
  const uncached = Math.max(0, st.inputTokens - st.cachedTokens);
  const hitPct = st.inputTokens > 0 ? Math.min(100, Math.round((st.cachedTokens / st.inputTokens) * 100)) : 0;
  const tps = st.modelMs > 0 && st.outputTokens > 0 ? `${(st.outputTokens / (st.modelMs / 1000)).toFixed(1)} tok/s` : '--';
  const tokDisp = totalTok >= 1000 ? `${(totalTok / 1000).toFixed(1)}k` : String(totalTok);
  setTxt('telemetry-stats-btn', `${st.turns} 轮 ${st.steps} 步`);
  setTxt('telemetry-tokens-btn', `${tokDisp} tok · 缓存命中 ${hitPct}%`);
  setTxt('tel-stat-model-ms', st.modelMs > 0 ? `${(st.modelMs / 1000).toFixed(2)}s` : '--');
  setTxt('tel-stat-tool-ms', st.toolMs > 0 ? `${(st.toolMs / 1000).toFixed(2)}s` : '0.00s');
  setTxt('tel-stat-ttft', st.ttftMs > 0 ? `${st.ttftMs} ms` : '--');
  setTxt('tel-stat-tps', tps);
  setTxt('tel-tok-uncached', `${uncached} tok`);
  setTxt('tel-tok-cached', `${st.cachedTokens} tok`);
  setTxt('tel-tok-out', `${st.outputTokens} tok`);
  setTxt('tel-tok-ratio', `${hitPct}%`);
}

export function resetContextTelemetryUI() {
  const setTxt = (id, v) => { const el = document.getElementById(id); if (el) el.textContent = String(v); };
  const setW = (id, w) => { const el = document.getElementById(id); if (el) el.style.width = w; };
  const compactBtn = document.getElementById('compact-composer-btn');
  if (compactBtn) compactBtn.hidden = true;
  const ring = document.getElementById('composer-ctx-ring');
  if (ring) {
    ring.setAttribute('stroke-dashoffset', '37.7');
    ring.setAttribute('stroke', '#0F172A');
  }
  const ctxPill = document.getElementById('composer-ctx-pill');
  if (ctxPill) {
    ctxPill.textContent = '0%';
    ctxPill.className = 'font-mono text-[10px] text-slate-500';
  }
  setTxt('ctx-pop-pct', '0%');
  setTxt('ctx-pop-cap', '~0 / 128k');
  setW('ctx-pop-bar-l0', '0%');
  setW('ctx-pop-bar-l1', '0%');
  setW('ctx-pop-bar-l2', '0%');
  setTxt('ctx-pop-l0', '~0');
  setTxt('ctx-pop-l1', '~0');
  setTxt('ctx-pop-l2', '~0');
  setTxt('ctx-pop-kv', '0%');
  setTxt('ctx-pct', '0%');
  setW('bar-layer0', '0%');
  setW('bar-layer1', '0%');
  setW('bar-layer2', '0%');
  setTxt('ctx-l0', '0');
  setTxt('ctx-l1', '0');
  setTxt('ctx-l2', '0');
  setTxt('ctx-tokens', '~0');
  setTxt('insp-rtctx-status', '新会话待初始化');
}

export function updateContextInspector(tel, { hasMessages = true } = {}) {
  if (!tel) return;
  const l = tel.layers || {};
  const l0 = Number(tel.layer0_stable_prefix_chars ?? l.layer0_stable_prefix_chars ?? 0);
  const l1 = Number(
    (tel.layer1_anchor_chars ?? l.layer1_anchor_chars ?? 0) +
    (tel.layer1_history_chars ?? l.layer1_history_chars ?? 0)
  );
  const l2 = Number(tel.layer2_dynamic_chars ?? l.layer2_dynamic_chars ?? 0);
  const total = Math.max(1, Number(tel.budget_chars || 85197));
  const pct = Number(tel.utilization_pct ?? tel.usage_pct ?? Math.min(100, Math.round(((l0 + l1 + l2) / total) * 1000) / 10));
  const clampedPct = Math.max(0, Math.min(100, pct));
  const roundedPct = Math.round(clampedPct);
  const pillLabel = pct > 0 && pct < 1 ? '<1%' : `${roundedPct}%`;
  const winK = tel.context_window_tokens ? `${Math.round(Number(tel.context_window_tokens) / 1000)}k` : '128k';
  const estTok = Number(tel.estimated_tokens || 0);
  const setTxt = (id, v) => { const el = document.getElementById(id); if (el) el.textContent = String(v); };
  const setW = (id, w) => { const el = document.getElementById(id); if (el) el.style.width = w; };

  setTxt('ctx-pct', `${pct}%`);
  const compactBtn = document.getElementById('compact-composer-btn');
  if (compactBtn) {
    compactBtn.hidden = !hasMessages;
    compactBtn.title = `当前模型上下文占用 ${pct}%（~${estTok} / ${winK} tok，点击查看组成与压缩）`;
  }
  const ring = document.getElementById('composer-ctx-ring');
  if (ring) {
    const circ = 37.7;
    const visualPct = clampedPct > 0 ? Math.max(4, clampedPct) : 0;
    ring.setAttribute('stroke-dashoffset', (circ * (1 - visualPct / 100)).toFixed(2));
    ring.setAttribute('stroke', roundedPct >= 85 ? '#E11D48' : (roundedPct >= 65 ? '#D97706' : '#0F172A'));
  }
  const ctxPill = document.getElementById('composer-ctx-pill');
  if (ctxPill) {
    ctxPill.textContent = pillLabel;
    const toneCls = roundedPct >= 85
      ? 'text-rose-700 font-semibold'
      : (roundedPct >= 65 ? 'text-amber-700 font-semibold' : 'text-slate-600');
    ctxPill.className = `font-mono text-[10px] ${toneCls}`;
  }
  const w0 = `${Math.min(100, (l0 / total) * 100)}%`;
  const w1 = `${Math.min(100, (l1 / total) * 100)}%`;
  const w2 = `${Math.min(100, (l2 / total) * 100)}%`;
  setW('ctx-pop-bar-l0', w0);
  setW('ctx-pop-bar-l1', w1);
  setW('ctx-pop-bar-l2', w2);
  setTxt('ctx-pop-pct', `${pct}%`);
  setTxt('ctx-pop-cap', `~${estTok} / ${winK}`);
  setTxt('ctx-pop-l0', `~${Math.round(l0 / 1.5)} tok`);
  setTxt('ctx-pop-l1', `~${Math.round(l1 / 1.5)} tok`);
  setTxt('ctx-pop-l2', `~${Math.round(l2 / 1.5)} tok`);

  setW('bar-layer0', w0);
  setW('bar-layer1', w1);
  setW('bar-layer2', w2);
  setTxt('ctx-l0', l0);
  setTxt('ctx-l1', l1);
  setTxt('ctx-l2', l2);
  setTxt('ctx-tokens', `~${estTok}`);

  const kv = tel.kv_cache || {};
  const pHash = tel.stable_prefix_hash || kv.stable_prefix_hash;
  if (pHash) {
    setTxt('kv-hash', pHash);
  }
  const hitRatio = kv.hit_ratio_pct || 0;
  const kvStr = `${kv.cached_tokens || 0} (${hitRatio}%)`;
  setTxt('kv-cached', kvStr);
  setTxt('ctx-pop-kv', `${hitRatio}%`);

  const skBox = document.getElementById('insp-skills');
  const sks = tel.loaded_skills || [];
  const skHtml = sks.length
    ? sks.map(s => `<span class="inline-flex items-center px-2 py-0.5 rounded-md bg-slate-100 text-slate-800 border border-slate-200 font-mono text-[10px]">${esc(s)}</span>`).join(' ')
    : '<span>模型按需通过 load_skill 读取</span>';
  if (skBox) skBox.innerHTML = skHtml;

  const rtEl = document.getElementById('insp-rtctx-status');
  if (rtEl) {
    const rt = tel.runtime_context || {};
    const autoCnt = Number(tel.auto_compaction_count || 0);
    const rtTxt = rt.hash
      ? `${rt.reused ? 'KV 前缀复用' : '尾部差量更新'} · ${rt.hash}${autoCnt > 0 ? ` · 自动压缩 ${autoCnt}次` : ''}`
      : `L0 稳定复用${autoCnt > 0 ? ` · 自动压缩 ${autoCnt}次` : ''}`;
    rtEl.textContent = rtTxt;
  }
}

export function formatLocalTime(isoStr) {
  if (!isoStr) return '';
  try {
    const d = new Date(isoStr);
    if (Number.isNaN(d.getTime())) return String(isoStr).slice(11, 19);
    return d.toLocaleTimeString([], { hour12: false, hour: '2-digit', minute: '2-digit', second: '2-digit' });
  } catch (_) {
    return String(isoStr).slice(11, 19);
  }
}

export function formatHumanEventEntry(ev) {
  const type = String(ev.event_type || 'event');
  const p = ev.payload || {};
  const callId = String(p.call_id || p.checkpoint_id || '');
  const isApproved = p.approved === true || p.outcome === 'approved';
  const freedChars = p.saved_chars ?? p.freed_chars ?? Math.max(0, Number(p.chars_before || 0) - Number(p.chars_after || 0));
  const forkSource = p.parent_session_id || p.source_session_id || '上一会话';
  const forkCount = p.inherited_messages ?? p.copied_messages;
  const forkEntry = {
    label: '分支创建',
    tone: 'bg-slate-100 text-slate-700',
    summary: `源自 ${forkSource}${forkCount != null ? `（继承 ${forkCount} 条消息）` : ''}`,
  };
  const map = {
    'turn/start': {
      label: '开始轮次',
      tone: 'bg-slate-100 text-slate-700',
      summary: `${p.model ? `${p.model} · ` : ''}${p.permission_preset ? `${p.permission_preset} · ` : ''}${String(p.message_preview || p.content_preview || p.message || '提交了一轮运维任务').slice(0, 110)}`,
    },
    'turn/end': {
      label: '轮次完成',
      tone: 'bg-blue-50 text-blue-700',
      summary: `${p.model ? `${p.model} · ` : ''}${p.latency_ms ? `${p.latency_ms}ms · ` : ''}${p.step_count != null ? `${p.step_count} 步` : '完成输出'}`,
    },
    'runtime_context/snapshot': {
      label: '运行态快照',
      tone: 'bg-cyan-50 text-cyan-800',
      summary: `KV 哈希 ${p.hash || p.runtime_context_hash || '--'} · ${p.reused ? 'L0 前缀复用' : '尾部差量更新'}${p.permission_preset ? ` · ${p.permission_preset}` : ''}`,
    },
    'tool/call': {
      label: '调用工具',
      tone: 'bg-indigo-50 text-indigo-700',
      summary: `${p.tool || p.tool_name || 'tool'}${p.decision ? ` [${p.decision}]` : ''}${p.permission_preset ? ` · ${p.permission_preset}` : ''}`,
    },
    'tool/result': {
      label: p.status === 'error' ? '工具异常' : '工具返回',
      tone: p.status === 'error' ? 'bg-rose-50 text-rose-700' : 'bg-emerald-50 text-emerald-700',
      summary: `${p.tool || p.tool_name || 'tool'}${p.latency_ms != null ? ` (${p.latency_ms}ms)` : ''}${p.truncated ? ' · 已溢出落盘' : ''}${p.tainted ? ' · 外源隔离' : ''}${p.status === 'error' && p.error ? ` · ${String(p.error).slice(0, 100)}` : ''}`,
    },
    'approval/asked': {
      label: '触发审批',
      tone: 'bg-amber-50 text-amber-800',
      summary: `${p.tool || p.tool_name || 'write_tool'}${p.target_device ? ` → ${p.target_device}` : ''}${p.tainted ? ' · 含外源日志污点' : ''}`,
    },
    'approval/decided': {
      label: isApproved ? '审批批准' : '审批拒绝',
      tone: isApproved ? 'bg-emerald-50 text-emerald-700' : 'bg-slate-200 text-slate-700',
      summary: `${p.tool || p.checkpoint_id || ''} · ${isApproved ? '允许一次' : '拒绝执行'}${p.reason ? `（${String(p.reason).slice(0, 80)}）` : ''}`,
    },
    'compaction/auto': {
      label: '自动压缩',
      tone: 'bg-violet-50 text-violet-700',
      summary: `阶段 ${p.stage || 'auto'} · 释放 ${freedChars} 字符预算`,
    },
    'compaction/overflow_recovery': {
      label: '溢出恢复压缩',
      tone: 'bg-violet-100 text-violet-800',
      summary: `检测到上下文窗口溢出，已自动微压缩并重试`,
    },
    'assistant/attempt': {
      label: '模型重试/中止',
      tone: 'bg-rose-50 text-rose-700',
      summary: String(p.error || p.reason || p.status || '模型推理发生中断或重试').slice(0, 120),
    },
    'session/forked': forkEntry,
    session_forked: forkEntry,
  };
  const entry = map[type] || {
    label: type,
    tone: 'bg-slate-100 text-slate-700',
    summary: JSON.stringify(p).slice(0, 120),
  };
  return { ...entry, callId, rawJson: JSON.stringify(p, null, 2) };
}

export function renderHumanEventLedger(events, container, { highlightCallId = '', chronological = false } = {}) {
  if (!container) return;
  const list = chronological ? events.slice() : events.slice().reverse();
  if (!list.length) {
    container.innerHTML = '<div class="text-slate-400">当前会话暂无持久化事件记录。</div>';
    return;
  }
  container.innerHTML = list.map(ev => {
    const h = formatHumanEventEntry(ev);
    const localTime = formatLocalTime(ev.created_at);
    const isHit = Boolean(highlightCallId && h.callId && h.callId === highlightCallId);
  return `
      <details class="rounded-xl bg-slate-50/80 border border-slate-200/70 px-2.5 py-2 ${isHit ? 'ledger-row-highlight' : ''}" data-call-id="${esc(h.callId)}" ${isHit ? 'open' : ''}>
        <summary class="flex items-start justify-between gap-2 cursor-pointer select-none list-none">
          <div class="flex items-start gap-2 min-w-0 flex-1">
            <span class="font-mono text-[10px] text-slate-400 shrink-0 mt-0.5">#${esc(ev.seq)}</span>
            <span class="px-1.5 py-0.5 rounded text-[10px] font-medium shrink-0 ${h.tone}">${esc(h.label)}</span>
            <span class="text-slate-700 break-words leading-snug">${esc(h.summary)}</span>
          </div>
          <span class="font-mono text-[10px] text-slate-400 shrink-0 mt-0.5">${esc(localTime)}</span>
        </summary>
        <pre class="dsh-step-io-pre mt-2 font-mono">${esc(h.rawJson)}</pre>
      </details>
    `;
  }).join('');
  if (highlightCallId) {
    const hitEl = container.querySelector('.ledger-row-highlight');
    hitEl?.scrollIntoView({ behavior: 'smooth', block: 'center' });
  }
}

export async function refreshSessionTrajectory(highlightCallId = '') {
  const box = document.getElementById('session-trajectory-list');
  if (!box) return;
  if (!STATE.sessionId) {
    box.innerHTML = '<div class="text-slate-400 py-8 text-center">当前尚未建立持久化会话，发送问题后即可查看完整执行轨迹。</div>';
    return;
  }
  box.innerHTML = '<div class="text-slate-400 py-4 text-center">正在加载会话执行轨迹…</div>';
  const resp = await apiFetch(`/chat/sessions/${encodeURIComponent(STATE.sessionId)}/events?limit=120`).catch(() => null);
  if (!resp || !resp.ok) {
    box.innerHTML = '<div class="text-slate-400 py-4 text-center">加载会话执行轨迹失败。</div>';
    return;
  }
  const data = await safeJson(resp, { events: [] });
  const evs = Array.isArray(data.events) ? data.events : [];
  renderHumanEventLedger(evs, box, { highlightCallId, chronological: true });
}

export function switchSessionSubtab(tab = 'chat', { highlightCallId = '' } = {}) {
  const next = tab === 'trajectory' ? 'trajectory' : 'chat';
  STATE.activeSessionSubtab = next;
  const chatScroll = document.getElementById('chat-scroll');
  const composerShell = document.getElementById('composer-shell');
  const trajPanel = document.getElementById('session-trajectory-panel');
  const tChat = document.getElementById('session-tab-chat');
  const tTraj = document.getElementById('session-tab-trajectory');
  if (chatScroll) chatScroll.hidden = next !== 'chat';
  if (composerShell) composerShell.hidden = next !== 'chat';
  if (trajPanel) trajPanel.hidden = next !== 'trajectory';
  for (const [k, btn] of [['chat', tChat], ['trajectory', tTraj]]) {
    if (!btn) continue;
    const on = k === next;
    btn.classList.toggle('bg-white', on);
    btn.classList.toggle('text-slate-900', on);
    btn.classList.toggle('shadow-xs', on);
    btn.classList.toggle('text-slate-500', !on);
  }
  if (next === 'trajectory') {
    refreshSessionTrajectory(highlightCallId);
  }
}

export function openSessionTrajectory(callId = '') {
  switchMainView('chat');
  switchSessionSubtab('trajectory', { highlightCallId: callId });
}

export async function forkCurrentSession(upToMessageId = null, sourceSessionId = null) {
  const sid = sourceSessionId || STATE.sessionId;
  if (!sid) {
    showToast('当前尚无持久化会话可分叉', 'info', 2000);
    return;
  }
  const numMsgId = upToMessageId != null && upToMessageId !== '' ? Number(upToMessageId) : NaN;
  const payload = Number.isFinite(numMsgId) && numMsgId > 0 ? { up_to_message_id: numMsgId } : {};
  const resp = await apiFetch(`/chat/sessions/${encodeURIComponent(sid)}/fork`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  }).catch(() => null);
  if (!resp || !resp.ok) {
    const err = resp ? await safeJson(resp, {}) : {};
    showToast(`分叉会话失败：${formatApiError(err, resp?.status || 500)}`, 'error');
    return;
  }
  const forked = await safeJson(resp, {});
  await refreshSessions();
  if (forked.session_id) {
    await loadSession(forked.session_id);
    showToast(`已创建分支会话「${forked.title || forked.session_id}」`, 'success', 2600);
  }
}
