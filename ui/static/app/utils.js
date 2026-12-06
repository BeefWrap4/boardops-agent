// BoardOps-Agent v5.3 API Fetch, Dialogs, Clipboard, Markdown & Popover Utilities
import { resetUserWorkspaceUiState } from './auth_and_plugins.js';
import { STATE } from './state.js';

export function authHeaders() {
  return {};
}

export function formatApiError(data, status) {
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

export function encodeWorkspacePath(relPath) {
  return String(relPath || '')
    .split('/')
    .filter(Boolean)
    .map(seg => encodeURIComponent(seg))
    .join('/');
}

export async function apiFetch(url, options = {}) {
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

export async function safeJson(resp, fallback = {}) {
  try {
    return await resp.json();
  } catch (_) {
    return fallback;
  }
}

export function esc(str) {
  return String(str ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

// ==================== 非侵入 Toast 通知 & 原生 <dialog> 确认框 ====================
export function showToast(message, tone = 'info', durationMs = 3600) {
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

export function askConfirm({ title = '确认操作', desc = '', confirmText = '确认执行' }) {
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

export function askRename(currentTitle) {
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
export function legacyCopyText(text) {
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

export const _copyTimers = new WeakMap();
export async function copyTextWithFeedback(btn, text, successLabel = '已复制 ✓') {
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

export function copyCodeBlock(btn) {
  const pre = btn.closest('.code-wrap')?.querySelector('pre code');
  if (!pre) return;
  copyTextWithFeedback(btn, pre.textContent || '', '已复制 ✓');
}

// ==================== Markdown 渲染（防 XSS + 表格 + 代码块） ====================
export function renderInlineMarkdown(s) {
  return s
    .replace(/\*\*(.+?)\*\*/g, '<strong class="font-semibold text-slate-900">$1</strong>')
    .replace(/`([^`]+)`/g, '<code>$1</code>');
}

export function renderMarkdown(md) {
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
export function setupPopoverAnchorFallbacks() {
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

export function hidePopoverSafe(id) {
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
