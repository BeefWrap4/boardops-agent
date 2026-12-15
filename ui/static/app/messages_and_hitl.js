// BoardOps-Agent v5.3 Message Rendering, Domain Cards, HITL Takeover & Attachments
import { syncChatEmptyLayout } from './auth_and_plugins.js';
import { refreshWorkspaceFiles, renderCitationListStrip, syncComposerActionButtons, updateDrawerBadgeCount, updateSessionContextBar } from './drawer_and_model.js';
import { forkCurrentSession, formatLocalTime, recordSessionTurnTelemetry, refreshSessions } from './sessions_and_telemetry.js';
import { ALLOWED_IMAGE_MIMES, MAX_CLIENT_IMAGE_BYTES, STATE, SUPPORTS_FIELD_SIZING } from './state.js';
import { scrollToBottom, sendMessageDirect } from './stream_and_modals.js';
import { apiFetch, copyTextWithFeedback, esc, formatApiError, hidePopoverSafe, renderMarkdown, safeJson, showToast } from './utils.js';

// ==================== 消息渲染（DSH 极简 2 级步骤卡 + IN/OUT + 交付物 + 扁平操作栏） ====================
export function appendUserBubble(text, attachments = [], messageId = null) {
  document.getElementById('welcome-view').classList.add('hidden');
  syncChatEmptyLayout();
  const thread = document.getElementById('chat-thread');
  const wrap = document.createElement('div');
  wrap.className = 'chat-turn-item group flex flex-col items-end gap-1';
  wrap.dataset.turnRole = 'user';
  wrap.dataset.rawText = String(text || '');
  if (messageId) wrap.dataset.messageId = String(messageId);
  const attachHtml = (attachments || []).map(a =>
    `<span class="inline-flex items-center gap-1 px-2 py-0.5 rounded-md bg-white border border-slate-200 text-slate-600 text-[11px] font-mono">${esc(a.preset_id || a.name || a.type)}</span>`
  ).join('');
  wrap.innerHTML = `
    <div class="max-w-[82%] bg-slate-100 text-slate-900 border border-slate-200/70 rounded-2xl rounded-br-sm px-4 py-2.5 space-y-1.5">
      ${attachHtml ? `<div class="flex flex-wrap gap-1">${attachHtml}</div>` : ''}
      <div class="user-msg-text text-sm whitespace-pre-wrap leading-relaxed">${esc(text)}</div>
    </div>
    <div class="user-turn-actions flex items-center gap-1 text-[11px] text-slate-400 opacity-0 group-hover:opacity-100 group-focus-within:opacity-100 transition pr-1">
      <button type="button" class="copy-user-btn px-1.5 py-0.5 rounded hover:bg-slate-100 hover:text-slate-700 transition" title="复制提示词">复制</button>
      <span class="sr-only" role="status"></span>
      <button type="button" class="edit-user-btn px-1.5 py-0.5 rounded hover:bg-slate-100 hover:text-slate-900 transition" title="载入输入框编辑并重发">编辑重发</button>
      <button type="button" class="fork-user-btn px-1.5 py-0.5 rounded hover:bg-slate-100 hover:text-slate-900 transition" title="从这一轮对话分叉到新分支会话">从此轮分叉</button>
    </div>
  `;
  wrap.querySelector('.copy-user-btn')?.addEventListener('click', e => {
    copyTextWithFeedback(e.currentTarget, String(text || ''), '已复制 ✓');
  });
  wrap.querySelector('.edit-user-btn')?.addEventListener('click', () => {
    const inp = document.getElementById('chat-input');
    if (!inp) return;
    inp.value = String(text || '');
    if (!SUPPORTS_FIELD_SIZING) {
      inp.style.height = 'auto';
      inp.style.height = `${Math.min(inp.scrollHeight, 176)}px`;
    }
    syncComposerActionButtons();
    inp.focus();
  });
  wrap.querySelector('.fork-user-btn')?.addEventListener('click', () => {
    forkCurrentSession(messageId || null);
  });
  thread.appendChild(wrap);
  updateSessionContextBar();
  scrollToBottom(true);
}

export function createAssistantTurn(promptForRegen = '') {
  document.getElementById('welcome-view').classList.add('hidden');
  syncChatEmptyLayout();
  const thread = document.getElementById('chat-thread');
  const wrap = document.createElement('div');
  wrap.className = 'chat-turn-item flex items-start gap-3';
  wrap.dataset.turnRole = 'assistant';
  wrap.dataset.rawText = '';
  wrap.innerHTML = `
    <div class="w-7 h-7 rounded-lg bg-slate-900 text-white flex items-center justify-center text-[11px] font-mono font-bold shrink-0 mt-0.5 shadow-xs">BO</div>
    <div class="flex-1 min-w-0 bg-white border border-slate-200/80 rounded-2xl rounded-tl-sm p-4 space-y-3">
      <div class="flex items-center justify-between gap-2 flex-wrap">
        <div class="turn-meta flex items-center gap-1.5 flex-wrap text-[11px]"></div>
        <div class="turn-usage-note text-[10px] font-mono text-slate-400"></div>
      </div>
      <div class="turn-plan hidden rounded-xl bg-slate-50 border border-slate-200/80 px-3 py-2.5 text-xs space-y-1.5"></div>
      <div class="turn-subagents hidden grid grid-cols-1 sm:grid-cols-2 gap-2"></div>
      <details class="turn-steps hidden rounded-xl bg-sidebar border border-slate-200/80 px-3 py-2 text-xs">
        <summary class="font-medium text-slate-600 select-none">
          <span class="steps-summary-lead">
            <span class="turn-steps-label truncate">分析与执行中…</span>
          </span>
          <span class="turn-steps-badge text-[10px] font-mono text-slate-400 shrink-0"></span>
        </summary>
        <div class="turn-steps-body step-timeline mt-2 space-y-1.5 border-t border-slate-200/80 pt-2"></div>
      </details>
      <div class="turn-registers hidden space-y-2"></div>
      <div class="turn-domain-cards hidden space-y-2"></div>
      <div class="turn-body prose-msg text-sm text-slate-800"></div>
      <div class="turn-error hidden space-y-1.5"></div>
      <div class="turn-citations hidden flex flex-wrap gap-1.5 pt-1.5 border-t border-slate-100"></div>
      <div class="turn-artifacts hidden space-y-1.5 pt-1.5 border-t border-slate-100"></div>
      <div class="turn-approval hidden space-y-2"></div>
      <div class="turn-footer flex items-center justify-between gap-2 flex-wrap pt-2 border-t border-slate-100 text-[11px] text-slate-400">
        <div class="turn-actions flex items-center gap-1 flex-wrap">
          <button type="button" class="copy-turn-btn min-h-[24px] px-2 py-0.5 rounded-md hover:bg-slate-100 hover:text-slate-800 transition" title="复制完整回答">复制</button>
          <span class="sr-only" role="status"></span>
          <span class="turn-feedback hidden inline-flex items-center gap-0.5">
            <button type="button" class="fb-up min-h-[24px] px-1.5 py-0.5 rounded-md text-slate-400 hover:bg-slate-100 hover:text-slate-800 transition" title="正向反馈" aria-label="正向反馈">👍</button>
            <button type="button" class="fb-down min-h-[24px] px-1.5 py-0.5 rounded-md text-slate-400 hover:bg-slate-100 hover:text-slate-800 transition" title="改进反馈" aria-label="改进反馈">👎</button>
          </span>
          <button type="button" class="fork-turn-btn hidden min-h-[24px] px-2 py-0.5 rounded-md hover:bg-slate-100 hover:text-slate-800 transition" title="从本条回答处在新对话中分叉">在新对话中分支</button>
          ${promptForRegen ? `<button type="button" class="regen-turn-btn min-h-[24px] px-2 py-0.5 rounded-md hover:bg-slate-100 hover:text-slate-900 transition" title="使用当前模型重新生成">↻ 重试</button>` : ''}
        </div>
        <div class="flex items-center gap-2 font-mono text-[10px] text-slate-400">
          <button type="button" class="turn-usage-btn hidden px-1.5 py-0.5 rounded hover:bg-slate-100 hover:text-slate-700 transition" title="点击查看本轮 Token 与耗时明细"></button>
          <span class="turn-time-label"></span>
        </div>
      </div>
    </div>
  `;
  thread.appendChild(wrap);
  const turn = {
    root: wrap,
    meta: wrap.querySelector('.turn-meta'),
    usageNote: wrap.querySelector('.turn-usage-note'),
    planBox: wrap.querySelector('.turn-plan'),
    subagents: wrap.querySelector('.turn-subagents'),
    stepsDetails: wrap.querySelector('.turn-steps'),
    stepsLabel: wrap.querySelector('.turn-steps-label'),
    stepsBadge: wrap.querySelector('.turn-steps-badge'),
    stepsBody: wrap.querySelector('.turn-steps-body'),
    regBox: wrap.querySelector('.turn-registers'),
    domainCardsBox: wrap.querySelector('.turn-domain-cards'),
    body: wrap.querySelector('.turn-body'),
    errorBox: wrap.querySelector('.turn-error'),
    citesBox: wrap.querySelector('.turn-citations'),
    artifactsBox: wrap.querySelector('.turn-artifacts'),
    approvalBox: wrap.querySelector('.turn-approval'),
    feedbackBar: wrap.querySelector('.turn-feedback'),
    forkTurnBtn: wrap.querySelector('.fork-turn-btn'),
    usageBtn: wrap.querySelector('.turn-usage-btn'),
    timeLabel: wrap.querySelector('.turn-time-label'),
    stepCount: 0,
    toolNames: [],
    rawText: '',
    promptForRegen,
    turnStartMs: Date.now(),
    usageMeta: null,
    rafPending: false,
    rafId: null,
    seenCitationKeys: new Set(),
    seenRegKeys: new Set(),
    seenApprovalIds: new Set(),
    seenArtifactPaths: new Set(),
  };
  wrap.querySelector('.copy-turn-btn')?.addEventListener('click', e => {
    const txt = turn.rawText || turn.body.innerText.trim();
    copyTextWithFeedback(e.currentTarget, txt, '已复制 ✓');
  });
  wrap.querySelector('.regen-turn-btn')?.addEventListener('click', () => {
    if (STATE.streaming || !turn.promptForRegen) return;
    sendMessageDirect(turn.promptForRegen);
  });
  turn.usageBtn?.addEventListener('click', e => {
    if (turn.usageMeta) openTurnUsagePopover(e.currentTarget, turn.usageMeta);
  });
  scrollToBottom(false);
  return turn;
}

export function setTurnLiveFocus(turn, label) {
  if (!turn?.meta) return;
  const clean = String(label || '正在推理…').trim();
  STATE.activeFocusLabel = clean;
  const sec = STATE.activeFocusStartMs ? ((Date.now() - STATE.activeFocusStartMs) / 1000).toFixed(1) : '0.0';
  turn.meta.innerHTML = `<span class="inline-flex items-center gap-1.5 px-2.5 py-0.5 rounded-full bg-blue-50 text-blue-700 border border-blue-200 font-medium"><span class="w-1.5 h-1.5 rounded-full bg-blue-600 animate-pulse"></span><span>${esc(clean)}</span><span class="turn-live-sec font-mono text-[10px] text-blue-500">${esc(sec)}s</span></span>`;
  updateSessionContextBar({ focusLabel: clean });
}

export function formatTurnUsageSummary(meta) {
  if (!meta) return '';
  const parts = [];
  const inT = Number(meta.input_tokens || 0);
  const outT = Number(meta.output_tokens || 0);
  const cachedT = Number(meta.cached_tokens || 0);
  if (inT > 0 || outT > 0) parts.push(`↑${inT} ↓${outT} tok`);
  if (cachedT > 0 && inT > 0) {
    const pct = Math.min(100, Math.round((cachedT / inT) * 100));
    parts.push(`KV ${pct}%`);
  }
  return parts.join(' · ');
}

export function cancelPendingTurnRender(turn) {
  if (turn.rafId != null) {
    cancelAnimationFrame(turn.rafId);
    turn.rafId = null;
  }
  turn.rafPending = false;
}

export function appendTurnError(turn, errMsg) {
  if (!turn?.errorBox) return;
  turn.errorBox.classList.remove('hidden');
  const box = document.createElement('div');
  box.className = 'p-2.5 rounded-lg bg-rose-50 border border-rose-200 text-rose-700 text-xs';
  box.textContent = errMsg;
  turn.errorBox.appendChild(box);
  scrollToBottom(false);
}

export function scheduleTurnMarkdownRender(turn) {
  if (turn.rafPending) return;
  turn.rafPending = true;
  turn.rafId = requestAnimationFrame(() => {
    turn.rafPending = false;
    turn.rafId = null;
    turn.body.innerHTML = renderMarkdown(turn.rawText);
    scrollToBottom(false);
  });
}

export function openTurnUsagePopover(anchorBtn, meta) {
  const pop = document.getElementById('turn-usage-popover');
  if (!pop || !meta) return;
  const inT = Number(meta.input_tokens || 0);
  const outT = Number(meta.output_tokens || 0);
  const cachedT = Number(meta.cached_tokens || 0);
  const uncached = Math.max(0, inT - cachedT);
  const ratio = inT > 0 ? Math.min(100, Math.round((cachedT / inT) * 100)) : 0;
  const timing = meta.timing || {};
  const latMs = Number(meta.latency_ms || 0);
  const modelMs = Number(timing.model_ms || 0);
  const toolMs = Number(timing.tool_ms || 0);
  const ttftMs = Number(timing.ttft_ms || 0);
  const tps = modelMs > 0 && outT > 0 ? (outT / (modelMs / 1000)).toFixed(1) : '--';
  pop.innerHTML = `
    <div class="font-semibold text-slate-900 pb-1 border-b border-slate-100">本轮模型用量</div>
    <div class="flex justify-between text-[11px]"><span class="text-slate-500">未缓存输入</span><span class="font-mono text-slate-800">${uncached} tok</span></div>
    <div class="flex justify-between text-[11px]"><span class="text-slate-500">缓存读取</span><span class="font-mono text-emerald-700">${cachedT} tok (${ratio}%)</span></div>
    <div class="flex justify-between text-[11px]"><span class="text-slate-500">输出 Token</span><span class="font-mono text-slate-800">${outT} tok</span></div>
    <div class="flex justify-between text-[11px] pt-1 border-t border-slate-100"><span class="text-slate-500">总耗时 / 模型 / 工具</span><span class="font-mono text-slate-700">${latMs}ms${modelMs ? ` (${modelMs}/${toolMs})` : ''}</span></div>
    ${ttftMs ? `<div class="flex justify-between text-[11px]"><span class="text-slate-500">首 Token (TTFT) / TPS</span><span class="font-mono text-slate-700">${ttftMs}ms · ${tps} tok/s</span></div>` : ''}
  `;
  if (typeof pop.showPopover === 'function') {
    try { pop.showPopover(); } catch (_) {}
    const r = anchorBtn.getBoundingClientRect();
    pop.style.position = 'fixed';
    pop.style.margin = '0';
    pop.style.inset = 'auto';
    const pw = pop.offsetWidth || 256;
    const ph = pop.offsetHeight || 160;
    const left = Math.max(8, Math.min(r.right - pw, window.innerWidth - pw - 8));
    const top = Math.max(8, r.top - ph - 8);
    pop.style.left = `${left}px`;
    pop.style.top = `${top}px`;
  }
}

export function setTurnFooterMeta(turn, meta, createdAt = null) {
  if (!turn) return;
  turn.usageMeta = meta || null;
  if (turn.usageBtn && meta) {
    const total = Number(meta.input_tokens || 0) + Number(meta.output_tokens || 0);
    if (total > 0) {
      turn.usageBtn.textContent = `用量 ${total >= 1000 ? `${(total / 1000).toFixed(1)}k` : total} tok`;
      turn.usageBtn.classList.remove('hidden');
    }
  }
  if (turn.timeLabel) {
    turn.timeLabel.textContent = createdAt ? formatLocalTime(createdAt) : formatLocalTime(new Date().toISOString());
  }
}

export function wireFeedbackButtons(turn, sessionId, messageId, modelName) {
  if (!messageId) return;
  turn.feedbackBar.classList.remove('hidden');
  if (turn.forkTurnBtn) {
    turn.forkTurnBtn.classList.remove('hidden');
    turn.forkTurnBtn.onclick = () => forkCurrentSession(messageId, sessionId || STATE.sessionId);
  }
  const upBtn = turn.feedbackBar.querySelector('.fb-up');
  const downBtn = turn.feedbackBar.querySelector('.fb-down');
  const sendFb = async (rating) => {
    try {
      const resp = await apiFetch('/chat/feedback', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          session_id: sessionId || STATE.sessionId || 'unknown',
          message_id: String(messageId),
          rating,
          model_name: modelName || '',
          plugins: STATE.enabledPlugins,
        }),
      });
      if (!resp.ok) {
        const errData = await safeJson(resp, {});
        showToast(`反馈提交失败：${formatApiError(errData, resp.status)}`, 'error');
        return;
      }
      if (upBtn) {
        upBtn.classList.toggle('bg-emerald-50', rating > 0);
        upBtn.classList.toggle('text-emerald-700', rating > 0);
        upBtn.classList.toggle('text-slate-400', rating <= 0);
      }
      if (downBtn) {
        downBtn.classList.toggle('bg-rose-50', rating < 0);
        downBtn.classList.toggle('text-rose-700', rating < 0);
        downBtn.classList.toggle('text-slate-400', rating >= 0);
      }
      showToast(rating > 0 ? '已记录正向反馈' : '已记录改进反馈', 'success', 1800);
    } catch (err) {
      showToast(`反馈提交异常：${err.message}`, 'error');
    }
  };
  if (upBtn) upBtn.onclick = () => sendFb(1);
  if (downBtn) downBtn.onclick = () => sendFb(-1);
}

export function addStepToTurn(turn, html, { autoExpand = false, tone = 'info', toolName = '' } = {}) {
  turn.stepCount += 1;
  if (toolName && !turn.toolNames.includes(toolName)) {
    turn.toolNames.push(toolName);
  }
  turn.stepsDetails.classList.remove('hidden');
  if (autoExpand) turn.stepsDetails.open = true;
  const elapsedSec = ((Date.now() - (turn.turnStartMs || Date.now())) / 1000).toFixed(1);
  turn.stepsLabel.textContent = STATE.streaming
    ? `分析与执行中，用时 ${elapsedSec}s · ${turn.stepCount} 步`
    : `已完成，共 ${turn.stepCount} 步`;
  if (turn.stepsBadge) turn.stepsBadge.textContent = `${turn.stepCount} 步`;
  const dotToneMap = {
    info: 'bg-blue-500',
    ok: 'bg-emerald-500',
    warn: 'bg-amber-500',
    error: 'bg-rose-500',
  };
  const row = document.createElement('div');
  row.className = 'step-timeline-row';
  row.innerHTML = `<span class="step-timeline-dot ${dotToneMap[tone] || dotToneMap.info}" aria-hidden="true"></span>${html}`;
  turn.stepsBody.appendChild(row);
}

export function renderToolStepRow(turn, st, { autoExpand = false } = {}) {
  const tName = String(st.tool || st.plugin || 'tool');
  const isErr = String(st.status || '').toLowerCase() === 'error' || Boolean(st.error_summary);
  const tone = isErr ? 'error' : 'ok';
  const lat = Number(st.latency_ms || 0);
  let cleanSummary = String(st.summary || '').trim();
  if (lat > 0) {
    cleanSummary = cleanSummary.replace(/\s*[（(]\s*\d+\s*ms\s*[）)]\s*$/i, '').trim();
  }
  const inPrev = String(st.input_preview || '').trim();
  const outPrev = String(st.output_preview || st.error_summary || st.summary || '').trim();
  const callId = String(st.call_id || '').trim();
  const spillPath = String(st.spill_locator || st.spill_path || '').trim();
  const hasIo = Boolean(inPrev || outPrev || callId || spillPath);

  const html = hasIo ? `
    <details class="dsh-step-item w-full rounded-lg border border-slate-200/70 bg-white px-2.5 py-1.5">
      <summary class="flex items-center justify-between gap-2 text-[12px]">
        <span class="min-w-0 truncate">
          <code class="font-mono font-semibold ${isErr ? 'text-rose-700' : 'text-blue-700'}">${esc(tName)}</code>
          ${cleanSummary ? `<span class="text-slate-600"> · ${esc(cleanSummary)}</span>` : ''}
        </span>
        <span class="inline-flex items-center gap-1.5 font-mono text-[10px] text-slate-400 shrink-0">
          ${lat > 0 ? `<span>${esc(lat)}ms</span>` : ''}
          <span aria-hidden="true">⌄</span>
        </span>
      </summary>
      <div class="mt-2 pt-2 border-t border-slate-100 space-y-2">
        ${inPrev ? `
          <div class="space-y-0.5">
            <div class="text-[10px] font-mono font-semibold uppercase tracking-wider text-slate-400">IN</div>
            <pre class="dsh-step-io-pre font-mono">${esc(inPrev)}</pre>
          </div>
        ` : ''}
        ${outPrev ? `
          <div class="space-y-0.5">
            <div class="flex items-center justify-between">
              <span class="text-[10px] font-mono font-semibold uppercase tracking-wider ${isErr ? 'text-rose-500' : 'text-slate-400'}">OUT</span>
              <button type="button" class="copy-step-out-btn text-[10px] text-slate-500 hover:text-slate-900 transition" data-copy-text="${esc(outPrev)}">复制 OUT</button>
            </div>
            <pre class="dsh-step-io-pre font-mono">${esc(outPrev)}</pre>
          </div>
        ` : ''}
        <div class="flex items-center justify-end gap-2 pt-0.5">
          ${spillPath ? `<button type="button" data-spill-path="${esc(spillPath)}" class="spill-open-btn px-2 py-0.5 rounded-md border border-slate-200 bg-slate-50 hover:bg-slate-100 text-[10px] font-mono text-slate-700 transition">打开完整溢出文件</button>` : ''}
          <button type="button" data-call-id="${esc(callId)}" class="step-view-trajectory-btn px-2 py-0.5 rounded-md border border-slate-200 bg-slate-50 hover:bg-slate-100 text-[10px] font-mono text-slate-700 transition" title="在会话轨迹视图中定位此次调用">&lt;/&gt; 查看</button>
        </div>
      </div>
    </details>
  ` : `<div class="flex justify-between gap-2 w-full"><span><code class="font-mono text-blue-700">${esc(tName)}</code> · ${esc(cleanSummary)}</span><span class="font-mono text-slate-400 shrink-0">${lat > 0 ? `${esc(lat)}ms` : ''}</span></div>`;

  addStepToTurn(turn, html, { autoExpand, tone, toolName: tName });
}

export function renderArtifactsBlock(turn, artifacts) {
  if (!turn?.artifactsBox || !Array.isArray(artifacts) || !artifacts.length) return;
  let added = 0;
  for (const art of artifacts) {
    const p = String(art.path || '').trim();
    if (!p || turn.seenArtifactPaths?.has(p)) continue;
    turn.seenArtifactPaths?.add(p);
    const bytes = Number(art.bytes || 0);
    const sizeTxt = bytes >= 1024 ? `${(bytes / 1024).toFixed(1)} KB` : (bytes > 0 ? `${bytes} B` : '');
    const subTxt = art.subtitle || `${p}${sizeTxt ? ` · ${sizeTxt}` : ''}`;
    const card = document.createElement('button');
    card.type = 'button';
    card.dataset.artifactPath = p;
    card.className = 'turn-artifact-btn w-full flex items-center justify-between gap-2.5 px-3 py-2 rounded-xl border border-slate-200/90 bg-slate-50/70 hover:bg-slate-100/80 text-left text-xs transition';
    card.innerHTML = `
      <span class="flex items-center gap-2 min-w-0">
        <span class="w-6 h-6 rounded-lg bg-white border border-slate-200 inline-flex items-center justify-center text-slate-600 shrink-0 font-mono text-[10px]">${art.kind === 'spill' ? 'LOG' : 'MD'}</span>
        <span class="min-w-0">
          <span class="block font-medium text-slate-800 truncate">${esc(art.label || art.title || p)}</span>
          <span class="block font-mono text-[10px] text-slate-400 truncate">${esc(subTxt)}</span>
        </span>
      </span>
      <span class="px-2 py-0.5 rounded-md bg-white border border-slate-200 text-[10px] text-slate-600 shrink-0">预览 ›</span>
    `;
    turn.artifactsBox.appendChild(card);
    added += 1;
  }
  if (added > 0) turn.artifactsBox.classList.remove('hidden');
}

export function renderPlanCard(turn, steps) {
  const validSteps = Array.isArray(steps)
    ? steps.filter(st => st && typeof st === 'object' && String(st.title || '').trim())
    : [];
  if (!validSteps.length) return;
  turn.planBox.classList.remove('hidden');
  let doneCount = 0;
  const rows = validSteps.map(st => {
    const s = String(st.status || 'pending').toLowerCase();
    if (s === 'done' || s === 'completed') doneCount += 1;
    const icon = s === 'done' || s === 'completed' ? '✅' : (s === 'in_progress' ? '⏳' : (s === 'failed' ? '❌' : '○'));
    const cls = s === 'done' || s === 'completed' ? 'text-slate-500 line-through' : (s === 'in_progress' ? 'text-blue-900 font-semibold' : 'text-slate-700');
    return `<li class="flex items-center gap-1.5"><span class="shrink-0">${icon}</span><span class="${cls}">${esc(st.title)}</span></li>`;
  }).join('');
  const pct = Math.round((doneCount / validSteps.length) * 100);
  turn.planBox.innerHTML = `
    <div class="flex items-center justify-between gap-2">
      <span class="font-semibold text-blue-800 text-[11px]">📋 任务执行清单</span>
      <span class="text-[10px] font-mono text-blue-700 bg-white/80 border border-blue-200 px-1.5 py-0.5 rounded">${doneCount}/${validSteps.length} 完成</span>
    </div>
    <div class="h-1 rounded-full bg-blue-100 overflow-hidden"><div class="plan-progress-fill h-full bg-blue-600 transition-all"></div></div>
    <ul class="space-y-0.5">${rows}</ul>
  `;
  const fill = turn.planBox.querySelector('.plan-progress-fill');
  if (fill) fill.style.width = `${pct}%`;
}

export function renderRegisterTables(turn, regs) {
  if (!regs || !regs.length) return;
  turn.regBox.classList.remove('hidden');
  for (const r of regs) {
    const key = `${r.device || ''}|${r.register_name || ''}|${r.address || ''}|${r.input_hex || ''}`;
    if (turn.seenRegKeys?.has(key)) continue;
    turn.seenRegKeys?.add(key);
    const rows = (r.fields || []).map(f => {
      const isAbn = Boolean(f.is_abnormal ?? f.is_anomaly);
      const bitRange = f.bit_range ?? f.bits ?? '';
      return `
      <tr class="border-t border-slate-100 ${isAbn ? 'bg-rose-50/70' : ''}">
        <td class="py-1.5 px-2 font-mono text-slate-500">${esc(bitRange)}</td>
        <td class="py-1.5 px-2 font-mono font-semibold text-slate-800">${esc(f.name)}</td>
        <td class="py-1.5 px-2 font-mono text-blue-700">${esc(f.raw_value)}</td>
        <td class="py-1.5 px-2 ${isAbn ? 'text-rose-700 font-medium' : 'text-slate-600'}">${esc(f.meaning)}</td>
      </tr>
    `;
    }).join('');
    const card = document.createElement('div');
    card.className = 'rounded-xl border border-slate-200 overflow-hidden text-xs';
    card.innerHTML = `
      <div class="bg-slate-50 px-3 py-1.5 border-b border-slate-200 flex items-center justify-between gap-2">
        <span class="font-mono font-semibold text-slate-800">🔬 ${esc(r.device)} · ${esc(r.register_name)} (${esc(r.address)})</span>
        <span class="font-mono text-blue-700 bg-blue-50 px-1.5 py-0.5 rounded">${esc(r.input_hex)} / ${esc(r.binary_padded)}</span>
      </div>
      <table class="w-full text-left">
        <thead class="bg-white text-[11px] text-slate-400">
          <tr><th class="py-1 px-2">位域</th><th class="py-1 px-2">字段名</th><th class="py-1 px-2">值</th><th class="py-1 px-2">确定性含义</th></tr>
        </thead>
        <tbody>${rows}</tbody>
      </table>
    `;
    turn.regBox.appendChild(card);
  }
}

export function renderDomainCard(turn, card) {
  if (!card || !turn.domainCardsBox) return;
  turn.domainCardsBox.classList.remove('hidden');
  const kind = String(card.card_kind || '');
  const box = document.createElement('div');
  box.className = 'rounded-xl border border-slate-200/90 bg-sidebar/70 overflow-hidden text-xs';

  const spillBtn = card.spill_locator
    ? `<button type="button" data-spill-path="${esc(card.spill_locator)}" class="spill-open-btn px-2 py-0.5 rounded-md bg-white border border-slate-200 hover:border-slate-400 text-[10px] font-mono text-slate-700 transition">查看落盘全文 ↗</button>`
    : '';

  if (kind === 'log_inspection') {
    const risk = String(card.risk_level || 'MEDIUM').toUpperCase();
    const riskCls = risk === 'HIGH' || risk === 'CRITICAL'
      ? 'bg-rose-50 text-rose-700 border-rose-200'
      : (risk === 'MEDIUM' ? 'bg-amber-50 text-amber-800 border-amber-200' : 'bg-emerald-50 text-emerald-700 border-emerald-200');
    const filesHtml = (card.files || []).map(f => `<span class="px-1.5 py-0.5 rounded bg-white border border-slate-200 font-mono text-[10px] text-slate-600">${esc(f)}</span>`).join('');
    const rowsHtml = (card.findings || []).slice(0, 5).map(f => `
      <div class="flex items-start justify-between gap-2 px-2.5 py-1.5 rounded-lg bg-white border border-slate-200/70">
        <div class="min-w-0">
          <span class="font-mono text-[10px] font-semibold ${String(f.severity).toUpperCase() === 'CRITICAL' || String(f.severity).toUpperCase() === 'HIGH' ? 'text-rose-700' : 'text-amber-700'}">[${esc(f.severity)}]</span>
          <span class="font-mono text-slate-800 ml-1">${esc(f.module || f.category)}</span>
          <span class="text-slate-600 ml-1">${esc(f.summary)}</span>
        </div>
        ${f.source ? `<span class="font-mono text-[10px] text-slate-400 shrink-0">${esc(f.source)}</span>` : ''}
      </div>
    `).join('');
    box.innerHTML = `
      <div class="px-3 py-2 bg-white border-b border-slate-200/80 flex items-center justify-between gap-2 flex-wrap">
        <div class="flex items-center gap-2 min-w-0">
          <span class="font-semibold text-slate-900">四类离线日志巡检卡</span>
          <code class="font-mono text-[11px] text-slate-600">${esc(card.bundle_id)}</code>
          <span class="px-1.5 py-0.5 rounded border text-[10px] font-mono font-semibold ${riskCls}">${esc(risk)}</span>
        </div>
        <div class="flex items-center gap-1.5 shrink-0">${spillBtn}<span class="text-[10px] font-mono text-slate-500">${esc(card.total_findings || 0)} 项异常 · ${esc(card.decoded_registers_count || 0)} 寄存器</span></div>
      </div>
      <div class="p-3 space-y-2">
        ${filesHtml ? `<div class="flex flex-wrap gap-1">${filesHtml}</div>` : ''}
        ${rowsHtml ? `<div class="space-y-1">${rowsHtml}</div>` : '<div class="text-slate-500">未检出高危异常项。</div>'}
      </div>
    `;
  } else if (kind === 'issue_triage') {
    const hintsHtml = (card.fault_tree_hints || []).map(h => `<li class="text-slate-700">• ${esc(h)}</li>`).join('');
    box.innerHTML = `
      <div class="px-3 py-2 bg-white border-b border-slate-200/80 flex items-center justify-between gap-2 flex-wrap">
        <div class="flex items-center gap-2 min-w-0">
          <span class="font-semibold text-slate-900">问题单多源取证卡</span>
          <code class="font-mono text-[11px] px-1.5 py-0.5 rounded bg-slate-900 text-white">${esc(card.ticket_id)}</code>
          <span class="font-mono text-[11px] text-slate-600">${esc(card.target_module)}${card.upstream_module ? ` ← ${esc(card.upstream_module)}` : ''} · ${esc(card.reported_version)}</span>
        </div>
        <div class="flex items-center gap-1.5 shrink-0">${spillBtn}<span class="text-[10px] font-mono text-slate-500">关联日志 ${esc(card.findings_count || 0)} 异常</span></div>
      </div>
      <div class="p-3 space-y-1.5">
        <div class="text-slate-800 font-medium">${esc(card.title)}</div>
        ${hintsHtml ? `<ul class="space-y-0.5 pt-1">${hintsHtml}</ul>` : ''}
      </div>
    `;
  } else if (kind === 'oam_upgrade') {
    const rolled = Boolean(card.rolled_back);
    const stCls = rolled
      ? 'bg-amber-50 text-amber-800 border-amber-200'
      : 'bg-emerald-50 text-emerald-700 border-emerald-200';
    const bankGrid = (card.banks || []).map(b => {
      const isAct = String(b.bank) === String(card.active_bank);
      return `
        <div class="p-2.5 rounded-lg bg-white border ${isAct ? 'border-slate-900' : 'border-slate-200/80'} space-y-1">
          <div class="flex items-center justify-between">
            <span class="font-mono font-semibold text-slate-900">Bank ${esc(b.bank)}</span>
            <span class="px-1.5 py-0.5 rounded text-[10px] font-mono ${isAct ? 'bg-slate-900 text-white' : 'bg-slate-100 text-slate-600'}">${isAct ? 'ACTIVE 主区' : 'STANDBY 备区'}</span>
          </div>
          <div class="font-mono text-slate-700">${esc(b.version)} · <span class="text-slate-500">${esc(b.state)}</span></div>
          <div class="font-mono text-[10px] text-slate-400">boot_count=${esc(b.boot_count)}</div>
        </div>
      `;
    }).join('');
    box.innerHTML = `
      <div class="px-3 py-2 bg-white border-b border-slate-200/80 flex items-center justify-between gap-2 flex-wrap">
        <div class="flex items-center gap-2">
          <span class="font-semibold text-slate-900">主备区（A/B Bank）版本状态卡</span>
          <code class="font-mono text-[11px] text-slate-700">${esc(card.module_id)}</code>
          <span class="px-1.5 py-0.5 rounded border text-[10px] font-mono font-semibold ${stCls}">${esc(card.status)}</span>
        </div>
        ${card.approver ? `<span class="text-[10px] font-mono text-slate-500">审批人 ${esc(card.approver)}</span>` : ''}
      </div>
      <div class="p-3 space-y-2">
        ${bankGrid ? `<div class="grid grid-cols-1 sm:grid-cols-2 gap-2">${bankGrid}</div>` : ''}
        ${card.summary ? `<div class="text-slate-600">${esc(card.summary)}</div>` : ''}
      </div>
    `;
  } else {
    return;
  }
  turn.domainCardsBox.appendChild(box);
}

export function renderCitations(turn, citations) {
  if (!citations || !citations.length) return;
  turn.citesBox.classList.remove('hidden');
  let added = 0;
  for (const c of citations) {
    const loc = c.source_locator || (c.page ? `P.${c.page}` : '');
    const key = `${c.source_file || ''}|${loc}|${c.section_title || ''}`;
    if (turn.seenCitationKeys?.has(key)) continue;
    turn.seenCitationKeys?.add(key);
    const idx = STATE.citationsCatalog.length;
    STATE.citationsCatalog.push(c);
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.dataset.citationIdx = String(idx);
    btn.className = 'citation-pill-btn inline-flex items-center gap-1 px-2 py-0.5 rounded-md bg-blue-50 hover:bg-blue-100 text-blue-700 border border-blue-200 text-[11px] font-mono transition cursor-pointer';
    btn.title = '点击在右侧抽屉查看原文切片';
    btn.textContent = `📄 ${c.source_file || '文档'} ${loc}`.trim();
    turn.citesBox.appendChild(btn);
    added += 1;
  }
  if (added > 0) {
    updateDrawerBadgeCount();
    renderCitationListStrip();
  }
}

export function buildApprovalSummaryFields(pending) {
  if (Array.isArray(pending.summary_fields) && pending.summary_fields.length) {
    return pending.summary_fields.slice(0, 6);
  }
  const fields = [];
  if (pending.target_device) fields.push({ label: '目标网元', value: String(pending.target_device) });
  if (pending.action_name || pending.tool_name) fields.push({ label: '执行动作', value: String(pending.action_name || pending.tool_name) });
  if (pending.plugin) fields.push({ label: '所属插件', value: String(pending.plugin) });
  const args = pending.arguments || {};
  for (const [k, v] of Object.entries(args)) {
    if (fields.length >= 6) break;
    if (v === null || v === undefined || v === '') continue;
    if (['target_device', 'node_id', 'device_id'].includes(k) && pending.target_device) continue;
    fields.push({ label: k, value: typeof v === 'object' ? JSON.stringify(v).slice(0, 80) : String(v).slice(0, 80) });
  }
  return fields;
}

export function showApprovalTakeover(pending, sessionId, turn = null) {
  const panel = document.getElementById('composer-approval-panel');
  const box = document.getElementById('composer-box');
  const strip = document.getElementById('composer-context-strip');
  if (!panel || !box || !pending) return;
  const targetId = String(pending.checkpoint_id || pending.thread_id || '');
  STATE.activeApprovalTakeover = { sessionId: sessionId || STATE.sessionId || '', targetId, pending, turn };

  const toolEl = document.getElementById('approval-takeover-tool');
  const riskEl = document.getElementById('approval-takeover-risk');
  const taintEl = document.getElementById('approval-takeover-taint');
  const reasonEl = document.getElementById('approval-takeover-reason');
  const fieldsEl = document.getElementById('approval-takeover-fields');
  const jsonEl = document.getElementById('approval-takeover-json');
  const rejectBtn = document.getElementById('approval-takeover-reject');
  const approveBtn = document.getElementById('approval-takeover-approve');

  if (toolEl) toolEl.textContent = String(pending.action_name || pending.tool_name || 'write_tool');
  if (riskEl) riskEl.textContent = String(pending.risk_level || 'HIGH').toUpperCase();
  if (taintEl) taintEl.hidden = !pending.tainted;
  if (reasonEl) reasonEl.textContent = String(pending.summary || pending.reason || '该高危写操作需经当前操作者人工核对并二次确认后方可执行');
  if (fieldsEl) {
    const fields = buildApprovalSummaryFields(pending);
    fieldsEl.innerHTML = fields.map(f => `
      <div class="px-2.5 py-1.5 rounded-lg bg-slate-50 border border-slate-200/80 flex items-center justify-between gap-2 min-w-0">
        <span class="text-slate-500 shrink-0">${esc(f.label)}</span>
        <code class="font-mono text-slate-900 truncate" title="${esc(f.value)}">${esc(f.value)}</code>
      </div>
    `).join('');
  }
  if (jsonEl) jsonEl.textContent = JSON.stringify(pending.arguments || {}, null, 2);
  if (rejectBtn) rejectBtn.disabled = false;
  if (approveBtn) approveBtn.disabled = false;

  box.hidden = true;
  if (strip) strip.hidden = true;
  panel.hidden = false;
}

export function clearApprovalTakeover() {
  STATE.activeApprovalTakeover = null;
  const panel = document.getElementById('composer-approval-panel');
  const box = document.getElementById('composer-box');
  const strip = document.getElementById('composer-context-strip');
  if (panel) panel.hidden = true;
  if (box) box.hidden = false;
  if (strip) strip.hidden = false;
}

export function renderApprovalCard(turn, pending, sessionId, alreadyResolved = false) {
  turn.approvalBox.classList.remove('hidden');
  const targetId = String(pending.checkpoint_id || pending.thread_id || '');
  if (targetId && turn.seenApprovalIds?.has(targetId)) return;
  if (targetId) turn.seenApprovalIds?.add(targetId);
  const risk = (pending.risk_level || 'HIGH').toUpperCase();
  const pluginLabel = pending.plugin || 'boardops-diagnostics';
  const argsPreview = pending.arguments ? JSON.stringify(pending.arguments, null, 2) : '';
  const fields = buildApprovalSummaryFields(pending);
  const fieldsHtml = fields.map(f => `<span class="inline-flex items-center gap-1 px-2 py-0.5 rounded bg-white border border-amber-200/80 text-[11px]"><span class="text-slate-500">${esc(f.label)}:</span><code class="font-mono text-slate-900">${esc(f.value)}</code></span>`).join('');
  const card = document.createElement('div');
  card.className = 'rounded-xl border border-amber-200 bg-amber-50/60 p-3 space-y-2 text-xs';
  card.innerHTML = `
      <div class="flex items-center justify-between gap-2 flex-wrap">
        <div class="flex items-center gap-2 flex-wrap">
          <span class="px-2 py-0.5 rounded-md bg-amber-600 text-white text-[10px] font-mono font-semibold">${esc(risk)} · HITL 门禁</span>
          <span class="font-semibold text-amber-950">${esc(pending.action_name || pending.tool_name || 'write_tool')}</span>
          <span class="text-[11px] text-amber-800/80">(${esc(pluginLabel)})</span>
          ${pending.tainted ? '<span class="px-1.5 py-0.5 rounded bg-rose-100 text-rose-800 text-[10px] font-medium">⚠ 含外源日志污点</span>' : ''}
        </div>
        <span class="text-[10px] font-mono text-amber-700">${esc(targetId)}</span>
      </div>
      ${fieldsHtml ? `<div class="flex flex-wrap gap-1.5">${fieldsHtml}</div>` : ''}
      ${argsPreview ? `
        <details class="text-[11px] text-amber-900/80">
          <summary class="cursor-pointer select-none hover:text-amber-950">展开原始参数 JSON</summary>
          <pre class="dsh-step-io-pre font-mono mt-1.5">${esc(argsPreview)}</pre>
        </details>
      ` : ''}
      <div id="approval-actions-${esc(targetId)}" class="text-xs">
        ${alreadyResolved
          ? '<span class="font-medium text-emerald-700">✓ 该审批检查点已处理完成</span>'
          : '<span class="font-medium text-amber-900">⏸ 等待审批：请在下方审批接管面板确认「拒绝」或「允许一次」</span>'}
      </div>
  `;
  turn.approvalBox.appendChild(card);
  if (!alreadyResolved) {
    showApprovalTakeover(pending, sessionId, turn);
  }
}

export async function submitInChatApproval(sessionId, targetId, approved) {
  const box = document.getElementById(`approval-actions-${targetId}`);
  const rejectBtn = document.getElementById('approval-takeover-reject');
  const approveBtn = document.getElementById('approval-takeover-approve');
  const epoch = STATE.authEpoch;
  const loadSeq = STATE.sessionLoadSeq;
  if (rejectBtn) rejectBtn.disabled = true;
  if (approveBtn) approveBtn.disabled = true;
  if (box) {
    box.innerHTML = `<span class="text-xs text-amber-800 font-mono animate-pulse">正在经服务端 JWT 验签并${approved ? '执行受控动作' : '记录拒绝审计'}...</span>`;
  }
  const reason = approved ? '对话流内操作者显式确认批准' : '对话流内操作者拒绝执行';
  try {
    const body = targetId.startsWith('ckpt_')
      ? { checkpoint_id: targetId, approved, reason }
      : { thread_id: targetId, approved, reason };
    const resp = await apiFetch(`/chat/sessions/${encodeURIComponent(sessionId)}/approve`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    });
    const data = await safeJson(resp, {});
    if (epoch !== STATE.authEpoch || loadSeq !== STATE.sessionLoadSeq) return;
    if (!resp.ok) {
      if (rejectBtn) rejectBtn.disabled = false;
      if (approveBtn) approveBtn.disabled = false;
      if (box) {
        box.innerHTML = `<span class="text-xs text-rose-700 font-semibold">⚠️ ${esc(formatApiError(data, resp.status))}</span>`;
      }
      showToast(`审批提交失败：${formatApiError(data, resp.status)}`, 'error');
      return;
    }
    const pendingTurnRoot = STATE.activeApprovalTakeover?.turn?.root || box?.closest('.chat-turn-item') || document;
    clearApprovalTakeover();
    const execFailed = approved && (
      data.status === 'failed'
      || data.executed === false
      || data.remediation_result?.executed === false
    );
    pendingTurnRoot.querySelectorAll('[data-pending-approval-badge="true"]').forEach(el => {
      el.removeAttribute('data-pending-approval-badge');
      if (execFailed) {
        el.className = 'px-2 py-0.5 rounded-md bg-amber-50 text-amber-800 border border-amber-200 font-semibold';
        el.textContent = '⚠️ 审批已通过 · 执行异常';
      } else if (approved) {
        el.className = 'px-2 py-0.5 rounded-md bg-emerald-50 text-emerald-700 border border-emerald-200 font-semibold';
        el.textContent = '✅ 审批已通过';
      } else {
        el.className = 'px-2 py-0.5 rounded-md bg-slate-100 text-slate-600 border border-slate-200 font-semibold';
        el.textContent = '✕ 审批已拒绝';
      }
    });
    if (box) {
      if (execFailed) {
        box.innerHTML = '<span class="text-xs font-semibold text-amber-700">⚠️ 审批已通过，但受控执行未完成（请查看下方执行回执与轨迹日志）</span>';
      } else {
        box.innerHTML = approved
          ? '<span class="text-xs font-semibold text-emerald-700">✅ 已允许一次并完成受控执行（审批人由服务端 JWT 验签落盘）</span>'
          : '<span class="text-xs font-semibold text-slate-600">✕ 已拒绝写操作（已写入不可变审计日志）</span>';
      }
    }
    if (STATE.sessionId && STATE.sessionId !== sessionId) return;
    if (approved) {
      const receiptTurn = createAssistantTurn('');
      receiptTurn.meta.innerHTML = execFailed
        ? '<span class="px-2 py-0.5 rounded-md bg-amber-50 text-amber-700 border border-amber-200 font-semibold">⚠️ HITL 审批已通过 · 执行异常</span>'
        : '<span class="px-2 py-0.5 rounded-md bg-emerald-50 text-emerald-700 border border-emerald-200 font-semibold">✅ HITL 审批已执行</span><span class="px-2 py-0.5 rounded-md bg-slate-100 text-slate-600 font-mono">JWT Verified</span>';
      receiptTurn.rawText = String(data.reply || data.message || '');
      receiptTurn.root.dataset.rawText = receiptTurn.rawText;
      receiptTurn.body.innerHTML = renderMarkdown(receiptTurn.rawText);
      setTurnFooterMeta(receiptTurn, null, new Date().toISOString());
    } else {
      showToast('已拒绝高危写操作，已记录不可变审计日志', 'info', 2400);
    }
    updateSessionContextBar({ awaitingApproval: false });
    refreshSessions();
    refreshWorkspaceFiles();
    scrollToBottom(true);
  } catch (err) {
    if (epoch !== STATE.authEpoch || loadSeq !== STATE.sessionLoadSeq) return;
    if (rejectBtn) rejectBtn.disabled = false;
    if (approveBtn) approveBtn.disabled = false;
    if (box) {
      box.innerHTML = `<span class="text-xs text-rose-700">请求异常：${esc(err?.message || '网络错误')}</span>`;
    }
  }
}

export function hydrateSavedAssistantTurn(turn, msg, resolvedApprovalIds = new Set()) {
  const m = msg.meta || {};
  const badges = [];
  if (m.model) badges.push(`<span class="px-2 py-0.5 rounded-md bg-slate-100 text-slate-700 font-mono">${esc(m.model)}</span>`);
  if (m.cache_hit) badges.push('<span class="px-2 py-0.5 rounded-md bg-emerald-50 text-emerald-700 border border-emerald-200 font-semibold">⚡ 5D Cache 命中</span>');
  if (m.verified === true) badges.push('<span class="px-2 py-0.5 rounded-md bg-emerald-50 text-emerald-700 border border-emerald-200 font-semibold">✓ Verifier 4/4 PASS</span>');
  if (m.latency_ms) badges.push(`<span class="text-slate-400 font-mono">${esc(m.latency_ms)} ms</span>`);
  turn.meta.innerHTML = badges.join('');
  if (turn.usageNote) turn.usageNote.textContent = formatTurnUsageSummary(m);
  turn.rawText = msg.content || '';
  turn.root.dataset.rawText = turn.rawText;
  turn.body.innerHTML = renderMarkdown(turn.rawText);
  let stepCnt = 0;
  for (const blk of (msg.blocks || [])) {
    if (blk.type === 'plan') {
      renderPlanCard(turn, blk.steps || []);
    } else if (blk.type === 'steps') {
      for (const st of (blk.items || [])) {
        renderToolStepRow(turn, st, { autoExpand: false });
        stepCnt += 1;
      }
    } else if (blk.type === 'register_table') {
      renderRegisterTables(turn, blk.registers);
    } else if (blk.type === 'domain_card') {
      renderDomainCard(turn, blk);
    } else if (blk.type === 'citations') {
      renderCitations(turn, blk.citations || blk.items);
    } else if (blk.type === 'artifacts') {
      renderArtifactsBlock(turn, blk.items || blk.artifacts || []);
    } else if (blk.type === 'approval_card') {
      const pendingObj = blk.pending_approval || blk;
      const targetId = String(pendingObj.checkpoint_id || pendingObj.thread_id || '');
      const isResolved = (blk.status && blk.status !== 'pending') || (targetId && resolvedApprovalIds.has(targetId));
      renderApprovalCard(turn, pendingObj, msg.session_id, Boolean(isResolved));
    }
  }
  if (turn.stepCount > 0) {
    turn.stepsDetails.open = false;
    const secTxt = m.latency_ms ? `${(Number(m.latency_ms) / 1000).toFixed(1)}s` : '';
    turn.stepsLabel.textContent = secTxt
      ? `已完成，用时 ${secTxt} · ${turn.stepCount} 步`
      : `已完成 · ${turn.stepCount} 步`;
    if (turn.stepsBadge) turn.stepsBadge.textContent = `${turn.stepCount} 步`;
  }
  recordSessionTurnTelemetry(m, stepCnt);
  setTurnFooterMeta(turn, m, msg.created_at || null);
  if (msg.id) {
    wireFeedbackButtons(turn, msg.session_id || STATE.sessionId, msg.id, m.model || '');
  }
}

// ==================== 附件、剪贴板贴图与拖拽上传 ====================
export function renderAttachmentBar(errorText = '') {
  const bar = document.getElementById('composer-attachments');
  const chips = [];
  if (errorText) {
    chips.push(`<span class="inline-flex items-center gap-1.5 px-2.5 py-1 rounded-lg bg-rose-50 text-rose-700 border border-rose-200 text-xs">⚠️ ${esc(errorText)}</span>`);
  }
  if (STATE.pendingImageName) {
    const thumb = STATE.pendingImageBase64
      ? `<img src="${esc(STATE.pendingImageBase64)}" alt="" class="w-5 h-5 rounded object-cover border border-blue-200" />`
      : '📎';
    chips.push(`<span class="inline-flex items-center gap-1.5 px-2 py-1 rounded-lg bg-blue-50 text-blue-700 border border-blue-200 text-xs">${thumb} <span class="max-w-[180px] truncate">${esc(STATE.pendingImageName)}</span> <button type="button" class="clear-attach-btn hover:text-rose-600 px-0.5" aria-label="移除图片附件">✕</button></span>`);
  }
  if (STATE.pendingPresetId) {
    chips.push(`<span class="inline-flex items-center gap-1.5 px-2.5 py-1 rounded-lg bg-teal-50 text-teal-700 border border-teal-200 text-xs">📐 预设图: ${esc(STATE.pendingPresetId)} <button type="button" class="clear-attach-btn hover:text-rose-600 px-0.5" aria-label="移除预设图">✕</button></span>`);
  }
  bar.innerHTML = chips.join('');
  bar.classList.toggle('hidden', chips.length === 0);
}

export function clearAttachments() {
  STATE.pendingImageBase64 = null;
  STATE.pendingImageName = '';
  STATE.pendingPresetId = null;
  const imgInp = document.getElementById('image-file-input');
  if (imgInp) imgInp.value = '';
  renderAttachmentBar();
}

export function attachImageFile(f, onLoadedToast = '') {
  if (!f) return false;
  if (f.size > MAX_CLIENT_IMAGE_BYTES) {
    renderAttachmentBar('图片超过 10 MiB 上限，请压缩后上传。');
    return false;
  }
  const rawType = String(f.type || '').toLowerCase();
  const extMatch = String(f.name || '').toLowerCase().match(/\.(png|jpe?g|webp|gif)$/);
  const inferredMime = extMatch
    ? (extMatch[1] === 'jpg' || extMatch[1] === 'jpeg' ? 'image/jpeg' : `image/${extMatch[1]}`)
    : '';
  const effMime = rawType || inferredMime;
  if (!ALLOWED_IMAGE_MIMES.has(effMime)) {
    renderAttachmentBar('仅支持 PNG/JPEG/WEBP/GIF 图片格式（不支持 SVG 或未知格式）。');
    return false;
  }
  STATE.pendingPresetId = null;
  STATE.pendingImageMime = effMime;
  STATE.pendingImageName = f.name || `clipboard_${Date.now()}.png`;
  const reader = new FileReader();
  reader.onload = () => {
    STATE.pendingImageBase64 = String(reader.result || '');
    renderAttachmentBar();
    if (onLoadedToast) showToast(onLoadedToast, 'info', 2000);
    document.getElementById('chat-input')?.focus();
  };
  reader.onerror = () => {
    STATE.pendingImageBase64 = null;
    STATE.pendingImageName = '';
    renderAttachmentBar('读取图片文件失败，请重试。');
  };
  reader.readAsDataURL(f);
  return true;
}

export function onImageSelected(ev) {
  const f = ev.target.files?.[0];
  hidePopoverSafe('attach-menu-popover');
  if (!f) return;
  attachImageFile(f);
}

export function onPresetDiagramPick(chosenOrEl) {
  const chosen = typeof chosenOrEl === 'string' ? chosenOrEl : chosenOrEl?.value;
  if (!chosen) return;
  hidePopoverSafe('attach-menu-popover');
  STATE.pendingImageBase64 = null;
  STATE.pendingImageName = '';
  STATE.pendingPresetId = chosen;
  renderAttachmentBar();
  const inp = document.getElementById('chat-input');
  if (inp && !inp.value.trim()) inp.value = '请解读这张芯片手册时序图的关键信号参数与设计约束。';
  syncComposerActionButtons();
  inp?.focus();
}

export function onScenarioPick(chosenOrEl) {
  const chosen = typeof chosenOrEl === 'string' ? chosenOrEl : chosenOrEl?.value;
  if (!chosen) return;
  hidePopoverSafe('attach-menu-popover');
  const inp = document.getElementById('chat-input');
  if (inp) {
    inp.value = `/diagnose ${chosen} 请给出根因证据链和排查步骤`;
    syncComposerActionButtons();
    inp.focus();
  }
}
