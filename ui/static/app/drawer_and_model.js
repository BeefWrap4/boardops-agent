// BoardOps-Agent v5.3 Model/Preset Menus, Utility Drawer, Ingest Queue & Focus Bar
import { renderBuiltinConfigList, renderPluginDetailView, renderPlugins } from './auth_and_plugins.js';
import { ALLOWED_DOC_EXTS, MAX_CLIENT_DOC_BYTES, PREF_MODEL_KEY, STATE, SUPPORTS_FIELD_SIZING } from './state.js';
import { apiFetch, copyTextWithFeedback, encodeWorkspacePath, esc, formatApiError, hidePopoverSafe, renderMarkdown, safeJson, showToast } from './utils.js';

// ==================== 模型选择（自绘 DSH 菜单 + 自动跳过未连接模型 + 记住偏好） ====================
export function getSelectedModel() {
  const raw = STATE.selectedModelKey || document.getElementById('model-picker')?.dataset.value || '';
  const idx = raw.indexOf('|');
  if (idx === -1) return { provider: 'local', model: raw };
  return { provider: raw.slice(0, idx), model: raw.slice(idx + 1) };
}

export function updateModelStatusDot() {
  const dot = document.getElementById('model-status-dot');
  if (!dot) return;
  const sel = getSelectedModel();
  const match = STATE.models.find(m => m.provider === sel.provider && m.id === sel.model);
  const avail = match ? Boolean(match.available) : true;
  dot.className = `w-1.5 h-1.5 rounded-full shrink-0 ${avail ? 'bg-emerald-500' : 'bg-amber-400'}`;
  dot.title = avail ? '模型在线可用' : '所选模型当前未连接';
}

export function renderModelMenuPopover() {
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

export function selectModelByKey(val, { save = true, toast = false } = {}) {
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

export function populateModelPicker(modelsRes) {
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

export const PERMISSION_PRESETS = [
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

export function renderPresetMenuPopover() {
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

export function setPermissionPreset(val, { showNotice = true } = {}) {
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
export function setInspectorOpen(open, tabName = null) {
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

export function toggleInspector() {
  const el = document.getElementById('inspector-rail');
  if (!el) return;
  const isVisible = !el.hidden && window.getComputedStyle(el).display !== 'none';
  setInspectorOpen(!isVisible);
}

export function switchDrawerTab(tabName, { skipRefreshIfSame = false } = {}) {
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

export function updateDrawerBadgeCount() {
  const pill = document.getElementById('drawer-badge-count');
  const citePill = document.getElementById('citation-count-pill');
  const count = STATE.citationsCatalog.length;
  if (citePill) citePill.textContent = `${count} 条`;
  if (pill) {
    pill.textContent = String(count);
    pill.hidden = count === 0;
  }
}

export function resetCitationViewer() {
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

export function parseStructuredCitation(rawText) {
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

export function renderCitationListStrip() {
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

export function inspectCitation(citeObj, idx = -1) {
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
          <div class="font-mono font-semibold text-blue-800 break-words leading-snug">${esc(citeObj.source_file || '未知文档')} ${esc(loc)}</div>
          ${citeObj.section_title ? `<div class="text-[11px] text-slate-500 mt-0.5">${esc(citeObj.section_title)}</div>` : ''}
        </div>
        ${scoreHtml}
      </div>
      ${metaTagsHtml}
      <div class="prose-msg text-xs text-slate-700 leading-relaxed max-h-64 overflow-y-auto scroll-thin bg-slate-50 p-2.5 rounded border border-slate-100">${renderMarkdown(parsed.body)}</div>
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

export function hideWorkspacePreview() {
  const wrap = document.getElementById('workspace-preview-wrap');
  const previewEl = document.getElementById('workspace-file-preview');
  if (wrap) wrap.hidden = true;
  if (previewEl) {
    previewEl.textContent = '';
    previewEl.dataset.fullText = '';
  }
}

export async function refreshWorkspaceFiles() {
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

export function renderWorkspacePreviewContent(mode = null) {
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

export async function previewWorkspaceFile(relPath) {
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
export function renderIngestJobsBox() {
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

export async function pollIngestJobIfAdmin(jobId) {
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

export async function uploadKnowledgeDoc(file) {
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
export function stopActiveFocusTimer() {
  if (STATE.activeFocusTimer) {
    clearInterval(STATE.activeFocusTimer);
    STATE.activeFocusTimer = null;
  }
  STATE.activeFocusStartMs = 0;
  STATE.activeFocusLabel = '';
  const liveEl = document.getElementById('composer-live-timer');
  if (liveEl) liveEl.textContent = '';
}

export function getActiveSessionTitle() {
  if (STATE.sessionId) {
    const match = STATE.sessions.find(s => s.session_id === STATE.sessionId);
    if (match?.title) return match.title;
  }
  if (STATE.lastUserPrompt) {
    return STATE.lastUserPrompt.slice(0, 36) + (STATE.lastUserPrompt.length > 36 ? '…' : '');
  }
  return '新对话';
}

export function updateSessionContextBar({ focusLabel = '', awaitingApproval = false } = {}) {
  const bar = document.getElementById('session-context-bar');
  const titleEl = document.getElementById('session-title-trigger');
  const pill = document.getElementById('session-live-pill');
  const welcomeHidden = document.getElementById('welcome-view')?.classList.contains('hidden');
  if (!bar) return;
  // 非对话全屏视图（插件 / 站级态势）自动隐藏对话上下文标题栏，杜绝上下文串台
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

export function syncComposerActionButtons() {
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

export function setQueuedPrompt(text) {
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

export function clearQueuedPrompt() {
  setQueuedPrompt('');
}

export function saveCurrentComposerDraft() {
  const inp = document.getElementById('chat-input');
  if (!inp) return;
  const key = STATE.sessionId || '__new__';
  if (inp.value) STATE.draftsBySession.set(key, inp.value);
  else STATE.draftsBySession.delete(key);
}

export function restoreComposerDraft(sessionId) {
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

export function mergeQueuedIntoComposer() {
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

export function exportCurrentSessionMarkdown() {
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

export function syncSidebarAria() {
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

export function toggleLeftSidebar(forceOpen = null) {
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

export function setupInspectorResize() {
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

export function setupDialogClosedByFallback() {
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
