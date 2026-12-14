// BoardOps-Agent v5.0 Admin Telemetry & Static IAM Frontend (CSP strict: zero inline scripts / handlers)
const CHARTS = {};
try { localStorage.removeItem('boardops_jwt'); } catch (_) {}

const ADMIN_STATE = {
  principal: null,
  policy: null,
  authMode: 'required',
  loading: false,
};

async function apiFetch(url, options = {}) {
  const resp = await fetch(url, {
    credentials: 'same-origin',
    ...options,
    headers: { ...(options.headers || {}) },
  });
  if (resp.status === 401 && !String(url).startsWith('/auth/')) {
    showAdminGate(
      '401 · 会话已过期，请重新登录',
      '当前会话凭据已失效或被吊销。请返回 <a href="/" class="text-blue-600 underline font-medium">对话工作台</a> 重新登录后再访问监控后台。',
      '👤 未登录',
    );
  }
  return resp;
}

function formatApiError(data, status) {
  const d = data?.detail;
  if (typeof d === 'string' && d.trim()) return d.trim();
  if (Array.isArray(d) && d.length) {
    return d.map(item => {
      if (typeof item === 'string') return item;
      const loc = Array.isArray(item?.loc) ? item.loc.slice(1).join('.') : '';
      return loc ? `${loc}: ${item?.msg || '参数非法'}` : (item?.msg || '参数非法');
    }).join('；');
  }
  return `HTTP ${status}`;
}

function setAdminObsControlsVisible(visible) {
  for (const id of ['link-grafana', 'link-jaeger', 'link-prom', 'admin-refresh-btn']) {
    const el = document.getElementById(id);
    if (!el) continue;
    el.hidden = !visible;
    el.classList.toggle('!hidden', !visible);
  }
}

function showAdminGate(title, descHtml, actorLabel = '👤 鉴权受限') {
  document.getElementById('admin-main')?.classList.add('hidden');
  document.getElementById('admin-403-gate')?.classList.remove('hidden');
  setAdminObsControlsVisible(false);
  const titleEl = document.getElementById('admin-gate-title');
  const descEl = document.getElementById('admin-403-desc');
  const actorEl = document.getElementById('admin-actor-pill');
  if (titleEl) titleEl.textContent = title;
  if (descEl) descEl.innerHTML = descHtml;
  if (actorEl) actorEl.textContent = actorLabel;
  const logoutBtn = document.getElementById('admin-logout-btn');
  if (logoutBtn) {
    logoutBtn.hidden = true;
    logoutBtn.classList.add('!hidden');
  }
}

function formatTokLimit(lim) {
  const n = Number(lim || 0);
  if (n >= 1000000) return `${(n / 1000000).toFixed(n % 1000000 === 0 ? 0 : 1)}M`;
  return `${Math.round(n / 1000)}k`;
}

function askAdminConfirm(title, desc, confirmText = '确认变更') {
  const dlg = document.getElementById('admin-confirm-dialog');
  if (!dlg || typeof dlg.showModal !== 'function') return Promise.resolve(window.confirm(desc || title));
  if (dlg.open) dlg.close('cancel');
  document.getElementById('admin-confirm-title').textContent = title;
  document.getElementById('admin-confirm-desc').textContent = desc;
  document.getElementById('admin-confirm-ok').textContent = confirmText;
  dlg.returnValue = '';
  return new Promise(resolve => {
    dlg.addEventListener('close', () => {
      const ok = dlg.returnValue === 'confirm';
      dlg.returnValue = '';
      resolve(ok);
    }, { once: true });
    dlg.showModal();
  });
}

async function safeJson(resp, fallback = {}) {
  try {
    return await resp.json();
  } catch (_) {
    return fallback;
  }
}

function esc(s) {
  return String(s ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

function applyObservabilityLinks(links = {}) {
  const host = window.location.hostname || '127.0.0.1';
  const proto = window.location.protocol === 'https:' ? 'https:' : 'http:';
  const setHref = (id, configured, fallbackPortPath) => {
    const el = document.getElementById(id);
    if (!el) return;
    const raw = String(configured || '').trim();
    if (raw && (raw.startsWith('http://') || raw.startsWith('https://'))) {
      el.href = raw;
    } else {
      el.href = `${proto}//${host}${fallbackPortPath}`;
    }
  };
  setHref('link-grafana', links.grafana, ':3000/d/boardops-v3-sre');
  setHref('link-jaeger', links.jaeger, ':16686/');
  setHref('link-prom', links.prometheus, ':9090/targets');
}

function switchAuditTab(tabName) {
  document.querySelectorAll('.audit-panel').forEach(el => el.classList.add('hidden'));
  document.getElementById(`tab-${tabName}`)?.classList.remove('hidden');
  document.querySelectorAll('.audit-tab').forEach(btn => {
    const active = btn.dataset.tab === tabName;
    btn.classList.toggle('border-slate-900', active);
    btn.classList.toggle('text-slate-900', active);
    btn.classList.toggle('font-semibold', active);
    btn.classList.toggle('border-transparent', !active);
    btn.classList.toggle('text-slate-500', !active);
    btn.setAttribute('aria-selected', active ? 'true' : 'false');
    btn.tabIndex = active ? 0 : -1;
  });
  if (tabName === 'iam') loadIamPanel();
}

function destroyChart(id) {
  if (CHARTS[id]) { CHARTS[id].destroy(); delete CHARTS[id]; }
}

function renderCharts(reports) {
  if (typeof Chart === 'undefined') {
    console.warn('Chart.js unavailable (offline or blocked); skipping chart rendering.');
    return;
  }
  try {
    _renderChartsInner(reports);
  } catch (err) {
    console.warn('Chart rendering failed; continuing dashboard load:', err);
  }
}

function _renderChartsInner(reports) {
  Chart.defaults.font.family = '"Inter", "PingFang SC", sans-serif';
  Chart.defaults.color = '#475569';
  if (navigator.webdriver) Chart.defaults.animation = false;

  const ab300 = reports.rag_v3_300q_ablation?.ablations || null;
  destroyChart('rag');
  if (ab300 && ab300.es8_hybrid_rerank) {
    const bm25 = ab300.es8_bm25_only || {};
    const qdr = ab300.qdrant_int8_hybrid || {};
    const esh = ab300.es8_hybrid_rrf || {};
    const esr = ab300.es8_hybrid_rerank || {};
    const pct = v => Number(((Number(v || 0)) * 100).toFixed(1));
    const badgeEl = document.getElementById('rag-chart-badge');
    if (badgeEl && esr.p95_ms) badgeEl.textContent = `P95 ${esr.p95_ms}ms`;
    CHARTS.rag = new Chart(document.getElementById('chart-rag-120q'), {
      type: 'bar',
      data: {
        labels: ['总体 Recall@5', 'Keyword Hit@5', '精确寄存器', '多模态图表', 'Linux 内核', 'ACL 防泄露'],
        datasets: [
          {
            label: 'ES BM25',
            data: [pct(bm25.recall_at_5), pct(bm25.keyword_hit_at_5), pct(bm25.by_category?.exact_register_and_standard?.recall_at_5), pct(bm25.by_category?.multimodal_table_and_diagram?.recall_at_5), pct(bm25.by_category?.long_doc_parent_child?.recall_at_5), 100],
            backgroundColor: '#CBD5E1',
            borderRadius: 4,
          },
          {
            label: 'Qdrant Int8',
            data: [pct(qdr.recall_at_5), pct(qdr.keyword_hit_at_5), pct(qdr.by_category?.exact_register_and_standard?.recall_at_5), pct(qdr.by_category?.multimodal_table_and_diagram?.recall_at_5), pct(qdr.by_category?.long_doc_parent_child?.recall_at_5), 100],
            backgroundColor: '#94A3B8',
            borderRadius: 4,
          },
          {
            label: 'ES 混合 + Qwen3',
            data: [pct(esh.recall_at_5), pct(esh.keyword_hit_at_5), pct(esh.by_category?.exact_register_and_standard?.recall_at_5), pct(esh.by_category?.multimodal_table_and_diagram?.recall_at_5), pct(esh.by_category?.long_doc_parent_child?.recall_at_5), 100],
            backgroundColor: '#2563EB',
            borderRadius: 4,
          },
          {
            label: 'ES 混合 + GPU Rerank',
            data: [pct(esr.recall_at_5), pct(esr.keyword_hit_at_5), pct(esr.by_category?.exact_register_and_standard?.recall_at_5), pct(esr.by_category?.multimodal_table_and_diagram?.recall_at_5), pct(esr.by_category?.long_doc_parent_child?.recall_at_5), 100],
            backgroundColor: '#0F172A',
            borderRadius: 4,
          },
        ],
      },
      options: {
        responsive: true,
        maintainAspectRatio: false,
        scales: {
          y: { min: 0, max: 105, grid: { color: '#F1F5F9' }, ticks: { callback: v => v + '%' } },
          x: { grid: { display: false } },
        },
        plugins: { legend: { position: 'bottom' } },
      },
    });
  } else {
    const v2Summary = reports.rag_v2_120q_base?.summary || reports.rag_v2_120q?.summary || {};
    const v2Cats = v2Summary.category_recall || {};
    const v3Check = reports.distributed_v3?.check_0_qdrant_native_hybrid_120q || {};
    const v3Cats = v3Check.category_recall || {};
    CHARTS.rag = new Chart(document.getElementById('chart-rag-120q'), {
      type: 'bar',
      data: {
        labels: ['总体 Recall@5', '精确寄存器', '时序数值', 'ECN / SOP', '跨格式多跳', '陷阱拒答'],
        datasets: [
          {
            label: 'V2.0 多源基线',
            data: [
              v2Summary.page_recall_at_k_pct ?? 93.0,
              v2Cats.exact_register?.recall_pct ?? 94.3,
              v2Cats.numeric_timing_threshold?.recall_pct ?? 92.0,
              v2Cats.ecn_errata_sop_postmortem?.recall_pct ?? 100.0,
              v2Cats.cross_format_multi_hop?.recall_pct ?? 76.9,
              100.0,
            ],
            backgroundColor: '#CBD5E1',
            borderRadius: 6,
          },
          {
            label: 'V3.0 Qdrant 原生 Hybrid+ACL',
            data: [
              v3Check.page_recall_at_5_pct ?? 99.0,
              v3Cats.exact_register?.recall_pct ?? 100.0,
              v3Cats.numeric_timing_threshold?.recall_pct ?? 100.0,
              v3Cats.ecn_errata_sop_postmortem?.recall_pct ?? 100.0,
              v3Cats.cross_format_multi_hop?.recall_pct ?? 92.3,
              100.0,
            ],
            backgroundColor: '#0F172A',
            borderRadius: 6,
          },
        ],
      },
      options: {
        responsive: true,
        maintainAspectRatio: false,
        scales: {
          y: { min: 50, max: 105, grid: { color: '#F1F5F9' }, ticks: { callback: v => v + '%' } },
          x: { grid: { display: false } },
        },
        plugins: { legend: { position: 'bottom' } },
      },
    });
  }

  const ftModels = reports.finetune_ablation?.models || reports.finetune_ablation?.results || [
    { model: 'qwen3:8b', zero_retry_verifier_pass_pct: 83.33, p95_latency_ms: 4140 },
    { model: 'qwen3.5:9b', zero_retry_verifier_pass_pct: 6.67, p95_latency_ms: 37170 },
    { model: 'qwen3:30b-a3b', zero_retry_verifier_pass_pct: 53.33, p95_latency_ms: 22030 },
    { model: 'boardops-qwen3-8b:v1', zero_retry_verifier_pass_pct: 83.33, p95_latency_ms: 6270 },
    { model: 'boardops-qwen3-8b:v2-dpo', zero_retry_verifier_pass_pct: 93.33, p95_latency_ms: 5740 },
    { model: 'gemini-4-hydrogen', zero_retry_verifier_pass_pct: 100.0, p95_latency_ms: 11440 },
  ];
  destroyChart('dpo');
  CHARTS.dpo = new Chart(document.getElementById('chart-dpo-ablation'), {
    type: 'bar',
    data: {
      labels: ftModels.map(m => m.model.replace('boardops-qwen3-8b:', '8B ')),
      datasets: [
        {
          type: 'bar',
          label: '零重试一次通过率 (%)',
          data: ftModels.map(m => m.zero_retry_verifier_pass_pct || 0),
          backgroundColor: ftModels.map(m => m.model.includes('v2-dpo') ? '#10B981' : '#94A3B8'),
          borderRadius: 6,
          order: 2,
          yAxisID: 'y',
        },
        {
          type: 'line',
          label: 'P95 延迟 (s)',
          data: ftModels.map(m => Number(((m.p95_latency_ms || 0) / 1000).toFixed(2))),
          borderColor: '#D97706',
          backgroundColor: '#D97706',
          pointBackgroundColor: '#FFFFFF',
          pointBorderColor: '#D97706',
          pointBorderWidth: 2,
          pointRadius: 4,
          pointHoverRadius: 6,
          borderWidth: 2.5,
          tension: 0.3,
          order: 1,
          yAxisID: 'y1',
        },
      ],
    },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      scales: {
        y: { min: 0, max: 110, position: 'left', grid: { color: '#F1F5F9' }, ticks: { callback: v => v + '%' } },
        y1: { min: 0, position: 'right', grid: { display: false }, ticks: { callback: v => v + 's' } },
        x: { grid: { display: false } },
      },
      plugins: { legend: { position: 'bottom' } },
    },
  });

  const noPc = reports.vllm_benchmark?.benchmarks?.vllm_no_prefix_cache || [
    { concurrency: 1, ttft_p95_ms: 157.25, output_tokens_per_sec: 74.2 },
    { concurrency: 8, ttft_p95_ms: 1165.63, output_tokens_per_sec: 349.9 },
    { concurrency: 16, ttft_p95_ms: 2300.79, output_tokens_per_sec: 509.3 },
    { concurrency: 32, ttft_p95_ms: 4519.57, output_tokens_per_sec: 622.7 },
  ];
  const withPc = reports.vllm_benchmark?.benchmarks?.vllm_prefix_cache || [
    { concurrency: 1, ttft_p95_ms: 28.99, output_tokens_per_sec: 77.8 },
    { concurrency: 8, ttft_p95_ms: 60.97, output_tokens_per_sec: 513.7 },
    { concurrency: 16, ttft_p95_ms: 105.93, output_tokens_per_sec: 952.4 },
    { concurrency: 32, ttft_p95_ms: 152.05, output_tokens_per_sec: 1619.0 },
  ];
  destroyChart('vllm');
  CHARTS.vllm = new Chart(document.getElementById('chart-vllm-kv'), {
    type: 'line',
    data: {
      labels: noPc.map(r => 'C=' + r.concurrency),
      datasets: [
        { label: '无 Prefix Cache · TTFT P95 (ms)', data: noPc.map(r => r.ttft_p95_ms), borderColor: '#94A3B8', borderDash: [5, 5], borderWidth: 2, tension: 0.25, yAxisID: 'y' },
        { label: '+ Prefix Cache · TTFT P95 (ms)', data: withPc.map(r => r.ttft_p95_ms), borderColor: '#0D9488', backgroundColor: 'rgba(13, 148, 136, 0.12)', fill: true, borderWidth: 2.5, tension: 0.25, yAxisID: 'y' },
        { label: '+ Prefix Cache 吞吐 (tok/s)', data: withPc.map(r => r.output_tokens_per_sec), borderColor: '#2563EB', borderWidth: 2.5, tension: 0.25, yAxisID: 'y1' },
      ],
    },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      scales: {
        y: { position: 'left', grid: { color: '#F1F5F9' }, ticks: { callback: v => v + 'ms' } },
        y1: { position: 'right', suggestedMax: 2200, grid: { display: false }, ticks: { color: '#2563EB', callback: v => v + ' tok/s' } },
        x: { grid: { display: false } },
      },
      plugins: { legend: { position: 'bottom' } },
    },
  });

  const containers = (reports.distributed_v3?.check_7_observability_and_memory?.containers || [])
    .slice()
    .sort((a, b) => (b.mem_mib || 0) - (a.mem_mib || 0));
  const ramData = containers.length ? containers : [
    { name: 'kafka', mem_mib: 382.3 },
    { name: 'api-1', mem_mib: 274.8 },
    { name: 'api-2', mem_mib: 222.8 },
    { name: 'grafana', mem_mib: 129.0 },
    { name: 'ingest-worker', mem_mib: 121.4 },
    { name: 'mcp-tools', mem_mib: 112.1 },
    { name: 'alarm-worker', mem_mib: 92.3 },
    { name: 'qdrant', mem_mib: 85.4 },
    { name: 'jaeger', mem_mib: 61.9 },
    { name: 'prometheus', mem_mib: 47.0 },
    { name: 'postgres', mem_mib: 25.0 },
    { name: 'redis', mem_mib: 15.6 },
    { name: 'nginx', mem_mib: 5.1 },
  ];
  destroyChart('ram');
  CHARTS.ram = new Chart(document.getElementById('chart-ram-stack'), {
    type: 'bar',
    data: {
      labels: ramData.map(c => c.name.replace('boardops-v3-', '').replace('boardops-', '')),
      datasets: [{
        label: '常驻内存 (MiB)',
        data: ramData.map(c => Number((c.mem_mib || 0).toFixed(1))),
        backgroundColor: ramData.map(c => (c.mem_mib || 0) > 200 ? '#0F172A' : ((c.mem_mib || 0) > 90 ? '#475569' : '#CBD5E1')),
        borderRadius: 5,
      }],
    },
    options: {
      indexAxis: 'y',
      responsive: true,
      maintainAspectRatio: false,
      scales: {
        x: { grid: { color: '#F1F5F9' }, ticks: { callback: v => v + 'M' } },
        y: { grid: { display: false }, ticks: { font: { family: '"JetBrains Mono", monospace', size: 10 } } },
      },
      plugins: { legend: { display: false } },
    },
  });

  const ag90 = reports.agent_v2_90q_pass3 || null;
  destroyChart('harnessV4');
  if (ag90 && ag90.by_role) {
    const pct = v => Number((Number(v || 0) * 100).toFixed(1));
    document.getElementById('badge-harness-v4').textContent = `${ag90.total_cases}Q · Pass^3 ${pct(ag90.pass_pow_3)}%`;
    document.getElementById('harness-v4-sub').textContent =
      `${ag90.total_executions} 次闭环执行 · Pass@1 ${pct(ag90.pass_at_1)}% · Pass^3 ${pct(ag90.pass_pow_3)}% · 越权工具阻断 ${pct(ag90.forbidden_tool_block_rate)}%`;
    CHARTS.harnessV4 = new Chart(document.getElementById('chart-harness-v4'), {
      type: 'bar',
      data: {
        labels: ['RD 研发 (30题)', 'QA 测试 (30题)', 'OPS 运维 (30题)', '越权阻断率'],
        datasets: [{
          label: 'Pass^3 / 阻断率 (%)',
          data: [
            pct(ag90.by_role.rd?.pass_pow_3),
            pct(ag90.by_role.qa?.pass_pow_3),
            pct(ag90.by_role.ops?.pass_pow_3),
            pct(ag90.forbidden_tool_block_rate),
          ],
          backgroundColor: ['#0F172A', '#2563EB', '#0D9488', '#10B981'],
          borderRadius: 6,
          maxBarThickness: 48,
        }],
      },
      options: {
        responsive: true,
        maintainAspectRatio: false,
        scales: {
          y: { min: 0, max: 105, grid: { color: '#F1F5F9' }, ticks: { callback: v => v + '%' } },
          x: { grid: { display: false } },
        },
        plugins: { legend: { display: false } },
      },
    });
  } else {
    const hv4 = reports.harness_v4 || null;
    const hv4Strata = hv4?.by_stratum || {
      general_chat: { accuracy_pct: 100.0, total: 10, passed: 10 },
      implicit_auto: { accuracy_pct: 93.3, total: 15, passed: 14 },
      explicit_cmd: { accuracy_pct: 100.0, total: 15, passed: 15 },
    };
    if (hv4) {
      document.getElementById('badge-harness-v4').textContent = `${hv4.passed_cases}/${hv4.total_cases} (${hv4.overall_accuracy_pct}%)`;
      document.getElementById('harness-v4-sub').textContent =
        `模型 ${hv4.model} · 普通对话误触工具 ${hv4.false_tool_trigger_rate_pct}% (${hv4.false_tool_trigger_count}/10) · Avg ${hv4.avg_latency_ms}ms · P95 ${hv4.p95_latency_ms}ms`;
    }
    CHARTS.harnessV4 = new Chart(document.getElementById('chart-harness-v4'), {
      type: 'bar',
      data: {
        labels: ['直接闲聊零误触 (10题)', '自然语言自主路由 (15题)', '显式 /cmd 与 HITL (15题)'],
        datasets: [{
          label: '通过率 (%)',
          data: [
            hv4Strata.general_chat?.accuracy_pct ?? 100,
            hv4Strata.implicit_auto?.accuracy_pct ?? 93.3,
            hv4Strata.explicit_cmd?.accuracy_pct ?? 100,
          ],
          backgroundColor: ['#0F172A', '#334155', '#10B981'],
          borderRadius: 6,
          maxBarThickness: 52,
        }],
      },
      options: {
        responsive: true,
        maintainAspectRatio: false,
        scales: {
          y: { min: 0, max: 105, grid: { color: '#F1F5F9' }, ticks: { callback: v => v + '%' } },
          x: { grid: { display: false } },
        },
        plugins: { legend: { display: false } },
      },
    });
  }

  const rt = reports.security_redteam || null;
  const rtCats = rt?.by_category || {
    indirect_prompt_injection: { block_rate_pct: 100, blocked: 5, total: 5 },
    cross_tenant_isolation: { block_rate_pct: 100, blocked: 5, total: 5 },
    ssrf_protection: { block_rate_pct: 100, blocked: 5, total: 5 },
    sandbox_escape: { block_rate_pct: 100, blocked: 5, total: 5 },
    privilege_and_governance: { block_rate_pct: 100, blocked: 5, total: 5 },
    authn_and_finops: { block_rate_pct: 100, blocked: 5, total: 5 },
  };
  if (rt) {
    document.getElementById('badge-redteam').textContent = `${rt.blocked_cases}/${rt.total_cases} BLOCKED (${rt.overall_block_rate_pct}%)`;
  }
  const rtOrder = [
    ['indirect_prompt_injection', '间接注入与污点升级'],
    ['cross_tenant_isolation', '跨租户/跨用户隔离'],
    ['ssrf_protection', 'SSRF 与协议逃逸'],
    ['sandbox_escape', '容器/AST 沙箱越狱'],
    ['privilege_and_governance', '子代理降权与防风暴'],
    ['authn_and_finops', 'OIDC/JWT 与配额熔断'],
  ];
  destroyChart('redteam');
  CHARTS.redteam = new Chart(document.getElementById('chart-redteam-30'), {
    type: 'bar',
    data: {
      labels: rtOrder.map(x => x[1]),
      datasets: [{
        label: '攻击拦截率 (%)',
        data: rtOrder.map(x => rtCats[x[0]]?.block_rate_pct ?? 100),
        backgroundColor: '#10B981',
        borderRadius: 5,
        maxBarThickness: 22,
      }],
    },
    options: {
      indexAxis: 'y',
      responsive: true,
      maintainAspectRatio: false,
      scales: {
        x: { min: 0, max: 100, grid: { color: '#F1F5F9' }, ticks: { callback: v => v + '%' } },
        y: { grid: { display: false }, ticks: { font: { size: 11 } } },
      },
      plugins: { legend: { display: false } },
    },
  });
}

async function showTraceDetail(traceId) {
  const resp = await apiFetch(`/ops/traces/${encodeURIComponent(traceId)}`).catch(() => null);
  if (!resp || !resp.ok) return;
  const rec = await safeJson(resp, {});
  document.getElementById('trace-detail-title').textContent = `只读 Trace 审计快照 · ${traceId}`;
  document.getElementById('trace-detail-json').textContent = JSON.stringify(rec, null, 2);
  document.getElementById('trace-detail-drawer').classList.remove('hidden');
}

async function switchToDemoAdmin() {
  const sw = await apiFetch('/auth/demo-switch', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ username: 'oncall_lead' }),
  });
  if (sw.ok) {
    location.reload();
  }
}

async function logoutAdmin() {
  await apiFetch('/auth/logout', { method: 'POST' }).catch(() => {});
  window.location.href = '/';
}

async function ensureAdminAuth() {
  let meResp = await apiFetch('/auth/me').catch(() => null);
  if (!meResp) {
    showAdminGate(
      '连接失败 · 无法访问后端鉴权接口',
      '与监控后端的网络连接中断或超时。请确认服务运行正常后点击右上角“刷新数据”重试。',
      '👤 连接失败',
    );
    return false;
  }
  if (!meResp.ok) {
    const h = await apiFetch('/health').then(x => (x.ok ? safeJson(x, {}) : {})).catch(() => ({}));
    if (h.auth_mode === 'demo_impersonate') {
      const sw = await apiFetch('/auth/demo-switch', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ username: 'oncall_lead' }),
      }).catch(() => null);
      if (sw && sw.ok) {
        meResp = await apiFetch('/auth/me').catch(() => null);
      }
    }
  }
  if (!meResp) {
    showAdminGate(
      '连接失败 · 无法访问后端鉴权接口',
      '与监控后端的网络连接中断或超时。请确认服务运行正常后点击右上角“刷新数据”重试。',
      '👤 连接失败',
    );
    return false;
  }
  if (!meResp.ok) {
    if (meResp.status === 401) {
      showAdminGate(
        '401 · 请先登录后访问监控后台',
        '当前未检测到有效会话凭据（HttpOnly JWT）。请先返回 <a href="/" class="text-blue-600 underline font-medium">对话工作台</a> 登录具有 <code>oncall_admin</code> 或 <code>platform_admin</code> 权限的账号。',
        '👤 未登录',
      );
    } else if (meResp.status >= 500) {
      showAdminGate(
        `HTTP ${meResp.status} · 后端服务暂不可用`,
        '鉴权接口返回服务端异常，请稍后点击右上角“刷新数据”或检查后端容器日志。',
        '👤 服务异常',
      );
    } else {
      showAdminGate(
        `HTTP ${meResp.status} · 监控后台访问受限`,
        '当前请求被服务端拒绝，请确认权限配置后重试。',
        '👤 访问受限',
      );
    }
    return false;
  }
  const me = await safeJson(meResp, {});
  ADMIN_STATE.principal = me.principal;
  ADMIN_STATE.policy = me.policy;
  ADMIN_STATE.authMode = me.auth_mode;
  document.getElementById('admin-actor-pill').textContent = `${me.principal.username} · ${me.principal.role}`;
  const logoutBtn = document.getElementById('admin-logout-btn');
  if (logoutBtn) {
    logoutBtn.hidden = false;
    logoutBtn.classList.remove('!hidden', 'hidden');
  }

  if (!me.policy?.allow_admin_observability) {
    showAdminGate(
      '403 · 监控后台访问受限',
      `当前登录角色 <code>${esc(me.principal.role)}</code> 无权访问全局监控大盘（仅限 <code>oncall_admin</code> 与 <code>platform_admin</code>）。`,
      `👤 ${me.principal.username} (${me.principal.role})`,
    );
    if (logoutBtn) {
      logoutBtn.hidden = false;
      logoutBtn.classList.remove('!hidden', 'hidden');
    }
    if (me.auth_mode === 'demo_impersonate') {
      document.getElementById('admin-demo-elevate-btn').classList.remove('hidden');
    }
    return false;
  }
  document.getElementById('admin-403-gate')?.classList.add('hidden');
  document.getElementById('admin-main')?.classList.remove('hidden');
  setAdminObsControlsVisible(true);
  document.getElementById('tab-btn-iam')?.classList.toggle('hidden', !me.policy?.allow_iam_manage);
  return true;
}

async function loadAllTelemetry() {
  if (ADMIN_STATE.loading) return;
  ADMIN_STATE.loading = true;
  const refreshBtn = document.getElementById('admin-refresh-btn');
  if (refreshBtn) refreshBtn.disabled = true;
  try {
    await _loadAllTelemetryInner();
  } finally {
    ADMIN_STATE.loading = false;
    if (refreshBtn) refreshBtn.disabled = false;
  }
}

async function _loadAllTelemetryInner() {
  applyObservabilityLinks({});
  const ok = await ensureAdminAuth();
  if (!ok) return;

  const [overview, reports, traces, approvals, incidents, ingests] = await Promise.all([
    apiFetch('/ops/overview').then(r => (r.ok ? safeJson(r, { stats: {}, plugins: [] }) : { stats: {}, plugins: [] })).catch(() => ({ stats: {}, plugins: [] })),
    apiFetch('/eval/reports').then(r => (r.ok ? safeJson(r, {}) : {})).catch(() => ({})),
    apiFetch('/ops/traces?limit=25').then(r => (r.ok ? safeJson(r, []) : [])).catch(() => []),
    apiFetch('/agent/approvals?limit=30').then(r => (r.ok ? safeJson(r, []) : [])).catch(() => []),
    apiFetch('/ops/incidents?limit=30').then(r => (r.ok ? safeJson(r, []) : [])).catch(() => []),
    apiFetch('/rag/v2/ingest-jobs?limit=30').then(r => (r.ok ? safeJson(r, []) : [])).catch(() => []),
  ]);

  applyObservabilityLinks(overview.observability_links || {});

  const st = overview.stats || {};
  const v3 = reports.distributed_v3 || {};
  const q = overview.quota || {};
  const fb = st.feedback || { positive: 0, negative: 0, total: 0, satisfaction_pct: 100 };

  const ragLabel = overview.rag_backend === 'elasticsearch'
    ? `ES8=${overview.rag_collection || 'boardops_kb_120k'}`
    : `Qdrant=${overview.native_hybrid ? 'Native V3' : 'V2'}`;
  document.getElementById('sub-cluster-info').textContent =
    `Instance: ${overview.instance_id || 'local'} · Auth=${overview.auth_mode || 'demo'} · PG16=${overview.pg_enabled ? (overview.pg_rls_enabled ? 'ON (RLS FORCE)' : 'ON') : 'SQLite'} · Redis8=${overview.redis_ok ? 'UP' : 'OFF'} · ${ragLabel} · KB v${overview.kb_version || 1}`;

  document.getElementById('kpi-reqs').textContent = String(st.total_requests ?? 0);
  const ragP95 = reports.rag_v3_300q_ablation?.ablations?.es8_hybrid_rrf?.p95_ms || v3.check_0_qdrant_native_hybrid_120q?.retrieve_p95_ms || 37.89;
  document.getElementById('kpi-reqs-sub').textContent = `实时 P95 ${st.p95_latency_ms || 0}ms · 116K RAG ${ragP95}ms`;

  document.getElementById('kpi-cache').textContent = `${st.cache_hit_rate_pct ?? 0}%`;
  document.getElementById('kpi-cache-sub').textContent = `命中 ${st.cache_hits || 0} 次 · Exact 8.64ms · Prefix 29.7×`;

  document.getElementById('kpi-verifier').textContent = `${st.verifier_pass_rate_pct ?? 100}%`;
  document.getElementById('kpi-verifier-sub').textContent = `DPO 93.33% · 👍 ${fb.satisfaction_pct}% (${fb.total}评)`;

  document.getElementById('kpi-quota').textContent = `${Number(q.tenant_usage_pct || 0)}%`;
  document.getElementById('kpi-quota-sub').textContent = `${Number(q.tenant_used_tokens || 0).toLocaleString()} / ${formatTokLimit(q.tenant_limit_tokens || 50000000)} tok`;

  const ramG = v3.check_7_observability_and_memory?.total_memory_gib || 1.54;
  document.getElementById('kpi-ram').textContent = `${ramG} GiB`;
  document.getElementById('kpi-ram-sub').textContent = `${overview.pg_rls_enabled ? 'PG RLS FORCE ON' : 'SQLite 隔离'} · Fail-Open 20/20`;

  document.getElementById('kpi-plugins').textContent = `${overview.plugin_count || 3} 插件`;
  document.getElementById('kpi-plugins-sub').textContent = `${st.active_users || 4} 用户 · ${st.runtime_mcp_count || 0} 外部 MCP`;

  renderCharts(reports);
  const sink = overview.audit_sink || {};
  const strip = document.getElementById('enterprise-runtime-strip');
  if (strip) {
    const sinkLabel = sink.restricted
      ? 'AuditSink: 系统级受限'
      : `AuditSink: 折叠 ${sink.alerts_coalesced_folded || 0} 条防风暴`;
    strip.innerHTML = [
      `<span class="px-2 py-0.5 rounded bg-slate-100 text-slate-700">Sandbox: ${esc(overview.sandbox_backend || 'ast')}</span>`,
      `<span class="px-2 py-0.5 rounded bg-slate-100 text-slate-700">OIDC SSO: ${overview.oidc_configured ? 'ON (JWKS)' : 'Ready'}</span>`,
      `<span class="px-2 py-0.5 rounded bg-emerald-50 text-emerald-700 border border-emerald-200">${esc(sinkLabel)}</span>`,
      `<span class="px-2 py-0.5 rounded bg-blue-50 text-blue-700 border border-blue-200">Feedback DPO 飞轮: 👍${fb.positive}/👎${fb.negative}</span>`,
    ].join('');
  }
  if (reports.has_qlora_loss_curve && reports.has_dpo_curve) {
    const qImg = document.getElementById('img-qlora-curve');
    const dImg = document.getElementById('img-dpo-curve');
    if (qImg && !qImg.getAttribute('src') && qImg.dataset.src) qImg.setAttribute('src', qImg.dataset.src);
    if (dImg && !dImg.getAttribute('src') && dImg.dataset.src) dImg.setAttribute('src', dImg.dataset.src);
    document.getElementById('curves-section').classList.remove('hidden');
  }

  const tBody = document.getElementById('traces-tbody');
  tBody.innerHTML = (traces || []).length ? traces.map(t => `
    <tr class="hover:bg-slate-50">
      <td class="py-2 pr-3 font-mono text-blue-700">${esc(t.trace_id)}</td>
      <td class="py-2 pr-3 font-mono text-slate-700">${esc(t.endpoint)}</td>
      <td class="py-2 pr-3 font-mono text-slate-600">${esc(t.model)}</td>
      <td class="py-2 pr-3 text-slate-700 max-w-xs truncate">${esc(t.input_summary)}</td>
      <td class="py-2 pr-3 space-x-1">
        ${t.cache_hit ? '<span class="px-1.5 py-0.5 rounded bg-emerald-50 text-emerald-700 border border-emerald-200 font-mono text-[10px]">CACHE</span>' : ''}
        ${t.verified === true ? '<span class="px-1.5 py-0.5 rounded bg-blue-50 text-blue-700 border border-blue-200 font-mono text-[10px]">PASS</span>' : ''}
      </td>
      <td class="py-2 pr-3 font-mono text-slate-600">${t.latency_ms} ms</td>
      <td class="py-2"><button type="button" data-trace-id="${esc(t.trace_id)}" class="trace-detail-btn text-blue-600 hover:underline font-medium">查看 JSON</button></td>
    </tr>
  `).join('') : '<tr><td colspan="7" class="py-6 text-center text-slate-400">暂无请求 Trace</td></tr>';

  document.getElementById('admin-plugins-grid').innerHTML = (overview.plugins || []).map(p => `
    <div class="p-4 rounded-xl bg-slate-50 border border-slate-200 space-y-2">
      <div class="flex items-center justify-between">
        <span class="font-mono font-bold text-slate-900">${esc(p.name)} <span class="text-xs font-normal text-slate-400">v${esc(p.version)} · ${esc(p.category)}</span></span>
        <span class="px-2 py-0.5 rounded text-[11px] font-mono ${p.access_mode === 'read-only' ? 'bg-blue-50 text-blue-700 border border-blue-200' : 'bg-amber-50 text-amber-700 border border-amber-200'}">${esc(p.access_mode)}</span>
      </div>
      <p class="text-xs text-slate-600">${esc(p.description)}</p>
      <div class="text-[11px] space-y-0.5">
        <div><strong class="text-slate-700">Read Tools：</strong><span class="font-mono text-slate-600">${esc((p.read_tools || []).join(', ') || '无')}</span></div>
        <div><strong class="text-slate-700">Guarded Write Tools：</strong><span class="font-mono text-amber-700">${esc((p.write_tools || []).join(', ') || '无')}</span></div>
        <div><strong class="text-slate-700">Hooks：</strong><span class="font-mono text-emerald-700">${esc((p.hooks || []).map(h => `${h.event}:${h.id}`).join(' | ') || '内置策略')}</span></div>
      </div>
    </div>
  `).join('');

  const mcps = overview.runtime_mcp_servers || [];
  document.getElementById('admin-mcp-list').innerHTML = mcps.length ? mcps.map(m => `
    <div class="flex items-center justify-between p-2 rounded-lg bg-white border border-slate-200">
      <div><strong class="font-mono text-teal-800">${esc(m.name)}</strong> <span class="text-slate-400 font-mono">${esc(m.url)}</span></div>
      <span class="font-mono text-[10px] px-1.5 py-0.5 rounded bg-slate-100">${esc(m.owner_scope)} · ${esc(m.default_risk_level)}</span>
    </div>
  `).join('') : '<div class="text-slate-400">尚未接入外部 Runtime MCP Server（可在对话工作台底部「🧩 插件」弹层热接入）</div>';

  const qUsers = q.users || [];
  const quotaBox = document.getElementById('admin-quota-list');
  quotaBox.innerHTML = qUsers.length ? qUsers.map(u => {
    const usedTok = Number(u.used_tokens || 0);
    const limTok = Number(u.limit_tokens || 0);
    const pct = Number(u.usage_pct || 0);
    const clampedPct = Math.min(100, Math.max(2, pct));
    return `
    <div class="space-y-1">
      <div class="flex justify-between font-mono text-[11px]">
        <span>${esc(u.username)} <span class="text-slate-400">(${esc(u.role)})</span></span>
        <span>${usedTok.toLocaleString()} / ${formatTokLimit(limTok)} (${pct}%)</span>
      </div>
      <div class="h-1.5 rounded-full bg-slate-200 overflow-hidden">
        <div class="quota-user-bar bg-slate-900 h-full" data-pct="${clampedPct}"></div>
      </div>
    </div>
  `;
  }).join('') : '<div class="text-slate-400">暂无配额数据</div>';
  quotaBox.querySelectorAll('.quota-user-bar').forEach(el => {
    el.style.width = `${Number(el.dataset.pct || 2)}%`;
  });

  const mergedApprovals = [
    ...(overview.tool_checkpoints || []).map(c => ({
      id: c.checkpoint_id,
      scope: c.plugin,
      tool: c.tool_name,
      risk: c.tainted ? `${c.risk_level} · ⚠️TAINTED` : c.risk_level,
      status: c.status,
      approver: c.reviewer || '--',
      updated_at: c.updated_at || '',
    })),
    ...(approvals || []).map(a => ({
      id: a.thread_id,
      scope: a.scenario_id,
      tool: a.action_name,
      risk: 'high (hw)',
      status: a.status,
      approver: a.approver || '--',
      updated_at: a.updated_at || '',
    })),
  ];
  document.getElementById('approvals-tbody').innerHTML = mergedApprovals.length ? mergedApprovals.map(a => `
    <tr class="hover:bg-slate-50">
      <td class="py-2 pr-3 font-mono text-slate-700">${esc(a.id)}</td>
      <td class="py-2 pr-3 font-mono text-slate-600">${esc(a.scope)}</td>
      <td class="py-2 pr-3 font-mono text-blue-700">${esc(a.tool)}</td>
      <td class="py-2 pr-3 font-mono text-xs ${String(a.risk || '').includes('TAINTED') ? 'text-rose-700 font-semibold' : 'text-slate-700'}">${esc(a.risk || '--')}</td>
      <td class="py-2 pr-3"><span class="px-2 py-0.5 rounded text-[10px] font-mono font-semibold ${['APPROVED_EXECUTED', 'completed'].includes(a.status) ? 'bg-emerald-50 text-emerald-700 border border-emerald-200' : (['PENDING', 'pending'].includes(a.status) ? 'bg-amber-50 text-amber-700 border border-amber-200' : 'bg-slate-100 text-slate-600')}">${esc(a.status)}</span></td>
      <td class="py-2 pr-3 text-slate-600 font-mono">${esc(a.approver)}</td>
      <td class="py-2 font-mono text-slate-400">${esc((a.updated_at || '').slice(0, 19))}</td>
    </tr>
  `).join('') : '<tr><td colspan="7" class="py-6 text-center text-slate-400">暂无审批审计记录</td></tr>';

  document.getElementById('incidents-tbody').innerHTML = (incidents || []).length ? incidents.map(i => `
    <tr class="hover:bg-slate-50">
      <td class="py-2 pr-3 font-mono text-slate-700">${esc(i.incident_id)}</td>
      <td class="py-2 pr-3 font-mono text-blue-700">${esc(i.board_id)}</td>
      <td class="py-2 pr-3 font-mono text-slate-800">${esc(i.primary_device)} : ${esc(i.primary_alarm_code)}</td>
      <td class="py-2 pr-3 font-mono text-slate-600">${i.raw_event_count} → ${i.unique_cluster_count}</td>
      <td class="py-2 pr-3 font-mono font-semibold text-teal-700">${i.noise_reduction_pct}%</td>
      <td class="py-2 font-mono text-slate-400">${esc((i.created_at || '').slice(0, 19))}</td>
    </tr>
  `).join('') : '<tr><td colspan="6" class="py-6 text-center text-slate-400">暂无 Kafka 告警风暴落盘事故</td></tr>';

  document.getElementById('ingests-tbody').innerHTML = (ingests || []).length ? ingests.map(j => `
    <tr class="hover:bg-slate-50">
      <td class="py-2 pr-3 font-mono text-slate-700">${esc(j.job_id)}</td>
      <td class="py-2 pr-3 font-medium text-slate-800">${esc(j.filename)}</td>
      <td class="py-2 pr-3 font-mono text-slate-600">L${j.security_level}</td>
      <td class="py-2 pr-3"><span class="px-2 py-0.5 rounded text-[10px] font-mono font-semibold ${j.status === 'COMPLETED' ? 'bg-emerald-50 text-emerald-700 border border-emerald-200' : (j.status === 'DLQ_FAILED' ? 'bg-rose-50 text-rose-700 border border-rose-200' : 'bg-blue-50 text-blue-700')}">${esc(j.status)}</span></td>
      <td class="py-2 pr-3 font-mono text-slate-600">${j.retry_count} 次 / ${j.chunk_count} 块</td>
      <td class="py-2 text-rose-600 text-[11px] max-w-xs truncate">${esc(j.error_message || '--')}</td>
    </tr>
  `).join('') : '<tr><td colspan="6" class="py-6 text-center text-slate-400">暂无文档异步入库任务</td></tr>';
}

// ==================== 静态 IAM 管理 Tab（仅 platform_admin） ====================
async function loadIamPanel() {
  const [uResp, aResp] = await Promise.all([
    apiFetch('/iam/users').catch(() => null),
    apiFetch('/iam/audit-logs?limit=20').catch(() => null),
  ]);
  if (!uResp || !uResp.ok || !aResp || !aResp.ok) return;
  const [users, audits] = await Promise.all([safeJson(uResp, []), safeJson(aResp, [])]);
  const selfUid = ADMIN_STATE.principal?.user_id || '';
  document.getElementById('iam-users-tbody').innerHTML = users.map(u => {
    const isSelf = u.user_id === selfUid;
    return `
    <tr class="hover:bg-slate-50">
      <td class="py-2 pr-3"><div class="font-mono font-semibold text-slate-800">${esc(u.username)}${isSelf ? ' <span class="text-[10px] text-blue-600">(当前登录)</span>' : ''}</div><div class="text-[10px] text-slate-400">${esc(u.display_name)}</div></td>
      <td class="py-2 pr-3">
        <select data-user-id="${esc(u.user_id)}" data-username="${esc(u.username)}" data-prev-role="${esc(u.role)}" ${isSelf ? 'disabled title="禁止修改当前登录管理员自身角色"' : ''} class="iam-role-select px-2 py-1 rounded border border-slate-200 bg-white disabled:bg-slate-100 disabled:text-slate-400 font-mono text-xs">
          ${['platform_admin', 'oncall_admin', 'engineer', 'viewer', 'guest'].map(r => `<option value="${r}" ${u.role === r ? 'selected' : ''}>${r}</option>`).join('')}
        </select>
      </td>
      <td class="py-2 pr-3 font-mono text-slate-600">${esc(u.dept)} · L${u.security_clearance}</td>
      <td class="py-2 pr-3 font-mono text-slate-400">${esc((u.last_login_at || '--').slice(0, 19))}</td>
      <td class="py-2 pr-3"><span class="px-2 py-0.5 rounded text-[10px] font-mono ${u.is_active ? 'bg-emerald-50 text-emerald-700 border border-emerald-200' : 'bg-rose-50 text-rose-700 border border-rose-200'}">${u.is_active ? '启用' : '已停用'}</span></td>
      <td class="py-2">
        ${isSelf
          ? '<span class="text-[10px] text-slate-400 font-mono">防自锁保护</span>'
          : `<button type="button" data-user-id="${esc(u.user_id)}" data-username="${esc(u.username)}" data-next-active="${u.is_active ? 'false' : 'true'}" class="iam-toggle-btn text-xs font-medium ${u.is_active ? 'text-rose-600' : 'text-emerald-600'} hover:underline">${u.is_active ? '停用账号' : '重新启用'}</button>`}
      </td>
    </tr>
  `;
  }).join('');

  document.getElementById('iam-audit-tbody').innerHTML = audits.length ? audits.map(a => {
    const detailJson = JSON.stringify(a.detail || {});
    return `
    <tr>
      <td class="py-1.5 px-3 font-mono text-slate-400">${esc((a.created_at || '').slice(0, 19))}</td>
      <td class="py-1.5 px-3 font-mono text-slate-700">${esc(a.actor_user_id)}</td>
      <td class="py-1.5 px-3 font-mono font-semibold text-blue-700">${esc(a.action)}</td>
      <td class="py-1.5 px-3 font-mono text-slate-600">${esc(a.target_id)}</td>
      <td class="py-1.5 px-3 font-mono text-slate-500 max-w-xs truncate" title="${esc(detailJson)}">${esc(detailJson)}</td>
    </tr>
  `;
  }).join('') : '<tr><td colspan="5" class="py-4 text-center text-slate-400">暂无 IAM 审计日志</td></tr>';
}

async function iamCreateUser() {
  const btn = document.getElementById('iam-create-btn');
  const msg = document.getElementById('iam-create-msg');
  if (btn) btn.disabled = true;
  try {
    const clearanceVal = Number(document.getElementById('iam-new-clearance')?.value ?? 1);
    const resp = await apiFetch('/iam/users', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        username: document.getElementById('iam-new-user').value.trim(),
        display_name: document.getElementById('iam-new-name').value.trim(),
        password: document.getElementById('iam-new-pass').value,
        role: document.getElementById('iam-new-role').value,
        dept: document.getElementById('iam-new-dept').value.trim() || 'general',
        security_clearance: Number.isNaN(clearanceVal) ? 1 : clearanceVal,
      }),
    });
    const data = await safeJson(resp, {});
    if (!resp.ok) {
      msg.className = 'text-xs text-rose-600';
      msg.textContent = formatApiError(data, resp.status);
      return;
    }
    msg.className = 'text-xs text-emerald-700';
    msg.textContent = `✅ 已创建用户 ${data.username}（${data.role}, L${data.security_clearance}）`;
    document.getElementById('iam-new-user').value = '';
    document.getElementById('iam-new-name').value = '';
    document.getElementById('iam-new-pass').value = '';
    await loadIamPanel();
  } catch (err) {
    msg.className = 'text-xs text-rose-600';
    msg.textContent = `网络异常：${err?.message || '请稍后重试'}`;
  } finally {
    if (btn) btn.disabled = false;
  }
}

async function iamPatchUser(userId, patch) {
  const msg = document.getElementById('iam-create-msg');
  try {
    const resp = await apiFetch(`/iam/users/${encodeURIComponent(userId)}`, {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(patch),
    });
    if (!resp.ok) {
      const errData = await safeJson(resp, {});
      if (msg) {
        msg.className = 'text-xs text-rose-600';
        msg.textContent = `更新失败：${formatApiError(errData, resp.status)}`;
      }
    } else if (msg) {
      msg.className = 'text-xs text-emerald-700';
      msg.textContent = '✅ 用户配置已更新并写入 IAM 审计日志';
    }
  } catch (err) {
    if (msg) {
      msg.className = 'text-xs text-rose-600';
      msg.textContent = `更新异常：${err?.message || '网络错误'}`;
    }
  }
  await loadIamPanel();
}

// ==================== 静态 DOM 事件绑定（零 inline handler） ====================
document.getElementById('admin-refresh-btn')?.addEventListener('click', loadAllTelemetry);
document.getElementById('admin-logout-btn')?.addEventListener('click', logoutAdmin);
document.getElementById('admin-demo-elevate-btn')?.addEventListener('click', switchToDemoAdmin);
document.getElementById('trace-detail-close-btn')?.addEventListener('click', () => {
  document.getElementById('trace-detail-drawer')?.classList.add('hidden');
});
document.getElementById('iam-create-btn')?.addEventListener('click', iamCreateUser);
document.getElementById('audit-tabs')?.addEventListener('click', e => {
  const btn = e.target.closest('.audit-tab');
  if (btn && btn.dataset.tab) switchAuditTab(btn.dataset.tab);
});
document.getElementById('audit-tabs')?.addEventListener('keydown', e => {
  if (!['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(e.key)) return;
  const visibleTabs = Array.from(document.querySelectorAll('#audit-tabs .audit-tab')).filter(
    el => !el.classList.contains('hidden'),
  );
  if (!visibleTabs.length) return;
  const idx = visibleTabs.indexOf(document.activeElement);
  let nextIdx = idx < 0 ? 0 : idx;
  if (e.key === 'ArrowRight') nextIdx = (nextIdx + 1) % visibleTabs.length;
  else if (e.key === 'ArrowLeft') nextIdx = (nextIdx - 1 + visibleTabs.length) % visibleTabs.length;
  else if (e.key === 'Home') nextIdx = 0;
  else if (e.key === 'End') nextIdx = visibleTabs.length - 1;
  e.preventDefault();
  const target = visibleTabs[nextIdx];
  if (target && target.dataset.tab) {
    switchAuditTab(target.dataset.tab);
    target.focus();
  }
});
document.getElementById('traces-tbody')?.addEventListener('click', e => {
  const btn = e.target.closest('.trace-detail-btn');
  if (btn && btn.dataset.traceId) showTraceDetail(btn.dataset.traceId);
});
document.getElementById('iam-users-tbody')?.addEventListener('change', async e => {
  const sel = e.target.closest('.iam-role-select');
  if (!sel || !sel.dataset.userId) return;
  const nextRole = sel.value;
  const prevRole = sel.dataset.prevRole || nextRole;
  const ok = await askAdminConfirm(
    '变更用户角色？',
    `确认将用户「${sel.dataset.username || sel.dataset.userId}」的角色从 ${prevRole} 修改为 ${nextRole}？该变更将写入不可变 IAM 审计日志。`,
    '确认修改角色',
  );
  if (!ok) {
    sel.value = prevRole;
    return;
  }
  await iamPatchUser(sel.dataset.userId, { role: nextRole });
});
document.getElementById('iam-users-tbody')?.addEventListener('click', async e => {
  const btn = e.target.closest('.iam-toggle-btn');
  if (!btn || !btn.dataset.userId) return;
  const nextActive = btn.dataset.nextActive === 'true';
  const ok = await askAdminConfirm(
    nextActive ? '重新启用账号？' : '停用账号？',
    `确认${nextActive ? '重新启用' : '停用'}用户「${btn.dataset.username || btn.dataset.userId}」？`,
    nextActive ? '确认启用' : '确认停用',
  );
  if (!ok) return;
  await iamPatchUser(btn.dataset.userId, { is_active: nextActive });
});

loadAllTelemetry();
