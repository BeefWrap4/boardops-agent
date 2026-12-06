// BoardOps-Agent v5.3 Console Frontend (CSP strict: zero inline scripts / handlers)
try { localStorage.removeItem('boardops_jwt'); } catch (_) {}

const MAX_CLIENT_IMAGE_BYTES = 10 * 1024 * 1024;
const MAX_CLIENT_DOC_BYTES = 20 * 1024 * 1024;
const ALLOWED_IMAGE_MIMES = new Set(['image/png', 'image/jpeg', 'image/webp', 'image/gif']);
const ALLOWED_DOC_EXTS = new Set(['.pdf', '.md', '.txt', '.docx', '.xlsx', '.csv', '.yaml', '.yml', '.json']);
const PREF_MODEL_KEY = 'boardops_pref_model';

const STATE = {
  authMode: 'required',
  principal: null,
  policy: null,
  demoAccounts: [],
  sessionId: null,
  activeRunId: null,
  lastEventId: '',
  streamAbortController: null,
  sessions: [],
  sessionFilter: '',
  models: [],
  plugins: [],
  builtinConfigs: [],
  pluginConfigs: {},
  disabledTools: [],
  savedDefaultEnabled: null,
  settingsRevision: 0,
  activePluginDetail: null,
  runtimeMcps: [],
  enabledPlugins: [],
  scenarios: [],
  presets: [],
  starters: [],
  citationsCatalog: [],
  ingestJobs: [],
  activeDrawerTab: 'artifacts',
  pendingImageBase64: null,
  pendingImageMime: 'image/png',
  pendingImageName: '',
  pendingPresetId: null,
  streaming: false,
  slashItems: [],
  slashActiveIdx: 0,
  lastUserPrompt: '',
  streamEpoch: 0,
  sessionLoadSeq: 0,
  wsReqSeq: 0,
  authEpoch: 0,
  workspaceFiles: [],
  queuedPrompt: null,
  draftsBySession: new Map(),
  promptHistory: [],
  promptHistoryIdx: -1,
  navigatingHistory: false,
  historySavedDraft: '',
  activeFocusTimer: null,
  activeFocusStartMs: 0,
  activeFocusLabel: '',
  autocompleteMode: '',
  cmdItems: [],
  cmdActiveIdx: 0,
  activeCitationIdx: -1,
  sidebarCollapsedDesktop: false,
  activeMainView: 'chat',
  pluginsSubtab: 'installed',
  oamTopology: null,
  oamBundles: [],
  oamTickets: [],
  permissionPreset: 'guarded_standard',
  selectedModelKey: '',
  activeSessionSubtab: 'chat',
  activeApprovalTakeover: null,
  sessionTelemetry: {
    turns: 0,
    steps: 0,
    modelMs: 0,
    toolMs: 0,
    ttftMs: 0,
    inputTokens: 0,
    outputTokens: 0,
    cachedTokens: 0,
  },
  wsPreviewMode: 'md',
  wsPreviewPath: '',
  sessionMenuTarget: null,
};

const SUPPORTS_FIELD_SIZING = typeof CSS !== 'undefined' && typeof CSS.supports === 'function' && CSS.supports('field-sizing', 'content');

function authHeaders() {
  return {};
}

function formatApiError(data, status) {
  const detail = data?.detail ?? data?.message;
  if (Array.isArray(detail)) {
    const parts = detail.map(item => {
      if (typeof item === 'string') return item;
      const loc = Array.isArray(item?.loc) ? item.loc.slice(1).join('.') : '';
      return loc ? `${loc}: ${item?.msg || '参数无效'}` : (item?.msg || JSON.stringify(item));
    });
    return parts.filter(Boolean).join('；') || `HTTP ${status}`;
  }
  if (detail && typeof detail === 'object') {
    return detail.message || JSON.stringify(detail);
  }
  return detail ? String(detail) : `HTTP ${status}`;
}

function encodeWorkspacePath(relPath) {
  return String(relPath || '')
    .split('/')
    .filter(Boolean)
    .map(seg => encodeURIComponent(seg))
    .join('/');
}

async function apiFetch(url, options = {}) {
  const merged = {
    credentials: 'same-origin',
    ...options,
    headers: { ...authHeaders(), ...(options.headers || {}) },
  };
  const resp = await fetch(url, merged);
  if (resp.status === 401 && STATE.authMode === 'required' && !String(url).startsWith('/auth/')) {
    STATE.principal = null;
    STATE.policy = null;
    resetUserWorkspaceUiState({ cancelServer: false });
    document.getElementById('login-modal')?.classList.remove('hidden');
  }
  return resp;
}

async function safeJson(resp, fallback = {}) {
  try {
    return await resp.json();
  } catch (_) {
    return fallback;
  }
}

function esc(str) {
  return String(str ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

// ==================== 非侵入 Toast 通知 & 原生 <dialog> 确认框 ====================
function showToast(message, tone = 'info', durationMs = 3600) {
  // 遵循 Modern Web Guidance：模态框打开时不弹出背景 Toast 干扰辅助技术
  if (document.querySelector('dialog[open]') || !document.getElementById('login-modal')?.classList.contains('hidden')) {
    return;
  }
  const region = document.getElementById('toast-region');
  if (!region) return;
  const tones = {
    info: 'bg-slate-900 text-white border-slate-700',
    success: 'bg-emerald-700 text-white border-emerald-600',
    warn: 'bg-amber-600 text-white border-amber-500',
    error: 'bg-rose-700 text-white border-rose-600',
  };
  const card = document.createElement('div');
  card.className = `pointer-events-auto flex items-center justify-between gap-2.5 px-3.5 py-2.5 rounded-xl border shadow-lg text-xs font-medium ${tones[tone] || tones.info}`;
  card.innerHTML = `<span class="leading-snug">${esc(message)}</span><button type="button" class="toast-close-btn opacity-80 hover:opacity-100 shrink-0 px-1" aria-label="关闭通知">✕</button>`;
  region.appendChild(card);

  let timer = null;
  const dismiss = () => {
    clearTimeout(timer);
    card.remove();
  };
  const schedule = () => {
    clearTimeout(timer);
    timer = setTimeout(() => {
      if (card.matches(':hover') || card.contains(document.activeElement)) {
        schedule();
      } else {
        dismiss();
      }
    }, durationMs);
  };
  card.querySelector('.toast-close-btn')?.addEventListener('click', dismiss);
  card.addEventListener('mouseenter', () => clearTimeout(timer));
  card.addEventListener('mouseleave', schedule);
  schedule();
}

function askConfirm({ title = '确认操作', desc = '', confirmText = '确认执行' }) {
  const dlg = document.getElementById('confirm-dialog');
  if (!dlg || typeof dlg.showModal !== 'function') {
    return Promise.resolve(window.confirm(desc || title));
  }
  document.getElementById('confirm-dialog-title').textContent = title;
  document.getElementById('confirm-dialog-desc').textContent = desc;
  document.getElementById('confirm-dialog-ok').textContent = confirmText;
  if (dlg.open) dlg.close('cancel');
  dlg.returnValue = '';
  return new Promise(resolve => {
    const onClose = () => {
      const ok = dlg.returnValue === 'confirm';
      dlg.returnValue = '';
      resolve(ok);
    };
    dlg.addEventListener('close', onClose, { once: true });
    dlg.showModal();
  });
}

function askRename(currentTitle) {
  const dlg = document.getElementById('rename-dialog');
  const inp = document.getElementById('rename-session-input');
  if (!dlg || !inp || typeof dlg.showModal !== 'function') {
    const val = window.prompt('输入新的对话标题', currentTitle);
    return Promise.resolve(val ? val.trim() : null);
  }
  inp.value = currentTitle || '';
  if (dlg.open) dlg.close('cancel');
  dlg.returnValue = '';
  return new Promise(resolve => {
    const onClose = () => {
      const ok = dlg.returnValue === 'confirm';
      dlg.returnValue = '';
      resolve(ok ? inp.value.trim() : null);
    };
    dlg.addEventListener('close', onClose, { once: true });
    dlg.showModal();
    inp.select();
  });
}

// ==================== 现代异步剪贴板 + 回退 ====================
function legacyCopyText(text) {
  const previousFocus = document.activeElement;
  const field = Object.assign(document.createElement('textarea'), { value: text });
  field.setAttribute('readonly', '');
  field.className = 'fixed top-0 opacity-0 pointer-events-none';
  document.body.append(field);
  field.select();
  try {
    return document.execCommand('copy');
  } finally {
    field.remove();
    previousFocus?.focus?.({ preventScroll: true });
  }
}

const _copyTimers = new WeakMap();
async function copyTextWithFeedback(btn, text, successLabel = '已复制 ✓') {
  if (!text) return;
  let ok = false;
  try {
    await navigator.clipboard.writeText(text);
    ok = true;
  } catch (_) {
    ok = legacyCopyText(text);
  }
  clearTimeout(_copyTimers.get(btn));
  if (!btn.dataset.origLabel) btn.dataset.origLabel = btn.textContent || '复制';
  btn.removeAttribute('data-copied');
  btn.removeAttribute('data-failed');
  btn.textContent = ok ? successLabel : '复制失败';
  btn.setAttribute(ok ? 'data-copied' : 'data-failed', '');
  const statusEl = btn.nextElementSibling;
  if (statusEl && statusEl.getAttribute('role') === 'status') {
    statusEl.textContent = ok ? '已复制到剪贴板' : '复制失败';
  }
  _copyTimers.set(btn, setTimeout(() => {
    btn.textContent = btn.dataset.origLabel;
    btn.removeAttribute('data-copied');
    btn.removeAttribute('data-failed');
    if (statusEl && statusEl.getAttribute('role') === 'status') statusEl.textContent = '';
  }, 1600));
}

function copyCodeBlock(btn) {
  const pre = btn.closest('.code-wrap')?.querySelector('pre code');
  if (!pre) return;
  copyTextWithFeedback(btn, pre.textContent || '', '已复制 ✓');
}

// ==================== Markdown 渲染（防 XSS + 表格 + 代码块） ====================
function renderInlineMarkdown(s) {
  return s
    .replace(/\*\*(.+?)\*\*/g, '<strong class="font-semibold text-slate-900">$1</strong>')
    .replace(/`([^`]+)`/g, '<code>$1</code>');
}

function renderMarkdown(md) {
  const codeBlocks = [];
  const sentinel = `CODEBLK_${Math.random().toString(36).slice(2, 10)}_`;
  let raw = String(md || '').replace(/\r\n/g, '\n').replace(/\r/g, '\n');
  raw = raw.replace(/```([a-zA-Z0-9_-]*)\n([\s\S]*?)```/g, (_, lang, body) => {
    const idx = codeBlocks.length;
    codeBlocks.push({ lang: lang || 'text', body });
    return `${sentinel}${idx}@@`;
  });

  const escapedLines = esc(raw).split('\n');
  const out = [];
  let inUl = false;
  let inOl = false;
  let inNestedUl = false;
  let openLi = false;

  const closeLists = () => {
    if (inNestedUl) { out.push('</ul>'); inNestedUl = false; }
    if (openLi) { out.push('</li>'); openLi = false; }
    if (inUl) { out.push('</ul>'); inUl = false; }
    if (inOl) { out.push('</ol>'); inOl = false; }
  };

  const peekNextNonEmpty = (startIdx) => {
    for (let j = startIdx + 1; j < escapedLines.length; j++) {
      if (escapedLines[j].trim()) return escapedLines[j];
    }
    return '';
  };

  for (let i = 0; i < escapedLines.length; i++) {
    const ln = escapedLines[i];
    const trimmed = ln.trim();

    if (
      trimmed.startsWith('|') &&
      i + 1 < escapedLines.length &&
      /^\|[\s:|-]+\|?$/.test(escapedLines[i + 1].trim()) &&
      escapedLines[i + 1].includes('---')
    ) {
      closeLists();
      const splitRow = (rowStr) => rowStr.replace(/^\|/, '').replace(/\|$/, '').split('|').map(c => renderInlineMarkdown(c.trim()));
      const headers = splitRow(trimmed);
      const bodyRows = [];
      i += 2;
      while (i < escapedLines.length && escapedLines[i].trim().startsWith('|')) {
        bodyRows.push(splitRow(escapedLines[i].trim()));
        i += 1;
      }
      i -= 1;
      const thead = `<thead><tr>${headers.map(h => `<th>${h}</th>`).join('')}</tr></thead>`;
      const tbody = `<tbody>${bodyRows.map(r => `<tr>${r.map(c => `<td>${c}</td>`).join('')}</tr>`).join('')}</tbody>`;
      out.push(`<div class="overflow-x-auto my-2"><table>${thead}${tbody}</table></div>`);
      continue;
    }

    if (!trimmed) {
      if (inOl || inUl) {
        const nextLn = peekNextNonEmpty(i);
        const continuesOl = inOl && (/^\d+\.\s+/.test(nextLn) || /^(?: {2,}|\t+)[-*]\s+/.test(nextLn));
        const continuesUl = inUl && (/^[-*]\s+/.test(nextLn) || /^(?: {2,}|\t+)[-*]\s+/.test(nextLn));
        if (continuesOl || continuesUl) continue;
        closeLists();
      }
      continue;
    }

    if (/^(-{3,}|\*{3,}|_{3,})$/.test(trimmed)) {
      closeLists();
      out.push('<hr class="my-3 border-slate-200/80" />');
    } else if (/^#### (.+)$/.test(ln)) {
      closeLists();
      out.push(`<h4 class="text-[13px] font-semibold text-slate-900 mt-3 mb-1">${renderInlineMarkdown(ln.slice(5))}</h4>`);
    } else if (/^### (.+)$/.test(ln)) {
      closeLists();
      out.push(`<h3>${renderInlineMarkdown(ln.slice(4))}</h3>`);
    } else if (/^## (.+)$/.test(ln)) {
      closeLists();
      out.push(`<h2>${renderInlineMarkdown(ln.slice(3))}</h2>`);
    } else if (/^# (.+)$/.test(ln)) {
      closeLists();
      out.push(`<h1>${renderInlineMarkdown(ln.slice(2))}</h1>`);
    } else if (/^&gt; (.+)$/.test(ln)) {
      closeLists();
      out.push(`<blockquote>${renderInlineMarkdown(ln.slice(5))}</blockquote>`);
    } else if (/^(?: {2,}|\t+)[-*]\s+(.+)$/.test(ln) && (inOl || inUl)) {
      const subText = ln.replace(/^(?: {2,}|\t+)[-*]\s+/, '');
      if (!inNestedUl) {
        out.push('<ul>');
        inNestedUl = true;
      }
      out.push(`<li>${renderInlineMarkdown(subText)}</li>`);
    } else if (/^[-*]\s+(.+)$/.test(ln)) {
      if (inNestedUl) { out.push('</ul>'); inNestedUl = false; }
      if (openLi) { out.push('</li>'); openLi = false; }
      if (inOl) { out.push('</ol>'); inOl = false; }
      if (!inUl) { out.push('<ul>'); inUl = true; }
      out.push(`<li>${renderInlineMarkdown(ln.replace(/^[-*]\s+/, ''))}`);
      openLi = true;
    } else if (/^\d+\.\s+(.+)$/.test(ln)) {
      if (inNestedUl) { out.push('</ul>'); inNestedUl = false; }
      if (openLi) { out.push('</li>'); openLi = false; }
      if (inUl) { out.push('</ul>'); inUl = false; }
      if (!inOl) { out.push('<ol>'); inOl = true; }
      out.push(`<li>${renderInlineMarkdown(ln.replace(/^\d+\.\s+/, ''))}`);
      openLi = true;
    } else if ((inOl || inUl) && openLi && /^(?: {2,}|\t+)/.test(ln)) {
      if (inNestedUl) { out.push('</ul>'); inNestedUl = false; }
      out.push(trimmed.startsWith(sentinel) ? trimmed : `<div class="mt-1">${renderInlineMarkdown(trimmed)}</div>`);
    } else if (/^\*([^*]+)\*$/.test(trimmed)) {
      closeLists();
      out.push(`<p class="text-xs italic text-slate-500">${trimmed.slice(1, -1)}</p>`);
    } else {
      closeLists();
      out.push(trimmed.startsWith(sentinel) ? trimmed : `<p>${renderInlineMarkdown(ln)}</p>`);
    }
  }
  closeLists();

  let html = out.join('\n');
  const tokenRe = new RegExp(`${sentinel}(\\d+)@@`, 'g');
  html = html.replace(tokenRe, (match, i) => {
    const cb = codeBlocks[Number(i)];
    if (!cb) return match;
    return `
      <div class="code-wrap relative my-2">
        <div class="flex items-center justify-between px-3 py-1 bg-slate-800 text-slate-300 text-[10px] font-mono rounded-t-lg">
          <span>${esc(cb.lang)}</span>
          <span class="inline-flex items-center gap-2">
            <button type="button" class="toggle-wrap-btn min-h-[24px] px-1.5 hover:text-white transition" title="切换自动换行">换行</button>
            <button type="button" class="copy-code-btn min-h-[24px] px-1.5 hover:text-white transition">复制代码</button>
            <span class="sr-only" role="status"></span>
          </span>
        </div>
        <pre class="!mt-0 !rounded-t-none" tabindex="0"><code>${esc(cb.body)}</code></pre>
      </div>
    `;
  });
  return html;
}

// ==================== Popover 锚点定位回退（不支持 position-area 时自动贴合触发器） ====================
function setupPopoverAnchorFallbacks() {
  const pairs = [
    { btnId: 'user-menu-btn', popId: 'user-menu-popover', place: 'above-left' },
    { btnId: 'attach-menu-btn', popId: 'attach-menu-popover', place: 'above-left' },
    { btnId: 'site-context-picker', popId: 'site-context-popover', place: 'below-left' },
    { btnId: 'permission-preset-picker', popId: 'preset-menu-popover', place: 'above-left' },
    { btnId: 'model-picker', popId: 'model-menu-popover', place: 'above-right' },
    { btnId: 'compact-composer-btn', popId: 'context-meter-popover', place: 'above-right' },
    { btnId: 'telemetry-stats-btn', popId: 'telemetry-stats-popover', place: 'above-left' },
    { btnId: 'telemetry-tokens-btn', popId: 'telemetry-tokens-popover', place: 'above-left' },
  ];
  const supportsAnchor = typeof CSS !== 'undefined' && CSS.supports && CSS.supports('position-area: block-end');
  const positionFallback = (btn, pop, place) => {
    const r = btn.getBoundingClientRect();
    pop.style.position = 'fixed';
    pop.style.margin = '0';
    pop.style.inset = 'auto';
    const pw = pop.offsetWidth || 288;
    const ph = pop.offsetHeight || 240;
    const vw = window.innerWidth;
    const vh = window.innerHeight;
    let left = place.endsWith('right') ? r.right - pw : r.left;
    let top = place.startsWith('below') ? r.bottom + 6 : r.top - ph - 8;
    left = Math.max(8, Math.min(left, vw - pw - 8));
    top = Math.max(8, Math.min(top, vh - ph - 8));
    pop.style.left = `${left}px`;
    pop.style.top = `${top}px`;
  };

  for (const { btnId, popId, place } of pairs) {
    const btn = document.getElementById(btnId);
    const pop = document.getElementById(popId);
    if (!btn || !pop) continue;

    pop.addEventListener('toggle', ev => {
      const opened = ev.newState === 'open';
      btn.setAttribute('aria-expanded', opened ? 'true' : 'false');
      if (!opened || supportsAnchor) return;
      positionFallback(btn, pop, place);
    });
  }

  if (!supportsAnchor) {
    window.addEventListener('resize', () => {
      for (const { btnId, popId, place } of pairs) {
        const btn = document.getElementById(btnId);
        const pop = document.getElementById(popId);
        if (btn && pop && pop.matches(':popover-open')) {
          positionFallback(btn, pop, place);
        }
      }
    }, { passive: true });
  }
}

function hidePopoverSafe(id) {
  const el = document.getElementById(id);
  if (!el || typeof el.hidePopover !== 'function') return;
  const doHide = () => {
    try {
      if (el.matches(':popover-open')) el.hidePopover();
    } catch (_) {}
  };
  doHide();
  setTimeout(doHide, 0);
}

// ==================== 模型选择（自绘 DSH 菜单 + 自动跳过未连接模型 + 记住偏好） ====================
function getSelectedModel() {
  const raw = STATE.selectedModelKey || document.getElementById('model-picker')?.dataset.value || '';
  const idx = raw.indexOf('|');
  if (idx === -1) return { provider: 'local', model: raw };
  return { provider: raw.slice(0, idx), model: raw.slice(idx + 1) };
}

function updateModelStatusDot() {
  const dot = document.getElementById('model-status-dot');
  if (!dot) return;
  const sel = getSelectedModel();
  const match = STATE.models.find(m => m.provider === sel.provider && m.id === sel.model);
  const avail = match ? Boolean(match.available) : true;
  dot.className = `w-1.5 h-1.5 rounded-full shrink-0 ${avail ? 'bg-emerald-500' : 'bg-amber-400'}`;
  dot.title = avail ? '模型在线可用' : '所选模型当前未连接';
}

function renderModelMenuPopover() {
  const pop = document.getElementById('model-menu-popover');
  if (!pop) return;
  const curKey = STATE.selectedModelKey || document.getElementById('model-picker')?.dataset.value || '';
  const availList = STATE.models.filter(m => m.available);
  const offList = STATE.models.filter(m => !m.available);
  const renderRow = m => {
    const val = `${m.provider}|${m.id}`;
    const isSel = val === curKey;
    return `
      <button type="button" role="menuitemradio" aria-checked="${isSel ? 'true' : 'false'}" data-model-key="${esc(val)}" class="model-menu-item dsh-menu-item ${isSel ? 'is-selected' : ''} ${!m.available ? 'opacity-65' : ''}">
        <span class="min-w-0 flex-1">
          <span class="flex items-center gap-1.5 min-w-0">
            <span class="w-1.5 h-1.5 rounded-full shrink-0 ${m.available ? 'bg-emerald-500' : 'bg-amber-400'}"></span>
            <span class="font-mono text-[12px] font-medium truncate">${esc(m.label || m.id)}</span>
          </span>
          <span class="block text-[10px] text-slate-400 pl-3 truncate">${esc(m.badge || m.provider)}${m.available ? '' : ' · 未连接'}</span>
        </span>
        <span class="text-slate-900 font-semibold shrink-0">${isSel ? '✓' : ''}</span>
      </button>
    `;
  };
  const sections = [];
  if (availList.length) {
    sections.push(`<div class="px-2 pt-1 text-[10px] font-semibold uppercase tracking-wider text-slate-400">在线可用模型</div>`);
    sections.push(availList.map(renderRow).join(''));
  }
  if (offList.length) {
    sections.push(`<div class="px-2 pt-1.5 text-[10px] font-semibold uppercase tracking-wider text-slate-400 border-t border-slate-100 mt-1">离线 / 未配置模型</div>`);
    sections.push(offList.map(renderRow).join(''));
  }
  pop.innerHTML = sections.join('') || '<div class="px-2.5 py-2 text-slate-400">暂无可用模型</div>';
}

function selectModelByKey(val, { save = true, toast = false } = {}) {
  const clean = String(val || '').trim();
  if (!clean) return;
  STATE.selectedModelKey = clean;
  const mp = document.getElementById('model-picker');
  const lbl = document.getElementById('model-btn-label');
  if (mp) mp.dataset.value = clean;
  const idx = clean.indexOf('|');
  const prov = idx >= 0 ? clean.slice(0, idx) : 'local';
  const id = idx >= 0 ? clean.slice(idx + 1) : clean;
  const match = STATE.models.find(m => m.provider === prov && m.id === id);
  if (lbl) {
    lbl.textContent = match
      ? `${match.label || match.id}${match.badge ? ` · ${match.badge}` : ''}${match.available ? '' : ' (未连接)'}`
      : (id || '选择模型');
  }
  if (save) {
    try { localStorage.setItem(PREF_MODEL_KEY, clean); } catch (_) {}
  }
  updateModelStatusDot();
  renderModelMenuPopover();
  hidePopoverSafe('model-menu-popover');
  if (toast) {
    showToast(`已切换推理模型：${match?.label || id}`, 'info', 2000);
  }
}

function populateModelPicker(modelsRes) {
  const mp = document.getElementById('model-picker');
  if (!mp) return;
  const list = Array.isArray(modelsRes?.models) ? modelsRes.models : [];
  STATE.models = list;

  const defKey = `${modelsRes?.default_provider || 'local'}|${modelsRes?.default_model || ''}`;
  let savedPref = '';
  try { savedPref = localStorage.getItem(PREF_MODEL_KEY) || ''; } catch (_) {}

  const ordered = [
    ...list.filter(m => m.available),
    ...list.filter(m => !m.available),
  ];

  const findKey = key => ordered.find(m => `${m.provider}|${m.id}` === key);
  let chosenKey = '';
  const prefObj = savedPref ? findKey(savedPref) : null;
  const defObj = findKey(defKey);
  const firstAvail = ordered.find(m => m.available);

  if (prefObj && prefObj.available) chosenKey = savedPref;
  else if (defObj && defObj.available) chosenKey = defKey;
  else if (firstAvail) chosenKey = `${firstAvail.provider}|${firstAvail.id}`;
  else chosenKey = defKey;

  selectModelByKey(chosenKey, { save: false, toast: false });
}

const PERMISSION_PRESETS = [
  {
    value: 'guarded_standard',
    shortLabel: '受控运维模式',
    title: '受控运维模式（写操作审批）',
    desc: '高危写操作与设备换包均强制弹出底部人工审批接管面板',
  },
  {
    value: 'readonly_patrol',
    shortLabel: '只读巡检模式',
    title: '只读巡检模式（零写入）',
    desc: '确定性禁止一切写操作，插件页自动置灰拦截所有写工具',
  },
  {
    value: 'lab_auto_review',
    shortLabel: '台架自动审查',
    title: '台架自动审查模式（低危放行）',
    desc: '隔离工作区报告写入自动放行，设备变更操作仍强制人工审批',
  },
];

function renderPresetMenuPopover() {
  const pop = document.getElementById('preset-menu-popover');
  const btn = document.getElementById('permission-preset-picker');
  const lbl = document.getElementById('preset-btn-label');
  const cur = STATE.permissionPreset || 'guarded_standard';
  const curObj = PERMISSION_PRESETS.find(x => x.value === cur) || PERMISSION_PRESETS[0];
  if (btn) btn.dataset.value = curObj.value;
  if (lbl) lbl.textContent = curObj.shortLabel;
  if (!pop) return;
  pop.innerHTML = `
    <div class="px-2 pt-1 pb-0.5 text-[10px] font-semibold uppercase tracking-wider text-slate-400">会话权限预设策略</div>
    ${PERMISSION_PRESETS.map(item => {
      const sel = item.value === curObj.value;
      return `
        <button type="button" role="menuitemradio" aria-checked="${sel ? 'true' : 'false'}" data-preset-val="${esc(item.value)}" class="preset-menu-item dsh-menu-item ${sel ? 'is-selected' : ''}">
          <span class="min-w-0 flex-1">
            <span class="block text-xs font-medium text-slate-800">${esc(item.title)}</span>
            <span class="block text-[10px] text-slate-400 leading-snug mt-0.5">${esc(item.desc)}</span>
          </span>
          <span class="text-slate-900 font-semibold shrink-0">${sel ? '✓' : ''}</span>
        </button>
      `;
    }).join('')}
  `;
}

function setPermissionPreset(val, { showNotice = true } = {}) {
  const clean = PERMISSION_PRESETS.some(x => x.value === val) ? val : 'guarded_standard';
  STATE.permissionPreset = clean;
  renderPresetMenuPopover();
  renderPlugins();
  renderBuiltinConfigList();
  if (STATE.activePluginDetail) renderPluginDetailView();
  hidePopoverSafe('preset-menu-popover');
  if (showNotice) {
    const labelMap = {
      guarded_standard: '已切换为「受控运维模式」（写操作强制对话内审批）',
      readonly_patrol: '已切换为「只读巡检模式」（确定性禁止一切写操作，插件页已同步置灰写工具）',
      lab_auto_review: '已切换为「台架自动审查模式」（隔离工作区报告写入自动放行，设备操作仍须人工审批）',
    };
    showToast(labelMap[clean] || `已切换权限模式：${clean}`, 'info', 2600);
  }
}

// ==================== 右侧双 Tab 实用抽屉（默认折叠，支持引用溯源 & 工作区文件 & 遥测） ====================
function setInspectorOpen(open, tabName = null) {
  const el = document.getElementById('inspector-rail');
  const btn = document.getElementById('toggle-inspector-btn');
  if (!el) return;
  const wasOpen = !el.hidden && !el.classList.contains('hidden');
  if (open) {
    el.hidden = false;
    el.classList.remove('hidden', '!hidden');
    el.classList.add('flex');
    btn?.setAttribute('aria-expanded', 'true');
    if (tabName) {
      switchDrawerTab(tabName, { skipRefreshIfSame: wasOpen && STATE.activeDrawerTab === tabName });
    } else if (!wasOpen && STATE.activeDrawerTab === 'artifacts') {
      refreshWorkspaceFiles();
    }
  } else {
    el.hidden = true;
    el.classList.remove('flex', 'xl:flex');
    el.classList.add('hidden', '!hidden');
    btn?.setAttribute('aria-expanded', 'false');
  }
}

function toggleInspector() {
  const el = document.getElementById('inspector-rail');
  if (!el) return;
  const isVisible = !el.hidden && window.getComputedStyle(el).display !== 'none';
  setInspectorOpen(!isVisible);
}

function switchDrawerTab(tabName, { skipRefreshIfSame = false } = {}) {
  const nextTab = tabName === 'telemetry' ? 'telemetry' : 'artifacts';
  const changed = STATE.activeDrawerTab !== nextTab;
  STATE.activeDrawerTab = nextTab;
  const tabs = [
    { key: 'artifacts', tab: document.getElementById('drawer-tab-artifacts'), panel: document.getElementById('drawer-panel-artifacts') },
    { key: 'telemetry', tab: document.getElementById('drawer-tab-telemetry'), panel: document.getElementById('drawer-panel-telemetry') },
  ];
  for (const item of tabs) {
    const active = item.key === STATE.activeDrawerTab;
    if (item.tab) {
      item.tab.setAttribute('aria-selected', active ? 'true' : 'false');
      item.tab.classList.toggle('text-slate-900', active);
      item.tab.classList.toggle('border-slate-900', active);
      item.tab.classList.toggle('font-semibold', active);
      item.tab.classList.toggle('text-slate-500', !active);
      item.tab.classList.toggle('border-transparent', !active);
    }
    if (item.panel) {
      item.panel.hidden = !active;
    }
  }
  if (STATE.activeDrawerTab === 'artifacts' && (!skipRefreshIfSame || changed)) {
    refreshWorkspaceFiles();
  }
}

function updateDrawerBadgeCount() {
  const pill = document.getElementById('drawer-badge-count');
  const citePill = document.getElementById('citation-count-pill');
  const count = STATE.citationsCatalog.length;
  if (citePill) citePill.textContent = `${count} 条`;
  if (pill) {
    pill.textContent = String(count);
    pill.hidden = count === 0;
  }
}

function resetCitationViewer() {
  STATE.activeCitationIdx = -1;
  const strip = document.getElementById('citation-list-strip');
  if (strip) {
    strip.innerHTML = '';
    strip.hidden = true;
  }
  const viewer = document.getElementById('citation-viewer');
  if (viewer) {
    viewer.innerHTML = '<div class="text-slate-400">点击对话中的引用徽标（📄 文档 P.xx），可在此查看完整原文切片与相关性分值。</div>';
  }
}

function parseStructuredCitation(rawText) {
  const txt = String(rawText || '').trim();
  const lines = txt.split('\n');
  const first = lines[0] || '';
  if (first.startsWith('[') && first.includes(' | ')) {
    const headerInner = first.replace(/^\[/, '').replace(/\]$/, '');
    const parts = headerInner.split(' | ').map(x => x.trim()).filter(Boolean);
    const metaBadges = [];
    for (const part of parts.slice(1)) {
      const colonIdx = part.indexOf(':');
      if (colonIdx > 0) {
        const k = part.slice(0, colonIdx).trim();
        const v = part.slice(colonIdx + 1).trim();
        if (v) metaBadges.push({ k, v });
      }
    }
    const body = lines.slice(1).join('\n').trim() || txt;
    return { metaBadges, body };
  }
  return { metaBadges: [], body: txt };
}

function renderCitationListStrip() {
  const strip = document.getElementById('citation-list-strip');
  if (!strip) return;
  if (!STATE.citationsCatalog.length) {
    strip.innerHTML = '';
    strip.hidden = true;
    return;
  }
  strip.hidden = false;
  strip.innerHTML = STATE.citationsCatalog.map((c, idx) => {
    const active = idx === STATE.activeCitationIdx;
    const loc = c.source_locator || (c.page ? `P.${c.page}` : '');
    const shortName = String(c.source_file || '文档').replace(/^.*\//, '');
    return `<button type="button" data-drawer-cite-idx="${idx}" class="drawer-cite-pill px-2 py-0.5 rounded-md border text-[10px] font-mono transition max-w-full truncate ${
      active
        ? 'bg-blue-600 text-white border-blue-600 font-semibold'
        : 'bg-white text-slate-600 border-slate-200 hover:border-blue-300 hover:text-blue-700'
    }" title="${esc(shortName)} ${esc(loc)}">#${idx + 1} ${esc(shortName)}${loc ? ` ${esc(loc)}` : ''}</button>`;
  }).join('');
}

function inspectCitation(citeObj, idx = -1) {
  if (!citeObj) return;
  const viewer = document.getElementById('citation-viewer');
  if (!viewer) return;
  if (idx >= 0) STATE.activeCitationIdx = idx;
  else {
    const found = STATE.citationsCatalog.indexOf(citeObj);
    STATE.activeCitationIdx = found >= 0 ? found : STATE.activeCitationIdx;
  }
  renderCitationListStrip();

  const rawExcerpt = String(citeObj.text || citeObj.excerpt || citeObj.child_text || '（该引用未附带原始文本切片，请通过 /rag 重新检索查看详情）');
  const parsed = parseStructuredCitation(rawExcerpt);
  const loc = citeObj.source_locator || (citeObj.page ? `P.${citeObj.page}` : '');
  const scoreVal = citeObj.score != null ? Number(citeObj.score) : null;
  const scoreTone = scoreVal != null && scoreVal >= 0.7
    ? 'text-emerald-700 bg-emerald-50 border-emerald-200'
    : 'text-blue-700 bg-blue-50 border-blue-200';
  const scoreHtml = citeObj.score != null ? `<span class="text-[10px] font-mono border px-1.5 py-0.5 rounded shrink-0 ${scoreTone}">score ${esc(citeObj.score)}</span>` : '';
  const metaTagsHtml = parsed.metaBadges.length
    ? `<div class="flex flex-wrap gap-1">${parsed.metaBadges.slice(0, 5).map(b => `<span class="px-1.5 py-0.5 rounded bg-slate-100 text-slate-600 border border-slate-200/80 text-[10px] font-mono max-w-full truncate" title="${esc(b.k)}: ${esc(b.v)}">${esc(b.k)}: ${esc(b.v)}</span>`).join('')}</div>`
    : '';

  viewer.innerHTML = `
    <div class="rounded-lg bg-white border border-blue-200 p-2.5 space-y-2">
      <div class="flex items-start justify-between gap-2">
        <div class="min-w-0">
          <div class="font-mono font-semibold text-blue-800 break-all">${esc(citeObj.source_file || '未知文档')} ${esc(loc)}</div>
          ${citeObj.section_title ? `<div class="text-[11px] text-slate-500 mt-0.5">${esc(citeObj.section_title)}</div>` : ''}
        </div>
        ${scoreHtml}
      </div>
      ${metaTagsHtml}
      <div class="text-xs text-slate-700 whitespace-pre-wrap leading-relaxed max-h-64 overflow-y-auto scroll-thin bg-slate-50 p-2.5 rounded border border-slate-100">${esc(parsed.body)}</div>
      <div class="flex justify-end">
        <button type="button" id="copy-citation-btn" class="text-[11px] text-blue-600 hover:underline font-medium">复制原文切片</button>
        <span class="sr-only" role="status"></span>
      </div>
    </div>
  `;
  viewer.querySelector('#copy-citation-btn')?.addEventListener('click', e => {
    copyTextWithFeedback(e.currentTarget, `[${citeObj.source_file || ''} ${loc}]\n${parsed.body}`, '已复制 ✓');
  });
  setInspectorOpen(true, 'artifacts');
}

function hideWorkspacePreview() {
  const wrap = document.getElementById('workspace-preview-wrap');
  const previewEl = document.getElementById('workspace-file-preview');
  if (wrap) wrap.hidden = true;
  if (previewEl) {
    previewEl.textContent = '';
    previewEl.dataset.fullText = '';
  }
}

async function refreshWorkspaceFiles() {
  const listEl = document.getElementById('workspace-files-list');
  const previewEl = document.getElementById('workspace-file-preview');
  if (!listEl) return;
  const reqSeq = ++STATE.wsReqSeq;
  const sid = STATE.sessionId;
  if (previewEl && previewEl.dataset.sessionId !== String(sid || '')) {
    hideWorkspacePreview();
    previewEl.dataset.sessionId = String(sid || '');
  }
  if (!STATE.principal || !sid) {
    STATE.workspaceFiles = [];
    listEl.innerHTML = '<div class="text-slate-400">当前会话工作区暂无产物文件（发送消息并在沙箱生成文件后将自动出现在此）。</div>';
    hideWorkspacePreview();
    return;
  }
  const resp = await apiFetch(`/workspace/files?session_id=${encodeURIComponent(sid)}`).catch(() => null);
  if (reqSeq !== STATE.wsReqSeq || sid !== STATE.sessionId) return;
  if (!resp || !resp.ok) {
    STATE.workspaceFiles = [];
    listEl.innerHTML = '<div class="text-slate-400">当前会话工作区暂无产物文件。</div>';
    return;
  }
  const data = await safeJson(resp, { files: [] });
  if (reqSeq !== STATE.wsReqSeq || sid !== STATE.sessionId) return;
  const files = data.files || [];
  STATE.workspaceFiles = files;
  if (!files.length) {
    listEl.innerHTML = '<div class="text-slate-400">当前会话工作区暂无产物文件（沙箱生成文件后将自动出现在此）。</div>';
    hideWorkspacePreview();
    return;
  }
  listEl.innerHTML = files.map(f => {
    const kb = f.size_bytes >= 1024 ? `${(f.size_bytes / 1024).toFixed(1)} KB` : `${f.size_bytes} B`;
    const encodedPath = encodeWorkspacePath(f.path);
    return `
      <div class="flex items-center justify-between gap-2 bg-white px-2.5 py-1.5 rounded-lg border border-slate-200 hover:border-blue-200 transition">
        <button type="button" data-ws-preview="${esc(f.path)}" class="ws-preview-btn text-left font-mono text-[11px] text-slate-800 hover:text-blue-700 truncate flex-1" title="${esc(f.path)}">📄 ${esc(f.path)}</button>
        <span class="text-[10px] font-mono text-slate-400 shrink-0">${esc(kb)}</span>
        <a href="/workspace/files/${encodedPath}?session_id=${encodeURIComponent(sid)}&download=true" class="text-[11px] text-blue-600 hover:underline shrink-0" title="下载文件">↓</a>
      </div>
    `;
  }).join('');
}

function renderWorkspacePreviewContent(mode = null) {
  const previewEl = document.getElementById('workspace-file-preview');
  const btnMd = document.getElementById('ws-mode-md');
  const btnRaw = document.getElementById('ws-mode-raw');
  if (!previewEl) return;
  const nextMode = mode === 'raw' ? 'raw' : (mode === 'md' ? 'md' : (STATE.wsPreviewMode || 'md'));
  STATE.wsPreviewMode = nextMode;
  const fullTxt = previewEl.dataset.fullText || '';
  const shown = fullTxt.slice(0, 12000) + (fullTxt.length > 12000 ? '\n\n... (已截断，请点击 ↓ 下载完整文件)' : '');
  if (nextMode === 'md') {
    previewEl.className = 'p-3 text-slate-800 text-xs max-h-72 overflow-auto scroll-thin prose-msg';
    previewEl.innerHTML = renderMarkdown(shown);
  } else {
    previewEl.className = 'p-3 bg-slate-900 text-slate-100 text-[11px] font-mono whitespace-pre-wrap break-all max-h-72 overflow-auto scroll-thin';
    previewEl.textContent = shown;
  }
  for (const [k, btn] of [['md', btnMd], ['raw', btnRaw]]) {
    if (!btn) continue;
    const on = k === nextMode;
    btn.classList.toggle('bg-white', on);
    btn.classList.toggle('text-slate-900', on);
    btn.classList.toggle('font-medium', on);
    btn.classList.toggle('text-slate-500', !on);
  }
}

async function previewWorkspaceFile(relPath) {
  const wrap = document.getElementById('workspace-preview-wrap');
  const nameEl = document.getElementById('workspace-preview-name');
  const previewEl = document.getElementById('workspace-file-preview');
  const sid = STATE.sessionId;
  if (!previewEl || !relPath || !sid) return;
  const reqSeq = STATE.wsReqSeq;
  const resp = await apiFetch(`/workspace/files/${encodeWorkspacePath(relPath)}?session_id=${encodeURIComponent(sid)}`).catch(() => null);
  if (reqSeq !== STATE.wsReqSeq || sid !== STATE.sessionId) return;
  if (!resp || !resp.ok) {
    showToast('预览工作区文件失败', 'error');
    return;
  }
  const txt = await resp.text();
  if (reqSeq !== STATE.wsReqSeq || sid !== STATE.sessionId) return;
  STATE.wsPreviewPath = relPath;
  previewEl.dataset.sessionId = sid;
  previewEl.dataset.fullText = txt.slice(0, 65536);
  const isMd = /\.(md|markdown|txt)$/i.test(relPath);
  renderWorkspacePreviewContent(isMd ? 'md' : 'raw');
  if (nameEl) nameEl.textContent = relPath;
  if (wrap) wrap.hidden = false;
  setInspectorOpen(true, 'artifacts');
}

// ==================== 知识库文档上传与 Kafka 入库状态追踪 ====================
function renderIngestJobsBox() {
  const sec = document.getElementById('rag-ingest-section');
  const box = document.getElementById('rag-ingest-list');
  if (!sec || !box) return;
  if (!STATE.ingestJobs.length) {
    sec.hidden = true;
    return;
  }
  sec.hidden = false;
  box.innerHTML = STATE.ingestJobs.slice(0, 5).map(j => {
    const st = String(j.status || 'QUEUED').toUpperCase();
    const badgeCls = st === 'COMPLETED'
      ? 'bg-emerald-100 text-emerald-800'
      : (st.includes('FAIL') ? 'bg-rose-100 text-rose-800' : 'bg-amber-100 text-amber-800');
    return `
      <div class="bg-white rounded-lg border border-teal-200 px-2.5 py-1.5 flex items-center justify-between gap-2">
        <div class="min-w-0">
          <div class="font-mono text-[11px] text-slate-800 truncate">${esc(j.filename)}</div>
          <div class="text-[10px] text-slate-400 font-mono">${esc(j.job_id)}${j.chunk_count ? ` · ${j.chunk_count} 切片` : ''}</div>
        </div>
        <span class="px-1.5 py-0.5 rounded text-[10px] font-mono font-semibold shrink-0 ${badgeCls}">${esc(st)}</span>
      </div>
    `;
  }).join('');
}

async function pollIngestJobIfAdmin(jobId) {
  if (!STATE.policy?.allow_admin_observability || !jobId) return;
  const epoch = STATE.authEpoch;
  for (let i = 0; i < 15; i++) {
    await new Promise(r => setTimeout(r, 1500));
    if (epoch !== STATE.authEpoch) return;
    const resp = await apiFetch(`/rag/v2/ingest-jobs/${encodeURIComponent(jobId)}`).catch(() => null);
    if (epoch !== STATE.authEpoch || !resp || !resp.ok) return;
    const job = await safeJson(resp, null);
    if (epoch !== STATE.authEpoch || !job) return;
    const idx = STATE.ingestJobs.findIndex(x => x.job_id === jobId);
    if (idx >= 0) STATE.ingestJobs[idx] = { ...STATE.ingestJobs[idx], ...job };
    renderIngestJobsBox();
    const st = String(job.status || '').toUpperCase();
    if (st === 'COMPLETED') {
      showToast(`知识库文档 ${job.filename} 已索引完成（${job.chunk_count || 0} 切片）`, 'success');
      return;
    }
    if (st.includes('FAIL')) {
      showToast(`文档 ${job.filename} 入库失败：${job.error_message || st}`, 'error');
      return;
    }
  }
}

async function uploadKnowledgeDoc(file) {
  if (!file) return;
  if (file.size > MAX_CLIENT_DOC_BYTES) {
    showToast('知识库文档超过 20 MiB 上限，请拆分后上传。', 'warn');
    return;
  }
  const dotIdx = file.name.lastIndexOf('.');
  const ext = dotIdx >= 0 ? file.name.slice(dotIdx).toLowerCase() : '';
  if (!ALLOWED_DOC_EXTS.has(ext)) {
    showToast(`暂不支持 ${ext || '该格式'} 文档（支持 PDF/MD/TXT/DOCX/XLSX/CSV/YAML/JSON）。`, 'warn');
    return;
  }
  const fd = new FormData();
  fd.append('file', file);
  showToast(`正在上传 ${file.name} 至异步知识库队列…`, 'info', 2500);
  const resp = await apiFetch('/rag/v2/documents/upload', { method: 'POST', body: fd }).catch(() => null);
  if (!resp) {
    showToast('知识库上传网络异常', 'error');
    return;
  }
  const data = await safeJson(resp, {});
  if (!resp.ok) {
    showToast(`文档上传失败：${formatApiError(data, resp.status)}`, 'error');
    return;
  }
  STATE.ingestJobs.unshift({
    job_id: data.job_id || 'queued',
    filename: data.filename || file.name,
    status: data.status || 'QUEUED',
    chunk_count: 0,
  });
  renderIngestJobsBox();
  setInspectorOpen(true, 'artifacts');
  showToast(`已入队：${file.name}（Job ${data.job_id}）`, 'success');
  pollIngestJobIfAdmin(data.job_id);
}

// ==================== Antigravity 实时 Focus 计时器、运行中排队与会话上下文顶条 ====================
function stopActiveFocusTimer() {
  if (STATE.activeFocusTimer) {
    clearInterval(STATE.activeFocusTimer);
    STATE.activeFocusTimer = null;
  }
  STATE.activeFocusStartMs = 0;
  STATE.activeFocusLabel = '';
  const liveEl = document.getElementById('composer-live-timer');
  if (liveEl) liveEl.textContent = '';
}

function getActiveSessionTitle() {
  if (STATE.sessionId) {
    const match = STATE.sessions.find(s => s.session_id === STATE.sessionId);
    if (match?.title) return match.title;
  }
  if (STATE.lastUserPrompt) {
    return STATE.lastUserPrompt.slice(0, 36) + (STATE.lastUserPrompt.length > 36 ? '…' : '');
  }
  return '新对话';
}

function updateSessionContextBar({ focusLabel = '', awaitingApproval = false } = {}) {
  const bar = document.getElementById('session-context-bar');
  const titleEl = document.getElementById('session-title-trigger');
  const pill = document.getElementById('session-live-pill');
  const welcomeHidden = document.getElementById('welcome-view')?.classList.contains('hidden');
  if (!bar) return;
  // 非对话全屏视图（插件 / 站级态势 / 上下文洞察）自动隐藏对话上下文标题栏，杜绝上下文串台
  const shouldShow = STATE.activeMainView === 'chat' && Boolean(STATE.sessionId || STATE.streaming || welcomeHidden);
  bar.hidden = !shouldShow;
  if (!shouldShow) return;

  if (titleEl) {
    titleEl.textContent = getActiveSessionTitle();
    titleEl.disabled = !STATE.sessionId;
  }
  if (!pill) return;
  if (awaitingApproval) {
    pill.className = 'inline-flex items-center gap-1.5 px-2 py-0.5 rounded-full bg-amber-50 text-amber-800 border border-amber-200 text-[11px] font-mono shrink-0';
    pill.textContent = '⏸ 等待人工审批';
    return;
  }
  if (STATE.streaming) {
    const lbl = focusLabel || STATE.activeFocusLabel || '推理流进行中…';
    const sec = STATE.activeFocusStartMs ? ((Date.now() - STATE.activeFocusStartMs) / 1000).toFixed(1) : '0.0';
    pill.className = 'inline-flex items-center gap-1.5 px-2 py-0.5 rounded-full bg-blue-50 text-blue-700 border border-blue-200 text-[11px] font-mono shrink-0 max-w-[260px] truncate';
    pill.textContent = `● ${lbl} · ${sec}s`;
    return;
  }
  const match = STATE.sessions.find(s => s.session_id === STATE.sessionId);
  const count = match?.message_count ?? document.querySelectorAll('#chat-thread .chat-turn-item').length;
  pill.className = 'inline-flex items-center gap-1.5 px-2 py-0.5 rounded-full bg-slate-100 text-slate-600 text-[11px] font-mono shrink-0';
  pill.textContent = count > 0 ? `${count} 条消息` : '就绪';
}

function syncComposerActionButtons() {
  const sendBtn = document.getElementById('send-btn');
  const stopBtn = document.getElementById('stop-btn');
  const queueBtn = document.getElementById('queue-btn');
  const hasDraft = Boolean(document.getElementById('chat-input')?.value?.trim());
  const canSend = hasDraft || Boolean(STATE.pendingImageBase64 || STATE.pendingPresetId);
  if (STATE.streaming) {
    sendBtn?.classList.add('hidden');
    stopBtn?.classList.remove('hidden');
    queueBtn?.classList.toggle('hidden', !hasDraft);
  } else {
    stopBtn?.classList.add('hidden');
    queueBtn?.classList.add('hidden');
    sendBtn?.classList.remove('hidden');
    if (sendBtn) {
      sendBtn.classList.toggle('bg-slate-900', canSend);
      sendBtn.classList.toggle('hover:bg-slate-800', canSend);
      sendBtn.classList.toggle('bg-blue-200', !canSend);
      sendBtn.classList.toggle('hover:bg-blue-300', !canSend);
    }
  }
}

function setQueuedPrompt(text) {
  const clean = String(text || '').trim();
  STATE.queuedPrompt = clean || null;
  const bar = document.getElementById('queued-prompt-bar');
  const txtEl = document.getElementById('queued-prompt-text');
  if (bar && txtEl) {
    txtEl.textContent = clean;
    bar.hidden = !clean;
  }
  syncComposerActionButtons();
}

function clearQueuedPrompt() {
  setQueuedPrompt('');
}

function saveCurrentComposerDraft() {
  const inp = document.getElementById('chat-input');
  if (!inp) return;
  const key = STATE.sessionId || '__new__';
  if (inp.value) STATE.draftsBySession.set(key, inp.value);
  else STATE.draftsBySession.delete(key);
}

function restoreComposerDraft(sessionId) {
  const inp = document.getElementById('chat-input');
  if (!inp) return;
  const key = sessionId || '__new__';
  const saved = STATE.draftsBySession.get(key) || '';
  inp.value = saved;
  if (!SUPPORTS_FIELD_SIZING) {
    inp.style.height = 'auto';
    if (saved) inp.style.height = `${Math.min(inp.scrollHeight, 176)}px`;
  }
  syncComposerActionButtons();
}

function mergeQueuedIntoComposer() {
  if (!STATE.queuedPrompt) return false;
  const queued = STATE.queuedPrompt;
  clearQueuedPrompt();
  const inp = document.getElementById('chat-input');
  if (inp) {
    const cur = inp.value.trim();
    inp.value = cur ? `${queued}\n${cur}` : queued;
    if (!SUPPORTS_FIELD_SIZING) {
      inp.style.height = 'auto';
      inp.style.height = `${Math.min(inp.scrollHeight, 176)}px`;
    }
    saveCurrentComposerDraft();
    syncComposerActionButtons();
  }
  return true;
}

function exportCurrentSessionMarkdown() {
  const items = Array.from(document.querySelectorAll('#chat-thread .chat-turn-item'));
  if (!items.length) {
    showToast('当前会话暂无可导出的对话内容', 'info', 2200);
    return;
  }
  const title = getActiveSessionTitle();
  const lines = [`# ${title}`, '', `> 导出时间：${new Date().toLocaleString()} · BoardOps-Agent`, ''];
  for (const el of items) {
    const role = el.dataset.turnRole || 'assistant';
    const raw = el.dataset.rawText || (role === 'assistant'
      ? (el.querySelector('.turn-body')?.innerText?.trim() || '')
      : (el.querySelector('.user-msg-text')?.innerText?.trim() || ''));
    if (!raw) continue;
    lines.push(role === 'user' ? '## 👤 用户' : '## 🤖 BoardOps-Agent');
    lines.push('');
    lines.push(raw);
    lines.push('');
  }
  const blob = new Blob([lines.join('\n')], { type: 'text/markdown;charset=utf-8' });
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  const safeName = title.replace(/[^\w\u4e00-\u9fa5-]+/g, '_').slice(0, 40) || 'session';
  a.href = url;
  a.download = `boardops_${safeName}.md`;
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
  showToast('已导出对话为 Markdown', 'success', 2200);
}

function syncSidebarAria() {
  const sb = document.getElementById('left-sidebar');
  const btn = document.getElementById('toggle-sidebar-btn');
  if (!sb || !btn) return;
  if (window.innerWidth >= 768) {
    sb.classList.add('hidden');
    sb.classList.remove('flex');
    sb.classList.toggle('sidebar-collapsed', Boolean(STATE.sidebarCollapsedDesktop));
    btn.setAttribute('aria-expanded', STATE.sidebarCollapsedDesktop ? 'false' : 'true');
  } else {
    sb.classList.remove('sidebar-collapsed');
    const open = !sb.classList.contains('hidden');
    btn.setAttribute('aria-expanded', open ? 'true' : 'false');
  }
}

function toggleLeftSidebar(forceOpen = null) {
  const sb = document.getElementById('left-sidebar');
  const btn = document.getElementById('toggle-sidebar-btn');
  if (!sb) return;
  if (window.innerWidth >= 768) {
    const nextCollapsed = forceOpen === null ? !STATE.sidebarCollapsedDesktop : !forceOpen;
    STATE.sidebarCollapsedDesktop = nextCollapsed;
    sb.classList.toggle('sidebar-collapsed', nextCollapsed);
    btn?.setAttribute('aria-expanded', nextCollapsed ? 'false' : 'true');
  } else {
    const open = forceOpen === null ? sb.classList.contains('hidden') : Boolean(forceOpen);
    sb.classList.toggle('hidden', !open);
    sb.classList.toggle('flex', open);
    btn?.setAttribute('aria-expanded', open ? 'true' : 'false');
  }
}

function setupInspectorResize() {
  const handle = document.getElementById('inspector-resize-handle');
  const rail = document.getElementById('inspector-rail');
  if (!handle || !rail) return;
  let dragging = false;
  let startX = 0;
  let startW = 320;
  handle.addEventListener('pointerdown', e => {
    if (window.innerWidth < 1024) return;
    dragging = true;
    startX = e.clientX;
    startW = rail.getBoundingClientRect().width || 320;
    handle.classList.add('is-dragging');
    handle.setPointerCapture?.(e.pointerId);
    e.preventDefault();
  });
  handle.addEventListener('pointermove', e => {
    if (!dragging) return;
    const nextW = Math.max(280, Math.min(560, Math.round(startW + (startX - e.clientX))));
    rail.style.width = `${nextW}px`;
  });
  const stopDrag = e => {
    if (!dragging) return;
    dragging = false;
    handle.classList.remove('is-dragging');
    if (e?.pointerId != null) handle.releasePointerCapture?.(e.pointerId);
  };
  handle.addEventListener('pointerup', stopDrag);
  handle.addEventListener('pointercancel', stopDrag);
  window.addEventListener('resize', () => {
    if (window.innerWidth < 1024) rail.style.width = '';
  }, { passive: true });
}

function setupDialogClosedByFallback() {
  if ('closedBy' in HTMLDialogElement.prototype) return;
  const outside = (e, dialog) => {
    const r = dialog.getBoundingClientRect();
    return e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom;
  };
  for (const dialog of document.querySelectorAll('dialog[closedby="any"]')) {
    let pressedOutside = false;
    dialog.addEventListener('pointerdown', e => { pressedOutside = outside(e, dialog); });
    dialog.addEventListener('pointerup', e => { if (pressedOutside && outside(e, dialog)) dialog.close(); });
  }
}

// ==================== 认证与身份状态管理 ====================
function abortActiveStreamLocally({ cancelServer = false } = {}) {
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

function resetUserWorkspaceUiState({ cancelServer = true } = {}) {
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

async function ensureAuthenticated() {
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

function applyAuthState(data) {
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
  const insRole = document.getElementById('insights-role-badge');
  if (insRole) insRole.textContent = role;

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
  const adminLink = document.getElementById('nav-admin-link');
  if (adminLink) adminLink.classList.toggle('opacity-50', !canAdmin);
  const menuAdminLink = document.getElementById('menu-admin-link');
  if (menuAdminLink) menuAdminLink.hidden = !canAdmin;

  if (data.quota) updateQuotaInspector(data.quota);
}

function updateQuotaInspector(q) {
  const used = Number(q.user_used || 0);
  const lim = Number(q.user_limit || 120000);
  const pct = Math.min(100, Math.round((used / Math.max(1, lim)) * 100));
  const widthStr = `${Math.max(2, pct)}%`;
  const usedStr = `今日已用 ${used.toLocaleString()} tok`;
  const limStr = `限额 ${Math.round(lim / 1000)}k`;
  document.getElementById('quota-bar').style.width = widthStr;
  document.getElementById('quota-used-text').textContent = usedStr;
  document.getElementById('quota-limit-text').textContent = limStr;
  const insBar = document.getElementById('insights-quota-bar');
  if (insBar) insBar.style.width = widthStr;
  const insUsed = document.getElementById('insights-quota-used');
  if (insUsed) insUsed.textContent = usedStr;
  const insLim = document.getElementById('insights-quota-limit');
  if (insLim) insLim.textContent = limStr;
}

async function onIdentitySwitch(username) {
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

async function logoutSession() {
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

async function submitLogin() {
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
async function reloadPluginsAndSessions() {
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

async function bootstrap() {
  syncSidebarAria();
  setupPopoverAnchorFallbacks();
  setupInspectorResize();
  setupDialogClosedByFallback();
  const authed = await ensureAuthenticated();
  if (!authed) return;
  await bootstrapAfterAuth();
}

async function bootstrapAfterAuth() {
  const [healthRes, modelsRes, scenRes, presetRes] = await Promise.all([
    apiFetch('/health').then(r => safeJson(r, {})).catch(() => ({})),
    apiFetch('/models').then(r => (r.ok ? safeJson(r, { models: [] }) : { models: [] })).catch(() => ({ models: [] })),
    apiFetch('/sim/scenarios').then(r => safeJson(r, [])).catch(() => []),
    apiFetch('/multimodal/presets').then(r => safeJson(r, [])).catch(() => []),
  ]);

  const instId = healthRes.instance_id || 'api-local';
  document.getElementById('insp-instance-pill').textContent = instId;
  const insInst = document.getElementById('insights-instance-pill');
  if (insInst) insInst.textContent = instId;
  const kbStr = 'v' + (healthRes.kb_version || 1);
  document.getElementById('kv-kbv').textContent = kbStr;
  const insKbv = document.getElementById('insights-kv-kbv');
  if (insKbv) insKbv.textContent = kbStr;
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
function syncChatEmptyLayout() {
  const viewChat = document.getElementById('view-chat');
  const welcome = document.getElementById('welcome-view');
  if (!viewChat || !welcome) return;
  const isEmpty = !welcome.classList.contains('hidden');
  viewChat.dataset.chatEmpty = isEmpty ? 'true' : 'false';
}

function switchMainView(viewName = 'chat') {
  const allowed = new Set(['chat', 'plugins', 'site-ops', 'insights']);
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
  } else if (next === 'insights') {
    renderInspectorConstraints();
    refreshSessionEventLedger();
  } else {
    syncChatEmptyLayout();
  }
  updateSessionContextBar();
  if (window.innerWidth < 768) {
    toggleLeftSidebar(false);
  }
}

function switchPluginsSubtab(tabName = 'installed') {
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

function getPluginIconTileHtml(pluginName) {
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

async function refreshSiteOpsData() {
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

function populateSiteContextPicker() {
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

function renderSiteOpsView() {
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

function renderToolsSummaryBadges() {
  const pCount = STATE.enabledPlugins.length;
  const mCount = STATE.runtimeMcps.length;
  const txt = mCount > 0 ? `插件 ${pCount}+${mCount}` : `插件 ${pCount}`;
  const lbl = document.getElementById('tools-menu-label');
  if (lbl) lbl.textContent = txt;
  const sb = document.getElementById('sidebar-tools-summary');
  if (sb) sb.textContent = mCount > 0 ? `${pCount} 插件 · ${mCount} 外部 MCP` : `${pCount} 个已启用插件`;
  const sbCnt = document.getElementById('sidebar-plugin-count');
  if (sbCnt) sbCnt.textContent = String(pCount + mCount);
}

function getPermissionPresetMeta(preset = STATE.permissionPreset) {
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

function getToolPresetPolicy(tool, preset = STATE.permissionPreset) {
  if (!tool?.is_write) {
    return { blocked: false, label: '只读直通', cls: 'bg-blue-50 text-blue-700' };
  }
  if (preset === 'readonly_patrol') {
    return { blocked: true, label: '只读巡检已拦截', cls: 'bg-rose-50 text-rose-700 border border-rose-200/80' };
  }
  if (preset === 'lab_auto_review' && tool.short_name === 'write_workspace_file') {
    return { blocked: false, label: '台架自动放行', cls: 'bg-emerald-50 text-emerald-700' };
  }
  return { blocked: false, label: '写操作需审批', cls: 'bg-amber-50 text-amber-700' };
}

async function savePluginSettings(patch, successMsg = '插件配置已持久化保存') {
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

function renderBuiltinConfigList() {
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

function openPluginDetail(kind, id) {
  STATE.activePluginDetail = { kind, id };
  const listView = document.getElementById('plugins-list-view');
  const detailView = document.getElementById('plugin-detail-view');
  if (listView) listView.hidden = true;
  if (detailView) detailView.hidden = false;
  renderPluginDetailView();
}

function closePluginDetail() {
  STATE.activePluginDetail = null;
  const listView = document.getElementById('plugins-list-view');
  const detailView = document.getElementById('plugin-detail-view');
  if (listView) listView.hidden = false;
  if (detailView) detailView.hidden = true;
}

function collectPluginConfigFormValues(form) {
  const values = {};
  if (!form) return values;
  form.querySelectorAll('input[name]').forEach(inp => {
    const key = inp.name;
    const ftype = inp.dataset.fieldType;
    values[key] = ftype === 'boolean' ? Boolean(inp.checked) : Number(inp.value);
  });
  return values;
}

function syncPluginConfigFormDirty(form) {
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

function initPluginConfigFormDirtyState() {
  const form = document.getElementById('plugin-detail-config-form');
  if (!form) return;
  form.dataset.initialJson = JSON.stringify(collectPluginConfigFormValues(form));
  syncPluginConfigFormDirty(form);
}

function renderPluginDetailView() {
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

function renderConfigFieldRow(f, currentVal) {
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

function renderPlugins() {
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

function renderRuntimeMcps() {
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

function togglePlugin(name, on, { persist = false } = {}) {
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

function renderDynamicComposerSlots() {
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

function getDynamicSlashItems() {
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

function renderDynamicStartersAndSlash() {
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

function renderInspectorConstraints() {
  const box = document.getElementById('insp-constraints');
  const insBox = document.getElementById('insights-constraints');
  const active = STATE.plugins.filter(p => STATE.enabledPlugins.includes(p.name));
  if (!active.length) {
    const emptyHtml = '<div class="text-slate-500">当前仅运行微内核内置原语（纯净通用模式）</div>';
    if (box) box.innerHTML = emptyHtml;
    if (insBox) insBox.innerHTML = emptyHtml;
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
  if (insBox) insBox.innerHTML = html;
}

function getSessionTimeBucket(sess) {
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

async function togglePinSession(sid, nextPinned) {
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

function openSessionRowMenu(anchorBtn, sess) {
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

function renderSessionList() {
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

async function refreshSessions() {
  STATE.sessions = await apiFetch('/chat/sessions').then(r => (r.ok ? safeJson(r, []) : [])).catch(() => []);
  renderSessionList();
  updateSessionContextBar();
}

function startNewSession() {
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

async function renameSessionFlow(sid, currentTitle) {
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

async function deleteSession(sid, title = '') {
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

async function loadSession(sid) {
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

  // 恢复该会话持久化的插件勾选集合（与当前角色允许集合取交集）
  const sessMeta = data.session || {};
  if (Array.isArray(sessMeta.enabled_plugins) && sessMeta.enabled_plugins.length) {
    const permittedNames = new Set(STATE.plugins.filter(p => p.permitted !== false).map(p => p.name));
    const restored = sessMeta.enabled_plugins.filter(n => permittedNames.has(n));
    if (restored.length) {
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

function resetSessionTelemetryStats() {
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

function recordSessionTurnTelemetry(meta, stepCount = 0) {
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

function updateSessionTelemetryBar() {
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

function resetContextTelemetryUI() {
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
  setTxt('insights-ctx-pct', '0%');
  setTxt('sidebar-ctx-badge', '0%');
  setW('bar-layer0', '0%');
  setW('bar-layer1', '0%');
  setW('bar-layer2', '0%');
  setW('insights-bar-l0', '0%');
  setW('insights-bar-l1', '0%');
  setW('insights-bar-l2', '0%');
  setTxt('ctx-l0', '0');
  setTxt('ctx-l1', '0');
  setTxt('ctx-l2', '0');
  setTxt('insights-ctx-l0', '0');
  setTxt('insights-ctx-l1', '0');
  setTxt('insights-ctx-l2', '0');
  setTxt('ctx-tokens', '~0');
  setTxt('insights-ctx-tokens', '~0');
  setTxt('insights-rtctx-status', '新会话待初始化');
}

function updateContextInspector(tel, { hasMessages = true } = {}) {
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
  setTxt('insights-ctx-pct', `${pct}%`);
  setTxt('sidebar-ctx-badge', pillLabel);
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
  setW('insights-bar-l0', w0);
  setW('insights-bar-l1', w1);
  setW('insights-bar-l2', w2);
  setTxt('insights-ctx-l0', l0);
  setTxt('insights-ctx-l1', l1);
  setTxt('insights-ctx-l2', l2);
  setTxt('insights-ctx-tokens', `~${estTok}`);

  const kv = tel.kv_cache || {};
  const pHash = tel.stable_prefix_hash || kv.stable_prefix_hash;
  if (pHash) {
    setTxt('kv-hash', pHash);
    setTxt('insights-kv-hash', pHash);
  }
  const hitRatio = kv.hit_ratio_pct || 0;
  const kvStr = `${kv.cached_tokens || 0} (${hitRatio}%)`;
  setTxt('kv-cached', kvStr);
  setTxt('insights-kv-cached', kvStr);
  setTxt('ctx-pop-kv', `${hitRatio}%`);

  const skBox = document.getElementById('insp-skills');
  const insSkBox = document.getElementById('insights-skills');
  const sks = tel.loaded_skills || [];
  const skHtml = sks.length
    ? sks.map(s => `<span class="px-2 py-0.5 rounded-md bg-slate-100 text-slate-800 border border-slate-200 font-mono text-[10px]">${esc(s)}</span>`).join('')
    : '<span>模型按需通过 load_skill 读取</span>';
  if (skBox) skBox.innerHTML = skHtml;
  if (insSkBox) insSkBox.innerHTML = skHtml;

  const rtEl = document.getElementById('insights-rtctx-status');
  if (rtEl) {
    const rt = tel.runtime_context || {};
    const autoCnt = Number(tel.auto_compaction_count || 0);
    const rtTxt = rt.hash
      ? `${rt.reused ? 'KV 前缀复用' : '尾部差量更新'} · ${rt.hash}${autoCnt > 0 ? ` · 自动压缩 ${autoCnt}次` : ''}`
      : `L0 稳定复用${autoCnt > 0 ? ` · 自动压缩 ${autoCnt}次` : ''}`;
    rtEl.textContent = rtTxt;
  }
}

function formatLocalTime(isoStr) {
  if (!isoStr) return '';
  try {
    const d = new Date(isoStr);
    if (Number.isNaN(d.getTime())) return String(isoStr).slice(11, 19);
    return d.toLocaleTimeString([], { hour12: false, hour: '2-digit', minute: '2-digit', second: '2-digit' });
  } catch (_) {
    return String(isoStr).slice(11, 19);
  }
}

function formatHumanEventEntry(ev) {
  const type = String(ev.event_type || 'event');
  const p = ev.payload || {};
  const callId = String(p.call_id || p.checkpoint_id || '');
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
      summary: `${p.tool || p.tool_name || 'tool'}${p.latency_ms != null ? ` (${p.latency_ms}ms)` : ''}${p.truncated ? ' · 已溢出落盘' : ''}${p.tainted ? ' · 外源隔离' : ''}`,
    },
    'approval/asked': {
      label: '触发审批',
      tone: 'bg-amber-50 text-amber-800',
      summary: `${p.tool || p.tool_name || 'write_tool'}${p.target_device ? ` → ${p.target_device}` : ''}${p.tainted ? ' · 含外源日志污点' : ''}`,
    },
    'approval/decided': {
      label: p.approved ? '审批批准' : '审批拒绝',
      tone: p.approved ? 'bg-emerald-50 text-emerald-700' : 'bg-slate-200 text-slate-700',
      summary: `${p.tool || p.checkpoint_id || ''} · ${p.approved ? '允许一次' : '拒绝执行'}${p.reason ? `（${String(p.reason).slice(0, 80)}）` : ''}`,
    },
    'compaction/auto': {
      label: '自动压缩',
      tone: 'bg-violet-50 text-violet-700',
      summary: `阶段 ${p.stage || 'auto'} · 释放 ${p.saved_chars || p.freed_chars || 0} 字符预算`,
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
    session_forked: {
      label: '分支创建',
      tone: 'bg-slate-100 text-slate-700',
      summary: `源自 ${p.source_session_id || '上一会话'}${p.copied_messages != null ? `（继承 ${p.copied_messages} 条消息）` : ''}`,
    },
  };
  const entry = map[type] || {
    label: type,
    tone: 'bg-slate-100 text-slate-700',
    summary: JSON.stringify(p).slice(0, 120),
  };
  return { ...entry, callId, rawJson: JSON.stringify(p, null, 2) };
}

function renderHumanEventLedger(events, container, { highlightCallId = '', chronological = false } = {}) {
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

async function refreshSessionEventLedger() {
  const box = document.getElementById('insights-ledger-list');
  if (!box) return;
  if (!STATE.sessionId) {
    box.innerHTML = '<div class="text-slate-400">当前未选中持久化会话，发起对话后可检视完整事件账本。</div>';
    return;
  }
  const resp = await apiFetch(`/chat/sessions/${encodeURIComponent(STATE.sessionId)}/events?limit=100`).catch(() => null);
  if (!resp || !resp.ok) {
    box.innerHTML = '<div class="text-slate-400">暂无法加载当前会话事件账本。</div>';
    return;
  }
  const data = await safeJson(resp, { events: [] });
  const evs = Array.isArray(data.events) ? data.events : [];
  renderHumanEventLedger(evs, box, { chronological: false });
}

async function refreshSessionTrajectory(highlightCallId = '') {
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

function switchSessionSubtab(tab = 'chat', { highlightCallId = '' } = {}) {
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

function openSessionTrajectory(callId = '') {
  switchMainView('chat');
  switchSessionSubtab('trajectory', { highlightCallId: callId });
}

async function forkCurrentSession(upToMessageId = null, sourceSessionId = null) {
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

// ==================== 消息渲染（DSH 极简 2 级步骤卡 + IN/OUT + 交付物 + 扁平操作栏） ====================
function appendUserBubble(text, attachments = [], messageId = null) {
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

function createAssistantTurn(promptForRegen = '') {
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

function setTurnLiveFocus(turn, label) {
  if (!turn?.meta) return;
  const clean = String(label || '正在推理…').trim();
  STATE.activeFocusLabel = clean;
  const sec = STATE.activeFocusStartMs ? ((Date.now() - STATE.activeFocusStartMs) / 1000).toFixed(1) : '0.0';
  turn.meta.innerHTML = `<span class="inline-flex items-center gap-1.5 px-2.5 py-0.5 rounded-full bg-blue-50 text-blue-700 border border-blue-200 font-medium"><span class="w-1.5 h-1.5 rounded-full bg-blue-600 animate-pulse"></span><span>${esc(clean)}</span><span class="turn-live-sec font-mono text-[10px] text-blue-500">${esc(sec)}s</span></span>`;
  updateSessionContextBar({ focusLabel: clean });
}

function formatTurnUsageSummary(meta) {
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

function cancelPendingTurnRender(turn) {
  if (turn.rafId != null) {
    cancelAnimationFrame(turn.rafId);
    turn.rafId = null;
  }
  turn.rafPending = false;
}

function appendTurnError(turn, errMsg) {
  if (!turn?.errorBox) return;
  turn.errorBox.classList.remove('hidden');
  const box = document.createElement('div');
  box.className = 'p-2.5 rounded-lg bg-rose-50 border border-rose-200 text-rose-700 text-xs';
  box.textContent = errMsg;
  turn.errorBox.appendChild(box);
  scrollToBottom(false);
}

function scheduleTurnMarkdownRender(turn) {
  if (turn.rafPending) return;
  turn.rafPending = true;
  turn.rafId = requestAnimationFrame(() => {
    turn.rafPending = false;
    turn.rafId = null;
    turn.body.innerHTML = renderMarkdown(turn.rawText);
    scrollToBottom(false);
  });
}

function openTurnUsagePopover(anchorBtn, meta) {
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

function setTurnFooterMeta(turn, meta, createdAt = null) {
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

function wireFeedbackButtons(turn, sessionId, messageId, modelName) {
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

function addStepToTurn(turn, html, { autoExpand = false, tone = 'info', toolName = '' } = {}) {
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

function renderToolStepRow(turn, st, { autoExpand = false } = {}) {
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

function renderArtifactsBlock(turn, artifacts) {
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

function renderPlanCard(turn, steps) {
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

function renderRegisterTables(turn, regs) {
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

function renderDomainCard(turn, card) {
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

function renderCitations(turn, citations) {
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

function buildApprovalSummaryFields(pending) {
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

function showApprovalTakeover(pending, sessionId, turn = null) {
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

function clearApprovalTakeover() {
  STATE.activeApprovalTakeover = null;
  const panel = document.getElementById('composer-approval-panel');
  const box = document.getElementById('composer-box');
  const strip = document.getElementById('composer-context-strip');
  if (panel) panel.hidden = true;
  if (box) box.hidden = false;
  if (strip) strip.hidden = false;
}

function renderApprovalCard(turn, pending, sessionId, alreadyResolved = false) {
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

async function submitInChatApproval(sessionId, targetId, approved) {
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
    clearApprovalTakeover();
    const execFailed = approved && (
      data.status === 'failed'
      || data.executed === false
      || data.remediation_result?.executed === false
    );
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

function hydrateSavedAssistantTurn(turn, msg, resolvedApprovalIds = new Set()) {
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
function renderAttachmentBar(errorText = '') {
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

function clearAttachments() {
  STATE.pendingImageBase64 = null;
  STATE.pendingImageName = '';
  STATE.pendingPresetId = null;
  const imgInp = document.getElementById('image-file-input');
  if (imgInp) imgInp.value = '';
  renderAttachmentBar();
}

function attachImageFile(f, onLoadedToast = '') {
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

function onImageSelected(ev) {
  const f = ev.target.files?.[0];
  hidePopoverSafe('attach-menu-popover');
  if (!f) return;
  attachImageFile(f);
}

function onPresetDiagramPick(chosenOrEl) {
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

function onScenarioPick(chosenOrEl) {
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

// ==================== 统一 / 指令与 @ 上下文菜单（完整键盘导航 ↑/↓/Tab/Enter/Esc） ====================
function hideSlashMenu() {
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

function getAtMentionItems(query) {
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

function renderSlashMenu(items, mode = '/') {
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

function insertSlash(cmd) {
  switchMainView('chat');
  const inp = document.getElementById('chat-input');
  inp.value = cmd;
  hideSlashMenu();
  syncComposerActionButtons();
  inp.focus();
}

function applyAutocompleteItem(item) {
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

function sendStarter(text) {
  switchMainView('chat');
  sendMessageDirect(text);
}

function runCompact() {
  switchMainView('chat');
  sendMessageDirect('/compact');
}

// ==================== 智能贴底滚动（不抢夺用户上滑阅读） ====================
function isNearBottom(thresholdPx = 90) {
  const sc = document.getElementById('chat-scroll');
  if (!sc) return true;
  return (sc.scrollHeight - sc.scrollTop - sc.clientHeight) <= thresholdPx;
}

function updateScrollBottomPill() {
  const btn = document.getElementById('scroll-bottom-btn');
  if (!btn) return;
  btn.hidden = isNearBottom(140);
}

function scrollToBottom(force = false) {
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
async function cancelCurrentRun() {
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

async function processSseFrame(frame, turn, subagentMap, runState) {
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

async function consumeSseResponse(resp, turn, subagentMap, runState) {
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

async function sendCurrentMessage() {
  return sendMessageDirect(null);
}

async function sendMessageDirect(overrideText = null) {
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
function openMcpModal() {
  document.getElementById('mcp-modal-msg').textContent = '';
  document.getElementById('mcp-modal').classList.remove('hidden');
}
function closeMcpModal() { document.getElementById('mcp-modal').classList.add('hidden'); }
async function submitConnectMcp() {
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
async function disconnectRuntimeMcp(serverId, serverName = '') {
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
async function openApiKeyModal() {
  hidePopoverSafe('user-menu-popover');
  const b = document.getElementById('new-apikey-banner');
  if (b) {
    b.textContent = '';
    b.classList.add('hidden');
  }
  document.getElementById('apikey-modal').classList.remove('hidden');
  await refreshApiKeys();
}
function closeApiKeyModal() {
  const b = document.getElementById('new-apikey-banner');
  if (b) {
    b.textContent = '';
    b.classList.add('hidden');
  }
  document.getElementById('apikey-modal').classList.add('hidden');
}
async function refreshApiKeys() {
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
async function createApiKey() {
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
async function revokeApiKey(keyId, keyName = '') {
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
function buildCommandPaletteItems(query) {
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
      title: '打开上下文洞察视图',
      subtitle: '查看 L0/L1/L2 预算、KV Cache 前缀与 FinOps 配额',
      shortcut: 'Insights',
      keywords: 'context insights kv cache quota 上下文 洞察',
      run: () => switchMainView('insights'),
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

function hasBlockingModalOpen() {
  if (!document.getElementById('login-modal')?.classList.contains('hidden')) return true;
  if (!document.getElementById('mcp-modal')?.classList.contains('hidden')) return true;
  if (!document.getElementById('apikey-modal')?.classList.contains('hidden')) return true;
  return Boolean(document.querySelector('dialog[open]:not(#cmd-palette-dialog)'));
}

function renderCommandPaletteList() {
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

function openCommandPalette() {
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

function executeCommandPaletteItem(idx) {
  const item = STATE.cmdItems[idx];
  const dlg = document.getElementById('cmd-palette-dialog');
  if (dlg?.open) dlg.close();
  if (item && typeof item.run === 'function') item.run();
}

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
document.getElementById('session-trajectory-refresh-btn')?.addEventListener('click', () => refreshSessionTrajectory());
document.getElementById('rail-expand-btn')?.addEventListener('click', () => toggleLeftSidebar(true));
document.getElementById('rail-new-session-btn')?.addEventListener('click', startNewSession);
document.getElementById('rail-plugins-btn')?.addEventListener('click', () => switchMainView('plugins'));
document.getElementById('rail-site-ops-btn')?.addEventListener('click', () => switchMainView('site-ops'));
document.getElementById('rail-insights-btn')?.addEventListener('click', () => switchMainView('insights'));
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
document.getElementById('nav-view-insights')?.addEventListener('click', () => switchMainView('insights'));
document.getElementById('insights-ledger-refresh-btn')?.addEventListener('click', refreshSessionEventLedger);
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
document.getElementById('insights-compact-btn')?.addEventListener('click', runCompact);
document.getElementById('new-session-btn')?.addEventListener('click', startNewSession);
document.getElementById('session-search-input')?.addEventListener('input', e => {
  STATE.sessionFilter = e.target.value || '';
  renderSessionList();
});
document.getElementById('add-mcp-btn')?.addEventListener('click', openMcpModal);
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
