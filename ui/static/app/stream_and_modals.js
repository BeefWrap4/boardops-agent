// BoardOps-Agent v5.3 Slash/@ Menu, SSE Streaming/Replay, MCP/APIKey Modals & Ctrl+K
import { getDynamicSlashItems, reloadPluginsAndSessions, switchMainView, togglePlugin, updateQuotaInspector } from './auth_and_plugins.js';
import { clearQueuedPrompt, exportCurrentSessionMarkdown, getSelectedModel, mergeQueuedIntoComposer, refreshWorkspaceFiles, saveCurrentComposerDraft, selectModelByKey, setInspectorOpen, setQueuedPrompt, stopActiveFocusTimer, syncComposerActionButtons, toggleInspector, toggleLeftSidebar, updateSessionContextBar } from './drawer_and_model.js';
import { addStepToTurn, appendTurnError, appendUserBubble, cancelPendingTurnRender, clearAttachments, createAssistantTurn, formatTurnUsageSummary, renderApprovalCard, renderArtifactsBlock, renderAttachmentBar, renderCitations, renderDomainCard, renderPlanCard, renderRegisterTables, renderToolStepRow, scheduleTurnMarkdownRender, setTurnFooterMeta, setTurnLiveFocus, wireFeedbackButtons } from './messages_and_hitl.js';
import { forkCurrentSession, loadSession, openSessionTrajectory, recordSessionTurnTelemetry, refreshSessions, renderSessionList, startNewSession, updateContextInspector, updateSessionTelemetryBar } from './sessions_and_telemetry.js';
import { STATE, SUPPORTS_FIELD_SIZING } from './state.js';
import { apiFetch, askConfirm, esc, formatApiError, hidePopoverSafe, renderMarkdown, safeJson, showToast } from './utils.js';

// ==================== 统一 / 指令与 @ 上下文菜单（完整键盘导航 ↑/↓/Tab/Enter/Esc） ====================
export function hideSlashMenu() {
  const menu = document.getElementById('slash-menu');
  if (menu) menu.classList.add('hidden');
  const inp = document.getElementById('chat-input');
  if (inp) {
    inp.setAttribute('aria-expanded', 'false');
    inp.removeAttribute('aria-activedescendant');
  }
  STATE.slashItems = [];
  STATE.slashActiveIdx = 0;
  STATE.autocompleteMode = '';
}

export function getAtMentionItems(query) {
  const q = String(query || '').toLowerCase();
  const items = [];
  for (const f of (STATE.workspaceFiles || []).slice(0, 12)) {
    const label = `@file:${f.path}`;
    items.push({
      group: '工作区文件',
      kind: 'file',
      cmd: label,
      insertText: `\`${f.path}\` `,
      badge: '工作区',
      desc: `引用会话沙箱文件 ${f.path}`,
    });
  }
  for (const b of (STATE.oamBundles || []).slice(0, 8)) {
    const label = `@log:${b.bundle_id}`;
    items.push({
      group: '离线日志包',
      kind: 'bundle',
      cmd: label,
      bundleId: b.bundle_id,
      insertText: `/inspect ${b.bundle_id} `,
      badge: '四类日志',
      desc: b.description || `现网离线日志巡检包 ${b.bundle_id}`,
    });
  }
  for (const p of STATE.plugins.filter(x => STATE.enabledPlugins.includes(x.name))) {
    const label = `@${p.name}`;
    items.push({
      group: '已启用插件',
      kind: 'plugin',
      cmd: label,
      insertText: `/use ${p.name} `,
      badge: '插件',
      desc: `指定使用 ${p.display_name || p.name}`,
    });
  }
  for (const sc of (STATE.scenarios || []).slice(0, 6)) {
    const label = `@scenario:${sc.scenario_id}`;
    items.push({
      group: '仿真故障场景',
      kind: 'scenario',
      cmd: label,
      scenarioId: sc.scenario_id,
      badge: '场景',
      desc: `注入诊断场景 ${sc.scenario_id} (${sc.raw_event_count} 条事件)`,
    });
  }
  for (const pr of (STATE.presets || []).slice(0, 6)) {
    const label = `@diagram:${pr.preset_id}`;
    items.push({
      group: '内置时序图',
      kind: 'preset',
      cmd: label,
      presetId: pr.preset_id,
      badge: '时序图',
      desc: `附加内置图：${pr.title}`,
    });
  }
  return items
    .filter(x => !q || x.cmd.toLowerCase().includes(q) || x.desc.toLowerCase().includes(q))
    .slice(0, 12);
}

export function renderSlashMenu(items, mode = '/') {
  const menu = document.getElementById('slash-menu');
  const inp = document.getElementById('chat-input');
  if (!menu) return;
  STATE.slashItems = items;
  STATE.autocompleteMode = mode;
  if (!items.length) {
    hideSlashMenu();
    return;
  }
  STATE.slashActiveIdx = Math.max(0, Math.min(STATE.slashActiveIdx, items.length - 1));
  menu.setAttribute('aria-label', mode === '@' ? '上下文引用菜单' : '快捷指令与技能菜单');
  const parts = [];
  let lastGroup = '';
  items.forEach((x, idx) => {
    const grp = x.group || '';
    if (grp && grp !== lastGroup) {
      lastGroup = grp;
      parts.push(`<div class="px-2.5 pt-2 pb-1 text-[10px] font-semibold uppercase tracking-wider text-slate-400 ${idx > 0 ? 'border-t border-slate-100 mt-1' : ''}">${esc(grp)}</div>`);
    }
    parts.push(`
      <button type="button" id="slash-opt-${idx}" role="option" aria-selected="${idx === STATE.slashActiveIdx ? 'true' : 'false'}" data-slash-idx="${idx}" data-slash-cmd="${esc(x.cmd)}" class="slash-menu-btn w-full text-left px-2.5 py-2 rounded-lg hover:bg-slate-100 transition ${idx === STATE.slashActiveIdx ? 'is-active' : ''}">
        <div class="flex items-center justify-between gap-2">
          <span class="text-xs font-mono font-semibold text-slate-900 truncate">${esc(x.cmd.trim())}</span>
          ${x.badge ? `<span class="text-[10px] px-1.5 py-0.5 rounded bg-slate-100 text-slate-500 shrink-0">${esc(x.badge)}</span>` : ''}
        </div>
        <div class="text-[11px] text-slate-500 truncate">${esc(x.desc)}</div>
      </button>
    `);
  });
  menu.innerHTML = parts.join('');
  menu.classList.remove('hidden');
  if (inp) {
    inp.setAttribute('aria-expanded', 'true');
    inp.setAttribute('aria-activedescendant', `slash-opt-${STATE.slashActiveIdx}`);
  }
}

export function insertSlash(cmd) {
  switchMainView('chat');
  const inp = document.getElementById('chat-input');
  inp.value = cmd;
  hideSlashMenu();
  syncComposerActionButtons();
  inp.focus();
}

export function applyAutocompleteItem(item) {
  if (!item) return;
  const inp = document.getElementById('chat-input');
  if (!inp) return;
  if (STATE.autocompleteMode === '@') {
    const val = inp.value;
    const cursor = typeof inp.selectionStart === 'number' ? inp.selectionStart : val.length;
    const before = val.slice(0, cursor);
    const after = val.slice(cursor);
    const atMatch = before.match(/(?:^|\s)@([^\s@]*)$/);
    const replaceStart = atMatch ? (before.length - atMatch[1].length - 1) : cursor;
    const prefix = before.slice(0, replaceStart);
    const remainingText = `${prefix}${after}`.replace(/\s+/g, ' ').trim();

    if (item.kind === 'preset' && item.presetId) {
      STATE.pendingImageBase64 = null;
      STATE.pendingImageName = '';
      STATE.pendingPresetId = item.presetId;
      renderAttachmentBar();
      inp.value = remainingText || '请解读这张芯片手册时序图的关键信号参数与设计约束。';
    } else if (item.kind === 'scenario' && item.scenarioId) {
      inp.value = remainingText
        ? `/diagnose ${item.scenarioId} ${remainingText}`
        : `/diagnose ${item.scenarioId} 请给出根因证据链和排查步骤`;
    } else if (item.kind === 'bundle' && item.bundleId) {
      inp.value = remainingText
        ? `/inspect ${item.bundleId} ${remainingText}`
        : `/inspect ${item.bundleId} 请解析四类日志并输出隐患巡检报告`;
    } else if (item.kind === 'plugin') {
      inp.value = `${item.insertText}${remainingText}`;
    } else {
      const inserted = item.insertText || item.cmd;
      inp.value = `${prefix}${inserted}${after}`;
      const nextCaret = prefix.length + inserted.length;
      inp.setSelectionRange?.(nextCaret, nextCaret);
    }
    hideSlashMenu();
    saveCurrentComposerDraft();
    syncComposerActionButtons();
    inp.focus();
    return;
  }
  insertSlash(item.insertText || item.cmd);
}

export function sendStarter(text) {
  switchMainView('chat');
  sendMessageDirect(text);
}

export function runCompact() {
  switchMainView('chat');
  sendMessageDirect('/compact');
}

// ==================== 智能贴底滚动（不抢夺用户上滑阅读） ====================
export function isNearBottom(thresholdPx = 90) {
  const sc = document.getElementById('chat-scroll');
  if (!sc) return true;
  return (sc.scrollHeight - sc.scrollTop - sc.clientHeight) <= thresholdPx;
}

export function updateScrollBottomPill() {
  const btn = document.getElementById('scroll-bottom-btn');
  if (!btn) return;
  btn.hidden = isNearBottom(140);
}

export function scrollToBottom(force = false) {
  const sc = document.getElementById('chat-scroll');
  if (!sc) return;
  if (force || isNearBottom(180)) {
    sc.scrollTop = sc.scrollHeight;
    requestAnimationFrame(() => {
      sc.scrollTop = sc.scrollHeight;
      updateScrollBottomPill();
    });
  }
  updateScrollBottomPill();
}

// ==================== SSE 流式解析 + Last-Event-ID 断线自动续传 ====================
export async function cancelCurrentRun() {
  const runId = STATE.activeRunId;
  // 若用户手动中止时存在排队消息，将其安全合并回填输入框而非自动发送，防止误触发或覆盖草稿
  mergeQueuedIntoComposer();
  if (STATE.streamAbortController) {
    STATE.streamAbortController.abort();
  }
  if (runId) {
    await apiFetch(`/chat/runs/${encodeURIComponent(runId)}/cancel`, { method: 'POST' }).catch(() => {});
  }
}

export async function processSseFrame(frame, turn, subagentMap, runState) {
  if (runState.streamEpoch !== STATE.streamEpoch) return;
  let evName = 'message';
  let frameId = '';
  const dataLines = [];
  for (const rawLine of frame.split(/\r?\n/)) {
    if (rawLine.startsWith('id:')) frameId = rawLine.slice(3).trim();
    else if (rawLine.startsWith('event:')) evName = rawLine.slice(6).trim();
    else if (rawLine.startsWith('data:')) dataLines.push(rawLine.slice(5).trimStart());
  }
  if (frameId) STATE.lastEventId = frameId;
  if (!dataLines.length) return;
  const dataStr = dataLines.join('\n').trim();
  if (!dataStr) return;
  let ev;
  try {
    ev = JSON.parse(dataStr);
  } catch (_) {
    return;
  }
  if (runState.streamEpoch !== STATE.streamEpoch) return;

  if (evName === 'session') {
    STATE.sessionId = ev.session_id;
    if (ev.run_id) STATE.activeRunId = ev.run_id;
    if (ev.stable_prefix_hash) {
      document.getElementById('kv-hash').textContent = ev.stable_prefix_hash;
      document.getElementById('composer-hint').textContent = `KV #${ev.stable_prefix_hash}`;
    }
    if (ev.quota) updateQuotaInspector(ev.quota);
    updateSessionContextBar();
  } else if (evName === 'status') {
    if (ev.label) setTurnLiveFocus(turn, ev.label);
  } else if (evName === 'model_fallback') {
    addStepToTurn(turn, `<div class="text-amber-700 font-medium">⚡ 主模型不可用，已自动 Fallback：${esc(ev.from_model)} → ${esc(ev.to_model)}</div>`, { autoExpand: true, tone: 'warn', toolName: 'fallback' });
  } else if (evName === 'hook') {
    const cls = ev.decision === 'block' ? 'text-rose-700' : (ev.decision === 'interrupt' || ev.decision === 'warn' ? 'text-amber-700' : 'text-emerald-700');
    const tone = ev.decision === 'block' ? 'error' : (ev.decision === 'interrupt' || ev.decision === 'warn' ? 'warn' : 'ok');
    addStepToTurn(turn, `<div class="flex justify-between gap-2"><span><span class="font-semibold ${cls}">[${esc(ev.event)} Hook]</span> ${esc(ev.hook_id)}: ${esc(ev.message)}</span></div>`, { autoExpand: true, tone });
  } else if (evName === 'step') {
    const tName = ev.tool || ev.plugin || '';
    renderToolStepRow(turn, ev, { autoExpand: true });
    if (tName) setTurnLiveFocus(turn, `已完成 ${tName}，继续推理…`);
  } else if (evName === 'plan_update') {
    const safeSteps = (ev.steps || []).filter(st => st && typeof st === 'object' && String(st.title || '').trim());
    renderPlanCard(turn, safeSteps);
    if (safeSteps.length) {
      const planHtml = safeSteps.map(st => `<li><code>[${esc(st.status || 'pending')}]</code> ${esc(st.title)}</li>`).join('');
      addStepToTurn(turn, `<div class="text-slate-700"><div class="font-semibold text-blue-700">📋 执行计划更新</div><ul class="list-disc pl-4 mt-0.5">${planHtml}</ul></div>`, { tone: 'info' });
    }
  } else if (evName === 'error') {
    runState.hadError = true;
    runState.sawTerminal = true;
    stopActiveFocusTimer();
    cancelPendingTurnRender(turn);
    if (turn.rawText) {
      turn.root.dataset.rawText = turn.rawText;
      turn.body.innerHTML = renderMarkdown(turn.rawText);
    }
    const errMsg = ev.message || ev.detail || '服务端返回错误';
    turn.meta.innerHTML = `<span class="px-2 py-0.5 rounded-md bg-rose-50 text-rose-700 border border-rose-200 font-semibold">⚠️ 错误 ${esc(ev.code || '')}</span>`;
    appendTurnError(turn, errMsg);
  } else if (evName === 'subagent_update') {
    turn.subagents.classList.remove('hidden');
    subagentMap[ev.subagent] = ev;
    if (ev.status !== 'done' && ev.subagent) setTurnLiveFocus(turn, `并行子代理 ${ev.subagent} 执行中…`);
    turn.subagents.innerHTML = Object.values(subagentMap).map(sa => `
      <div class="p-2.5 rounded-xl border text-xs ${sa.status === 'done' ? 'bg-teal-50/70 border-teal-200' : 'bg-blue-50/60 border-blue-200 animate-pulse'}">
        <div class="flex justify-between font-mono font-semibold ${sa.status === 'done' ? 'text-teal-800' : 'text-blue-700'}">
          <span>🤖 ${esc(sa.subagent)}</span><span>${sa.status === 'done' ? (esc(sa.latency_ms) + 'ms') : '运行中'}</span>
        </div>
        <div class="text-slate-600 mt-1">${esc(sa.summary)}</div>
      </div>
    `).join('');
  } else if (evName === 'register_table') {
    renderRegisterTables(turn, ev.registers);
  } else if (evName === 'domain_card' && ev.card) {
    renderDomainCard(turn, ev.card);
  } else if (evName === 'citations') {
    renderCitations(turn, ev.citations);
    if (ev.kb_version) {
      document.getElementById('kv-kbv').textContent = 'v' + ev.kb_version;
      const sbKb = document.getElementById('sidebar-kb-badge');
      if (sbKb) sbKb.textContent = `KB v${ev.kb_version}`;
    }
  } else if (evName === 'token') {
    turn.rawText += (ev.delta || '');
    turn.root.dataset.rawText = turn.rawText;
    scheduleTurnMarkdownRender(turn);
  } else if (evName === 'approval_required') {
    runState.awaitingApproval = true;
    stopActiveFocusTimer();
    renderApprovalCard(turn, ev.pending_approval || ev, ev.session_id || STATE.sessionId, false);
    updateSessionContextBar({ awaitingApproval: true });
    scrollToBottom(true);
  } else if (evName === 'context_telemetry') {
    updateContextInspector(ev.telemetry);
  } else if (evName === 'done') {
    runState.sawTerminal = true;
    stopActiveFocusTimer();
    cancelPendingTurnRender(turn);
    if (!turn.rawText && ev.answer) {
      turn.rawText = String(ev.answer);
    }
    if (turn.rawText) {
      turn.root.dataset.rawText = turn.rawText;
      turn.body.innerHTML = renderMarkdown(turn.rawText);
    }
    // DSH 2 级收敛：推理完成后自动折叠为「已完成，用时 X.Xs · N 步」
    if (turn.stepCount > 0) {
      turn.stepsDetails.open = false;
      const secTxt = ev.latency_ms
        ? `${(Number(ev.latency_ms) / 1000).toFixed(1)}s`
        : `${((Date.now() - (turn.turnStartMs || Date.now())) / 1000).toFixed(1)}s`;
      turn.stepsLabel.textContent = `已完成，用时 ${secTxt} · ${turn.stepCount} 步`;
      if (turn.stepsBadge) turn.stepsBadge.textContent = `${turn.stepCount} 步`;
    }
    if (Array.isArray(ev.artifacts) && ev.artifacts.length) {
      renderArtifactsBlock(turn, ev.artifacts);
    }
    if (!runState.hadError) {
      const badges = [];
      if (runState.awaitingApproval || ev.status === 'awaiting_approval') {
        badges.push('<span data-pending-approval-badge="true" class="px-2 py-0.5 rounded-md bg-amber-50 text-amber-800 border border-amber-200 font-semibold">⏸ 等待人工审批</span>');
      }
      if (ev.model) badges.push(`<span class="px-2 py-0.5 rounded-md bg-slate-100 text-slate-700 font-mono">${esc(ev.model)}</span>`);
      if (ev.cache_hit) badges.push(`<span class="px-2 py-0.5 rounded-md bg-emerald-50 text-emerald-700 border border-emerald-200 font-semibold">⚡ 5D Cache 命中 (${esc(ev.latency_ms)}ms)</span>`);
      if (ev.verified === true) badges.push('<span class="px-2 py-0.5 rounded-md bg-emerald-50 text-emerald-700 border border-emerald-200 font-semibold">✓ Verifier 4/4 PASS</span>');
      if (Object.keys(subagentMap).length > 0) badges.push('<span class="px-2 py-0.5 rounded-md bg-teal-50 text-teal-700 border border-teal-200 font-semibold">🤝 Multi-Agent 并行</span>');
      if (ev.latency_ms) badges.push(`<span class="text-slate-400 font-mono">${esc(ev.latency_ms)} ms</span>`);
      turn.meta.innerHTML = badges.join('') || '<span class="text-slate-400">完成</span>';
      if (turn.usageNote) turn.usageNote.textContent = formatTurnUsageSummary(ev);
      recordSessionTurnTelemetry(ev, turn.stepCount);
      updateSessionTelemetryBar();
      setTurnFooterMeta(turn, ev, new Date().toISOString());
    }
    if (ev.context_telemetry) updateContextInspector(ev.context_telemetry);
    if (ev.quota) updateQuotaInspector(ev.quota);
    if (ev.message_id) {
      wireFeedbackButtons(turn, ev.session_id || STATE.sessionId, ev.message_id, ev.model);
    }
    if (runState.streamEpoch === STATE.streamEpoch) {
      await refreshSessions();
      refreshWorkspaceFiles();
      updateSessionContextBar({ awaitingApproval: Boolean(runState.awaitingApproval) });
    }
  }
}

export async function consumeSseResponse(resp, turn, subagentMap, runState) {
  const reader = resp.body.getReader();
  const decoder = new TextDecoder('utf-8');
  let buf = '';
  try {
    while (true) {
      if (runState.streamEpoch !== STATE.streamEpoch) break;
      const { done, value } = await reader.read();
      if (done) {
        buf += decoder.decode();
        break;
      }
      buf += decoder.decode(value, { stream: true });
      const frames = buf.split(/\r?\n\r?\n/);
      buf = frames.pop() || '';
      for (const frame of frames) {
        if (runState.streamEpoch !== STATE.streamEpoch) return;
        if (frame.trim()) await processSseFrame(frame, turn, subagentMap, runState);
      }
    }
    if (buf.trim() && runState.streamEpoch === STATE.streamEpoch) {
      for (const tail of buf.split(/\r?\n\r?\n/)) {
        if (runState.streamEpoch !== STATE.streamEpoch) return;
        if (tail.trim()) await processSseFrame(tail, turn, subagentMap, runState);
      }
    }
  } finally {
    try { reader.releaseLock(); } catch (_) {}
  }
}

export async function sendCurrentMessage() {
  return sendMessageDirect(null);
}

export async function sendMessageDirect(overrideText = null) {
  const inp = document.getElementById('chat-input');
  const fromComposer = overrideText === null;
  const text = fromComposer ? inp.value.trim() : String(overrideText || '').trim();
  const hasAttach = fromComposer && (STATE.pendingImageBase64 || STATE.pendingPresetId);

  // Antigravity 风格：流式运行中允许输入后续指令并排队，本轮完成后自动续发
  if (STATE.streaming) {
    if (fromComposer && text) {
      if (hasAttach) {
        showToast('请等待当前回答完成后再发送带图片附件的消息', 'warn', 2600);
        return;
      }
      const hadExisting = Boolean(STATE.queuedPrompt);
      setQueuedPrompt(hadExisting ? `${STATE.queuedPrompt}\n${text}` : text);
      inp.value = '';
      if (!SUPPORTS_FIELD_SIZING) inp.style.height = 'auto';
      saveCurrentComposerDraft();
      hideSlashMenu();
      syncComposerActionButtons();
      showToast(hadExisting ? '已合并追加至排队消息，本轮完成后自动发送' : '已加入下一轮排队，本轮完成后自动发送', 'info', 2200);
    }
    return;
  }

  if (!text && !hasAttach) return;

  const msgText = text || '请分析这张图片。';
  STATE.lastUserPrompt = msgText;
  if (STATE.promptHistory[STATE.promptHistory.length - 1] !== msgText) {
    STATE.promptHistory.push(msgText);
    if (STATE.promptHistory.length > 40) STATE.promptHistory.shift();
  }
  STATE.promptHistoryIdx = STATE.promptHistory.length;

  if (fromComposer) {
    inp.value = '';
    if (!SUPPORTS_FIELD_SIZING) inp.style.height = 'auto';
    STATE.draftsBySession.delete(STATE.sessionId || '__new__');
  }
  hideSlashMenu();

  const attachSummary = [];
  if (fromComposer && STATE.pendingImageName) attachSummary.push({ type: 'image', name: STATE.pendingImageName });
  if (fromComposer && STATE.pendingPresetId) attachSummary.push({ type: 'preset', preset_id: STATE.pendingPresetId });
  appendUserBubble(msgText, attachSummary);

  const { provider, model } = getSelectedModel();
  const payload = {
    session_id: STATE.sessionId,
    message: msgText,
    enabled_plugins: STATE.enabledPlugins,
    provider,
    model,
    use_cache: document.getElementById('cache-toggle').checked,
    image_base64: fromComposer ? STATE.pendingImageBase64 : null,
    image_mime: fromComposer ? STATE.pendingImageMime : 'image/png',
    preset_diagram_id: fromComposer ? STATE.pendingPresetId : null,
    permission_preset: STATE.permissionPreset || 'guarded_standard',
  };
  if (fromComposer) clearAttachments();

  const turn = createAssistantTurn(msgText);
  const myEpoch = ++STATE.streamEpoch;
  const myAuthEpoch = STATE.authEpoch;
  STATE.streaming = true;
  STATE.lastEventId = '';
  const controller = new AbortController();
  STATE.streamAbortController = controller;
  STATE.activeFocusStartMs = Date.now();
  setTurnLiveFocus(turn, '正在建立流式推理…');
  stopActiveFocusTimer();
  STATE.activeFocusStartMs = Date.now();
  STATE.activeFocusLabel = '正在建立流式推理…';
  STATE.activeFocusTimer = setInterval(() => {
    if (!STATE.streaming || myEpoch !== STATE.streamEpoch) {
      stopActiveFocusTimer();
      return;
    }
    const sec = ((Date.now() - STATE.activeFocusStartMs) / 1000).toFixed(1);
    const secEl = turn.meta.querySelector('.turn-live-sec');
    if (secEl) secEl.textContent = `${sec}s`;
    const liveEl = document.getElementById('composer-live-timer');
    if (liveEl) liveEl.textContent = `运行中 ${sec}s`;
    if (turn.stepCount > 0 && turn.stepsLabel) {
      turn.stepsLabel.textContent = `分析与执行中，用时 ${sec}s · ${turn.stepCount} 步`;
    }
    updateSessionContextBar({ focusLabel: STATE.activeFocusLabel });
  }, 200);
  updateSessionTelemetryBar();
  syncComposerActionButtons();
  renderSessionList();

  const subagentMap = {};
  const runState = { sawTerminal: false, hadError: false, awaitingApproval: false, streamEpoch: myEpoch };
  let autoDispatchNext = '';
  let dispatchGuard = null;
  try {
    const resp = await apiFetch('/chat/stream', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
      signal: controller.signal,
    });
    if (myEpoch !== STATE.streamEpoch || myAuthEpoch !== STATE.authEpoch) return;
    STATE.activeRunId = resp.headers.get('X-Run-Id');
    if (!resp.ok) {
      const errData = await safeJson(resp, null);
      const errDetail = errData ? formatApiError(errData, resp.status) : await resp.text().catch(() => `HTTP ${resp.status}`);
      turn.meta.innerHTML = `<span class="px-2 py-0.5 rounded-md bg-rose-50 text-rose-700 border border-rose-200 font-semibold">⚠️ HTTP ${resp.status}</span>`;
      appendTurnError(turn, `HTTP ${resp.status}: ${errDetail}`);
      return;
    }

    try {
      await consumeSseResponse(resp, turn, subagentMap, runState);
      if (!runState.sawTerminal && myEpoch === STATE.streamEpoch && !controller.signal.aborted) {
        throw new Error('流式连接在收到结束事件前意外中断');
      }
    } catch (streamErr) {
      // 网络抖动或代理提前关闭连接时，自动使用 Last-Event-ID 续传补帧（用户主动取消/切会话除外）
      if (streamErr?.name === 'AbortError' || myEpoch !== STATE.streamEpoch || !STATE.activeRunId) throw streamErr;
      let recovered = false;
      for (let retry = 1; retry <= 2 && !runState.sawTerminal && myEpoch === STATE.streamEpoch; retry++) {
        await new Promise(r => setTimeout(r, 600 * retry));
        if (myEpoch !== STATE.streamEpoch || controller.signal.aborted) break;
        const cursor = STATE.lastEventId || '0-0';
        try {
          const rRep = await apiFetch(
            `/streams/${encodeURIComponent(STATE.activeRunId)}/replay?last_event_id=${encodeURIComponent(cursor)}`,
            {
              headers: { 'Last-Event-ID': cursor },
              signal: controller.signal,
            },
          );
          if (rRep && rRep.ok) {
            addStepToTurn(turn, `<div class="text-amber-700 text-[11px]">🔄 网络抖动已触发 SSE Last-Event-ID (${esc(cursor)}) 断线续传（第 ${retry} 次）</div>`, { autoExpand: true, tone: 'warn' });
            await consumeSseResponse(rRep, turn, subagentMap, runState);
            if (runState.sawTerminal) {
              recovered = true;
              break;
            }
          }
        } catch (replayErr) {
          if (replayErr?.name === 'AbortError') throw replayErr;
        }
      }
      if (!recovered && !runState.sawTerminal) throw streamErr;
    }
  } catch (err) {
    if (myEpoch !== STATE.streamEpoch || myAuthEpoch !== STATE.authEpoch) return;
    stopActiveFocusTimer();
    cancelPendingTurnRender(turn);
    if (turn.rawText) {
      turn.root.dataset.rawText = turn.rawText;
      turn.body.innerHTML = renderMarkdown(turn.rawText);
    }
    if (err && err.name === 'AbortError') {
      turn.meta.innerHTML = '<span class="px-2 py-0.5 rounded-md bg-amber-50 text-amber-700 border border-amber-200 font-semibold">⏹ 已中止生成</span>';
      if (!turn.rawText) {
        turn.body.innerHTML = '<p class="text-xs italic text-slate-500">已由用户主动中止本次生成。</p>';
      }
    } else {
      turn.meta.innerHTML = '<span class="px-2 py-0.5 rounded-md bg-rose-50 text-rose-700 border border-rose-200 font-semibold">⚠️ 连接中断</span>';
      appendTurnError(turn, `流式连接异常：${err?.message || '未知错误'}`);
    }
  } finally {
    if (myEpoch === STATE.streamEpoch) {
      stopActiveFocusTimer();
      STATE.streaming = false;
      STATE.activeRunId = null;
      STATE.streamAbortController = null;
      syncComposerActionButtons();
      renderSessionList();
      updateSessionContextBar({ awaitingApproval: Boolean(runState.awaitingApproval) });
      scrollToBottom(false);
      if (runState.sawTerminal && !runState.hadError && !runState.awaitingApproval && !controller.signal.aborted && STATE.queuedPrompt) {
        autoDispatchNext = STATE.queuedPrompt;
        dispatchGuard = { epoch: STATE.streamEpoch, authEpoch: STATE.authEpoch, sessionId: STATE.sessionId };
        clearQueuedPrompt();
      } else if (STATE.queuedPrompt) {
        mergeQueuedIntoComposer();
        showToast(
          runState.awaitingApproval
            ? '当前回合等待人工审批，排队消息已安全回填至输入框'
            : '当前回合未正常结束，排队消息已安全回填至输入框',
          'warn',
          3200,
        );
      }
    }
  }
  if (autoDispatchNext && dispatchGuard) {
    const guard = dispatchGuard;
    setTimeout(() => {
      if (
        STATE.streamEpoch !== guard.epoch
        || STATE.authEpoch !== guard.authEpoch
        || STATE.sessionId !== guard.sessionId
        || !STATE.principal
        || STATE.streaming
      ) {
        return;
      }
      sendMessageDirect(autoDispatchNext);
    }, 40);
  }
}

// ==================== 外部 MCP 弹窗逻辑 ====================
export function openMcpModal() {
  document.getElementById('mcp-modal-msg').textContent = '';
  document.getElementById('mcp-modal').classList.remove('hidden');
}
export function closeMcpModal() { document.getElementById('mcp-modal').classList.add('hidden'); }
export async function submitConnectMcp() {
  const msg = document.getElementById('mcp-modal-msg');
  const submitBtn = document.getElementById('mcp-modal-submit');
  if (submitBtn) submitBtn.disabled = true;
  msg.className = 'text-xs text-blue-600';
  msg.textContent = '正在执行 SSRF 校验并探测 tools/list...';
  const tokenVal = document.getElementById('mcp-token').value.trim();
  try {
    const resp = await apiFetch('/plugins/mcp/connect', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        name: document.getElementById('mcp-name').value.trim(),
        url: document.getElementById('mcp-url').value.trim(),
        owner_scope: document.getElementById('mcp-scope').value,
        default_risk_level: document.getElementById('mcp-risk').value,
        auth_headers: tokenVal ? { Authorization: `Bearer ${tokenVal}` } : null,
      }),
    });
    const data = await safeJson(resp, {});
    if (!resp.ok) {
      msg.className = 'text-xs text-rose-600';
      msg.textContent = `接入失败：${formatApiError(data, resp.status)}`;
      return;
    }
    document.getElementById('mcp-token').value = '';
    msg.className = 'text-xs text-emerald-700 font-medium';
    msg.textContent = `✅ 已接入并发现 ${data.tool_count || 0} 个工具！`;
    await reloadPluginsAndSessions();
    setTimeout(closeMcpModal, 850);
    showToast(`外部 MCP「${data.name || ''}」已接入（${data.tool_count || 0} 个工具）`, 'success');
  } catch (err) {
    msg.className = 'text-xs text-rose-600';
    msg.textContent = `接入请求异常：${err?.message || '网络错误'}`;
  } finally {
    if (submitBtn) submitBtn.disabled = false;
  }
}
export async function disconnectRuntimeMcp(serverId, serverName = '') {
  const ok = await askConfirm({
    title: '断开外部 MCP Server？',
    desc: `确认断开「${serverName || serverId}」并销毁加密存储的凭据？`,
    confirmText: '确认断开',
  });
  if (!ok) return;
  const resp = await apiFetch(`/plugins/mcp/${encodeURIComponent(serverId)}`, { method: 'DELETE' }).catch(() => null);
  if (!resp || !resp.ok) {
    const err = resp ? await safeJson(resp, {}) : {};
    showToast(`断开外部 MCP 失败：${resp ? formatApiError(err, resp.status) : '网络异常'}`, 'error');
    return;
  }
  await reloadPluginsAndSessions();
  showToast(`已断开外部 MCP「${serverName || serverId}」`, 'info', 2200);
}

// ==================== 个人 API Key 弹窗逻辑 ====================
export async function openApiKeyModal() {
  hidePopoverSafe('user-menu-popover');
  const b = document.getElementById('new-apikey-banner');
  if (b) {
    b.textContent = '';
    b.classList.add('hidden');
  }
  document.getElementById('apikey-modal').classList.remove('hidden');
  await refreshApiKeys();
}
export function closeApiKeyModal() {
  const b = document.getElementById('new-apikey-banner');
  if (b) {
    b.textContent = '';
    b.classList.add('hidden');
  }
  document.getElementById('apikey-modal').classList.add('hidden');
}
export async function refreshApiKeys() {
  const list = await apiFetch('/auth/api-keys').then(r => (r.ok ? safeJson(r, []) : [])).catch(() => []);
  const box = document.getElementById('apikey-list');
  box.innerHTML = list.length ? list.map(k => `
    <div class="py-2 flex items-center justify-between gap-2">
      <div>
        <div class="font-semibold text-slate-800">${esc(k.name)} <code class="font-mono text-blue-700">${esc(k.key_prefix)}...</code></div>
        <div class="text-[10px] text-slate-400 font-mono">Scopes: ${esc((k.scopes || []).join(', '))} ${k.revoked_at ? '· 已吊销' : ''}</div>
      </div>
      ${k.revoked_at ? '<span class="text-[10px] text-slate-400">已吊销</span>' : `<button type="button" data-revoke-key-id="${esc(k.key_id)}" data-revoke-key-name="${esc(k.name)}" class="apikey-revoke-btn text-rose-600 hover:underline font-medium">吊销</button>`}
    </div>
  `).join('') : '<div class="py-4 text-center text-slate-400">暂无 API Key，点击上方签发个人 Key</div>';
}
export async function createApiKey() {
  const name = document.getElementById('new-apikey-name').value.trim() || 'personal-key';
  const scopeMode = document.getElementById('new-apikey-scope').value;
  const scopes = scopeMode === 'write' ? ['chat', 'rag', 'tools:read', 'tools:write'] : ['chat', 'rag', 'tools:read'];
  const b = document.getElementById('new-apikey-banner');
  const createBtn = document.getElementById('apikey-create-btn');
  if (createBtn) createBtn.disabled = true;
  try {
    const resp = await apiFetch('/auth/api-keys', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name, scopes }),
    });
    const data = await safeJson(resp, {});
    if (resp.ok && data.plaintext_key) {
      b.className = 'p-2.5 rounded-lg bg-emerald-50 border border-emerald-200 text-xs text-emerald-900 font-mono break-all';
      b.textContent = `仅展示一次，请妥善保存：${data.plaintext_key}`;
      b.classList.remove('hidden');
      document.getElementById('new-apikey-name').value = '';
      await refreshApiKeys();
    } else {
      b.className = 'p-2.5 rounded-lg bg-rose-50 border border-rose-200 text-xs text-rose-700 break-all';
      b.textContent = `签发失败：${formatApiError(data, resp.status)}`;
      b.classList.remove('hidden');
    }
  } catch (err) {
    b.className = 'p-2.5 rounded-lg bg-rose-50 border border-rose-200 text-xs text-rose-700 break-all';
    b.textContent = `签发请求异常：${err?.message || '网络错误'}`;
    b.classList.remove('hidden');
  } finally {
    if (createBtn) createBtn.disabled = false;
  }
}
export async function revokeApiKey(keyId, keyName = '') {
  const ok = await askConfirm({
    title: '吊销个人 API Key？',
    desc: `确认立即吊销密钥「${keyName || keyId}」？吊销后所有使用该密钥的自动化脚本将立即失效。`,
    confirmText: '确认吊销',
  });
  if (!ok) return;
  const resp = await apiFetch(`/auth/api-keys/${encodeURIComponent(keyId)}`, { method: 'DELETE' }).catch(() => null);
  if (!resp || !resp.ok) {
    const err = resp ? await safeJson(resp, {}) : {};
    showToast(`吊销 API Key 失败：${resp ? formatApiError(err, resp.status) : '网络异常'}`, 'error');
    return;
  }
  await refreshApiKeys();
  showToast(`已吊销密钥「${keyName || keyId}」`, 'info', 2200);
}

// ==================== Antigravity 原生 <dialog> 命令面板 (Ctrl+K) ====================
export function buildCommandPaletteItems(query) {
  const q = String(query || '').trim().toLowerCase();
  const all = [];

  all.push(
    {
      group: '快捷操作',
      icon: '＋',
      title: '新建对话',
      subtitle: '清空当前上下文并开启全新隔离会话',
      shortcut: 'New',
      keywords: 'new chat session 新建 对话',
      run: () => startNewSession(),
    },
    {
      group: '视图导航',
      icon: '◎',
      title: '打开插件与 MCP 管理页',
      subtitle: '全屏启用/停用内置插件、配置外部 MCP 与快捷指令',
      shortcut: 'Plugins',
      keywords: 'plugins mcp 插件 管理',
      run: () => switchMainView('plugins'),
    },
    {
      group: '视图导航',
      icon: '▤',
      title: '打开站级态势视图',
      subtitle: '查看 BBU→HUB→RRU 拓扑、离线日志包与问题单快捷入口',
      shortcut: 'Site Ops',
      keywords: 'site topology oam bbu hub rru 站级 态势 拓扑 日志',
      run: () => switchMainView('site-ops'),
    },
    {
      group: '视图导航',
      icon: '◫',
      title: '展开右侧运行遥测抽屉',
      subtitle: '查看 L0/L1/L2 预算、KV Cache 前缀、FinOps 配额与生效约束',
      shortcut: 'Telemetry',
      keywords: 'context telemetry kv cache quota 运行 遥测 预算',
      run: () => setInspectorOpen(true, 'telemetry'),
    },
    {
      group: '视图导航',
      icon: '≡',
      title: '查看当前会话执行轨迹',
      subtitle: '按本地时间检视工具调用、审批决策与运行态快照账本',
      shortcut: '轨迹',
      keywords: 'trajectory ledger events 轨迹 账本',
      run: () => openSessionTrajectory(),
    },
    {
      group: '快捷操作',
      icon: '🗜️',
      title: '压缩当前上下文 (/compact)',
      subtitle: '将历史多轮浓缩为高密度上下文锚点',
      shortcut: '/compact',
      keywords: 'compact 压缩 上下文',
      run: () => runCompact(),
    },
    {
      group: '快捷操作',
      icon: '⑂',
      title: '分叉当前会话（假设排障分支）',
      subtitle: '克隆当前消息历史与事件账本，独立尝试其他排障方案',
      shortcut: 'Fork',
      keywords: 'fork branch 分叉 分支 假设',
      run: () => forkCurrentSession(),
    },
    {
      group: '快捷操作',
      icon: '↓',
      title: '导出当前对话为 Markdown',
      subtitle: '本地打包当前对话流为 .md 文件',
      shortcut: 'MD',
      keywords: 'export markdown download 导出',
      run: () => exportCurrentSessionMarkdown(),
    },
    {
      group: '快捷操作',
      icon: '☰',
      title: '展开 / 收起左侧会话栏',
      subtitle: '释放横向阅读与多栏工作区空间',
      shortcut: 'Ctrl+B',
      keywords: 'sidebar left 侧栏 收起',
      run: () => toggleLeftSidebar(),
    },
    {
      group: '快捷操作',
      icon: '📑',
      title: '展开 / 收起右侧引用与遥测抽屉',
      subtitle: '查看原文溯源、工作区文件与实时预算',
      shortcut: 'Ctrl+.',
      keywords: 'drawer inspector artifacts telemetry 抽屉 遥测 引用',
      run: () => toggleInspector(),
    },
  );

  if (STATE.policy?.allow_admin_observability) {
    all.push({
      group: '快捷操作',
      icon: '📊',
      title: '打开监控与静态 IAM 后台',
      subtitle: '跳转 /admin 查看 KPI、Trace 与 RBAC 治理',
      shortcut: '/admin',
      keywords: 'admin iam metrics telemetry 后台 监控',
      run: () => { window.location.href = '/admin'; },
    });
  }

  for (const m of (STATE.models || []).filter(x => x.available)) {
    const val = `${m.provider}|${m.id}`;
    const sel = getSelectedModel();
    const isCurrent = sel.provider === m.provider && sel.model === m.id;
    all.push({
      group: '切换推理模型',
      icon: isCurrent ? '●' : '○',
      title: m.label || m.id,
      subtitle: `${m.provider} · ${m.badge || ''}${isCurrent ? '（当前已选）' : ''}`,
      shortcut: isCurrent ? '当前' : '切换',
      keywords: `model ${m.id} ${m.label} ${m.provider} 模型`,
      run: () => {
        selectModelByKey(val, { save: true, toast: true });
      },
    });
  }

  for (const p of (STATE.plugins || []).filter(x => x.permitted !== false)) {
    const on = STATE.enabledPlugins.includes(p.name);
    all.push({
      group: '插件启停',
      icon: '🧩',
      title: `${on ? '停用' : '启用'}插件：${p.name}`,
      subtitle: `${p.display_name || p.name} · ${p.access_mode || 'read-only'}`,
      shortcut: on ? '已启用' : '未启用',
      keywords: `plugin ${p.name} ${p.display_name || ''} 插件`,
      run: () => {
        togglePlugin(p.name, !on);
        showToast(`${!on ? '已启用' : '已停用'}插件 ${p.name}`, 'info', 1800);
      },
    });
  }

  for (const sc of getDynamicSlashItems().slice(0, 8)) {
    all.push({
      group: '快捷指令',
      icon: '⌘',
      title: sc.cmd.trim(),
      subtitle: sc.desc || '',
      shortcut: '填入',
      keywords: `slash ${sc.cmd} ${sc.desc || ''} 指令`,
      run: () => insertSlash(sc.cmd),
    });
  }

  for (const s of (STATE.sessions || []).slice(0, 12)) {
    all.push({
      group: '历史会话',
      icon: '💬',
      title: s.title || '新对话',
      subtitle: `${s.message_count || 0} 条消息`,
      shortcut: s.session_id === STATE.sessionId ? '当前' : '打开',
      keywords: `session ${s.title || ''} 会话`,
      run: () => loadSession(s.session_id),
    });
  }

  if (!q) {
    const caps = { '快捷操作': 5, '历史会话': 5, '切换推理模型': 3, '插件启停': 4, '快捷指令': 4 };
    const counts = {};
    const balanced = [];
    const order = ['快捷操作', '历史会话', '切换推理模型', '插件启停', '快捷指令'];
    for (const grp of order) {
      for (const it of all) {
        if (it.group !== grp) continue;
        counts[grp] = (counts[grp] || 0) + 1;
        if (counts[grp] <= (caps[grp] || 4)) balanced.push(it);
      }
    }
    return balanced;
  }
  return all.filter(it =>
    it.title.toLowerCase().includes(q)
    || it.subtitle.toLowerCase().includes(q)
    || it.group.toLowerCase().includes(q)
    || it.keywords.toLowerCase().includes(q)
  ).slice(0, 18);
}

export function hasBlockingModalOpen() {
  if (!document.getElementById('login-modal')?.classList.contains('hidden')) return true;
  if (!document.getElementById('mcp-modal')?.classList.contains('hidden')) return true;
  if (!document.getElementById('apikey-modal')?.classList.contains('hidden')) return true;
  return Boolean(document.querySelector('dialog[open]:not(#cmd-palette-dialog)'));
}

export function renderCommandPaletteList() {
  const listEl = document.getElementById('cmd-palette-list');
  const inp = document.getElementById('cmd-palette-input');
  if (!listEl) return;
  const items = STATE.cmdItems;
  if (!items.length) {
    listEl.innerHTML = '<div class="py-6 text-center text-xs text-slate-400">未找到匹配的命令或会话</div>';
    inp?.removeAttribute('aria-activedescendant');
    return;
  }
  STATE.cmdActiveIdx = Math.max(0, Math.min(STATE.cmdActiveIdx, items.length - 1));
  let lastGroup = '';
  const out = [];
  items.forEach((it, idx) => {
    if (it.group !== lastGroup) {
      lastGroup = it.group;
      out.push(`<div class="px-2 pt-2 pb-1 text-[10px] font-semibold uppercase tracking-wider text-slate-400">${esc(it.group)}</div>`);
    }
    const active = idx === STATE.cmdActiveIdx;
    out.push(`
      <button type="button" id="cmd-opt-${idx}" role="option" aria-selected="${active ? 'true' : 'false'}" data-cmd-idx="${idx}" class="cmd-item w-full flex items-center justify-between gap-2 px-2.5 py-2 rounded-lg text-left hover:bg-slate-100 transition ${active ? 'is-active' : 'text-slate-700'}">
        <div class="flex items-center gap-2 min-w-0">
          <span class="w-4 text-center shrink-0">${esc(it.icon)}</span>
          <div class="min-w-0">
            <div class="font-medium truncate">${esc(it.title)}</div>
            ${it.subtitle ? `<div class="text-[11px] text-slate-400 truncate">${esc(it.subtitle)}</div>` : ''}
          </div>
        </div>
        ${it.shortcut ? `<span class="px-1.5 py-0.5 rounded bg-slate-100 text-slate-500 font-mono text-[10px] shrink-0">${esc(it.shortcut)}</span>` : ''}
      </button>
    `);
  });
  listEl.innerHTML = out.join('');
  inp?.setAttribute('aria-activedescendant', `cmd-opt-${STATE.cmdActiveIdx}`);
  listEl.querySelector('.cmd-item.is-active')?.scrollIntoView({ block: 'nearest' });
}

export function openCommandPalette() {
  if (!STATE.principal || hasBlockingModalOpen()) return;
  const dlg = document.getElementById('cmd-palette-dialog');
  const inp = document.getElementById('cmd-palette-input');
  if (!dlg || typeof dlg.showModal !== 'function') return;
  if (dlg.open) {
    dlg.close();
    return;
  }
  if (inp) inp.value = '';
  STATE.cmdActiveIdx = 0;
  STATE.cmdItems = buildCommandPaletteItems('');
  renderCommandPaletteList();
  dlg.showModal();
  inp?.focus();
}

export function executeCommandPaletteItem(idx) {
  const item = STATE.cmdItems[idx];
  const dlg = document.getElementById('cmd-palette-dialog');
  if (dlg?.open) dlg.close();
  if (item && typeof item.run === 'function') item.run();
}
