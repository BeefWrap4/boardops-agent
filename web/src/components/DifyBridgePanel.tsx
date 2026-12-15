import { useCallback, useEffect, useId, useState } from 'react';
import { ApiError, boardopsApi } from '../api/client';
import type {
  DifyKnowledgeBasesPayload,
  DifyRetrievalRecord,
  DifyWorkflowDslPayload,
} from '../types/api';

export function DifyBridgePanel() {
  const kbSelectId = useId();
  const queryId = useId();
  const topKId = useId();
  const thresholdId = useId();
  const docTypeId = useId();

  const [kbPayload, setKbPayload] = useState<DifyKnowledgeBasesPayload | null>(null);
  const [dslPayload, setDslPayload] = useState<DifyWorkflowDslPayload | null>(null);
  const [openApiJson, setOpenApiJson] = useState<string>('');
  const [showSchema, setShowSchema] = useState<'dsl' | 'openapi'>('dsl');

  const [knowledgeId, setKnowledgeId] = useState('boardops-all');
  const [query, setQuery] = useState('INA228 DIAG_ALRT 0x0B register');
  const [topK, setTopK] = useState(5);
  const [scoreThreshold, setScoreThreshold] = useState(0.2);
  const [docType, setDocType] = useState('');

  const [running, setRunning] = useState(false);
  const [records, setRecords] = useState<DifyRetrievalRecord[]>([]);
  const [lastMeta, setLastMeta] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  const loadBridgeMetadata = useCallback(async () => {
    setError(null);
    try {
      const [kbRes, dslRes, oaRes] = await Promise.all([
        boardopsApi.getDifyKnowledgeBases(),
        boardopsApi.getDifyWorkflowDsl(),
        boardopsApi.getDifyOpenApi(),
      ]);
      setKbPayload(kbRes);
      setDslPayload(dslRes);
      setOpenApiJson(JSON.stringify(oaRes, null, 2));
    } catch (err) {
      setError(err instanceof Error ? err.message : '加载 Dify 桥接元数据失败');
    }
  }, []);

  useEffect(() => {
    void loadBridgeMetadata();
  }, [loadBridgeMetadata]);

  const handleRunRetrieval = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!query.trim()) {
      return;
    }
    setRunning(true);
    setError(null);
    const t0 = performance.now();
    try {
      const res = await boardopsApi.testDifyRetrieval({
        knowledge_id: knowledgeId,
        query: query.trim(),
        top_k: topK,
        score_threshold: scoreThreshold,
        doc_type: docType || undefined,
      });
      const elapsed = Math.round(performance.now() - t0);
      setRecords(res.records || []);
      setLastMeta(
        `HTTP 200 · 返回 ${res.records.length} 条 ACL 受控记录 · 耗时 ${elapsed} ms（endpoint=/integrations/dify/retrieval）`,
      );
    } catch (err) {
      if (err instanceof ApiError) {
        setError(
          `HTTP ${err.status}${err.errorCode ? ` (Dify error_code=${err.errorCode})` : ''}：${err.message}`,
        );
      } else {
        setError(err instanceof Error ? err.message : 'Dify 外部知识库检索失败');
      }
      setRecords([]);
    } finally {
      setRunning(false);
    }
  };

  const handleDownloadDsl = () => {
    if (!dslPayload?.yaml) {
      return;
    }
    const blob = new Blob([dslPayload.yaml], { type: 'text/yaml;charset=utf-8' });
    const url = URL.createObjectURL(blob);
    const link = document.createElement('a');
    link.href = url;
    link.download = dslPayload.filename || 'boardops_triage_chatflow.yml';
    link.click();
    URL.revokeObjectURL(url);
  };

  return (
    <div className="h-full overflow-y-auto scroll-thin p-5 space-y-6">
      <div className="flex flex-wrap items-start justify-between gap-3 pb-3 border-b border-line">
        <div className="space-y-1">
          <div className="flex items-center gap-2 flex-wrap">
            <h2 className="text-sm font-semibold text-ink">
              Dify 企业级双轨桥接联调台（ADR-11 · External Knowledge API + 只读 OpenAPI + Chatflow DSL）
            </h2>
            <span className="px-2 py-0.5 rounded bg-emerald-50 text-tealx border border-emerald-200 text-[10px] font-mono">
              FAIL-CLOSED ACL
            </span>
          </div>
          <p className="text-xs text-muted">
            低代码工作流通过标准 <code>POST /integrations/dify/retrieval</code> 复用 BoardOps 116K 检索与零越权 ACL，
            高危写操作在低代码层拦截并唯一收口至 BoardOps HITL 审批台。
          </p>
        </div>

        {kbPayload && (
          <div className="px-3 py-1.5 rounded-lg bg-slate-100 text-[11px] font-mono text-ink">
            当前调用视角: {kbPayload.caller.username} ({kbPayload.caller.role} · L
            {kbPayload.caller.security_clearance} · dept={kbPayload.caller.dept})
          </div>
        )}
      </div>

      {/* 1. 实时 Dify External Knowledge API 联调表单 */}
      <section className="rounded-xl border border-line bg-white p-4 shadow-xs space-y-4">
        <div className="flex items-center justify-between gap-2">
          <h3 className="text-xs font-semibold text-ink uppercase tracking-wide">
            1. 实时联调 Dify External Knowledge API（POST /integrations/dify/retrieval）
          </h3>
          <span className="text-[11px] font-mono text-muted">错误码契约: 1001 / 1002 / 2001</span>
        </div>

        <form onSubmit={handleRunRetrieval} className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-12 gap-3 items-end">
          <div className="lg:col-span-4">
            <label htmlFor={kbSelectId} className="block text-[11px] font-medium text-ink mb-1">
              External Knowledge ID
            </label>
            <select
              id={kbSelectId}
              value={knowledgeId}
              onChange={(e) => setKnowledgeId(e.target.value)}
              className="w-full px-2.5 py-2 rounded-lg border border-line bg-slate-50 text-xs font-mono text-ink"
            >
              {(kbPayload?.knowledge_bases || []).map((kb) => (
                <option key={kb.knowledge_id} value={kb.knowledge_id}>
                  {kb.knowledge_id}
                </option>
              ))}
            </select>
          </div>

          <div className="sm:col-span-2 lg:col-span-8">
            <label htmlFor={queryId} className="block text-[11px] font-medium text-ink mb-1">
              检索 Query
            </label>
            <input
              id={queryId}
              type="text"
              required
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              className="w-full px-3 py-2 rounded-lg border border-line bg-white text-xs text-ink"
            />
          </div>

          <div className="lg:col-span-2">
            <label htmlFor={topKId} className="block text-[11px] font-medium text-ink mb-1">
              top_k
            </label>
            <input
              id={topKId}
              type="number"
              min={1}
              max={20}
              value={topK}
              onChange={(e) => setTopK(Number(e.target.value) || 5)}
              className="w-full px-2.5 py-2 rounded-lg border border-line bg-white text-xs font-mono text-ink"
            />
          </div>

          <div className="lg:col-span-2">
            <label htmlFor={thresholdId} className="block text-[11px] font-medium text-ink mb-1">
              score_threshold
            </label>
            <input
              id={thresholdId}
              type="number"
              min={0}
              max={1}
              step={0.05}
              value={scoreThreshold}
              onChange={(e) => setScoreThreshold(Number(e.target.value) || 0)}
              className="w-full px-2.5 py-2 rounded-lg border border-line bg-white text-xs font-mono text-ink"
            />
          </div>

          <div className="lg:col-span-5">
            <label htmlFor={docTypeId} className="block text-[11px] font-medium text-ink mb-1">
              metadata doc_type (可选)
            </label>
            <input
              id={docTypeId}
              type="text"
              placeholder="如 datasheet_pdf"
              value={docType}
              onChange={(e) => setDocType(e.target.value)}
              className="w-full px-2.5 py-2 rounded-lg border border-line bg-white text-xs font-mono text-ink"
            />
          </div>

          <div className="lg:col-span-3">
            <button
              type="submit"
              disabled={running}
              className="w-full py-2 px-4 rounded-lg bg-cobalt hover:bg-blue-700 disabled:opacity-50 text-white text-xs font-semibold whitespace-nowrap"
            >
              {running ? '检索中…' : '执行 ACL 检索'}
            </button>
          </div>
        </form>

        {lastMeta && (
          <p aria-live="polite" className="text-xs font-mono text-tealx bg-emerald-50 border border-emerald-200 rounded-lg px-3 py-2">
            {lastMeta}
          </p>
        )}
        {error && (
          <p role="alert" className="text-xs text-rose-800 bg-rose-50 border border-rose-200 rounded-lg px-3 py-2">
            {error}
          </p>
        )}

        {records.length > 0 && (
          <div className="space-y-2">
            {records.map((rec, idx) => (
              <article
                key={`${rec.title}-${idx}`}
                className="rounded-lg border border-line bg-slate-50/70 p-3 space-y-1.5"
              >
                <div className="flex flex-wrap items-center justify-between gap-2 text-xs">
                  <span className="font-semibold text-ink">{rec.title}</span>
                  <div className="flex items-center gap-2 font-mono text-[11px]">
                    <span className="px-1.5 py-0.5 rounded bg-blue-50 text-cobalt">
                      score={rec.score.toFixed(4)}
                    </span>
                    <span className="px-1.5 py-0.5 rounded bg-white border border-line text-muted">
                      L{String(rec.metadata.security_level ?? 0)} · {String(rec.metadata.doc_type ?? '')}
                    </span>
                  </div>
                </div>
                <p className="text-xs text-slate-700 whitespace-pre-wrap line-clamp-4">
                  {rec.content}
                </p>
              </article>
            ))}
          </div>
        )}
      </section>

      {/* 2. Tier-1 vs Tier-2 企业双轨路由治理边界表 */}
      {dslPayload && (
        <section className="rounded-xl border border-line bg-white p-4 shadow-xs space-y-3">
          <h3 className="text-xs font-semibold text-ink uppercase tracking-wide">
            2. ADR-11 双轨编排选型与安全边界矩阵（何时用 Dify，何时下沉 BoardOps Harness）
          </h3>
          <div className="overflow-x-auto">
            <table className="w-full text-left border-collapse text-xs">
              <caption className="sr-only">Tier-1 低代码与 Tier-2 代码级微内核边界对照表</caption>
              <thead>
                <tr className="border-b border-line text-[11px] text-muted bg-slate-50">
                  <th scope="col" className="py-2 px-3 font-medium">典型业务场景</th>
                  <th scope="col" className="py-2 px-3 font-medium">推荐编排层</th>
                  <th scope="col" className="py-2 px-3 font-medium">允许写操作</th>
                  <th scope="col" className="py-2 px-3 font-medium">入口契约</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-line/70">
                {dslPayload.routing_boundary.map((row) => (
                  <tr key={row.scenario}>
                    <td className="py-2.5 px-3 font-medium text-ink">
                      <div>{row.scenario}</div>
                      <div className="text-[11px] text-muted font-normal mt-0.5">{row.reason}</div>
                    </td>
                    <td className="py-2.5 px-3 text-slate-700">
                      {row.recommended_tier}
                    </td>
                    <td className="py-2.5 px-3 whitespace-nowrap">
                      <span
                        className={`px-2 py-0.5 rounded font-mono text-[10px] ${
                          row.write_allowed
                            ? 'bg-amber-50 text-amberx border border-amber-200'
                            : 'bg-emerald-50 text-tealx border border-emerald-200'
                        }`}
                      >
                        {row.write_allowed ? 'HITL 独占' : 'READ-ONLY'}
                      </span>
                    </td>
                    <td className="py-2.5 px-3 font-mono text-[11px] text-muted break-all">
                      {row.entry_endpoint}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </section>
      )}

      {/* 3. Dify Chatflow DSL YAML 与 只读 OpenAPI 3.1 产物检视 */}
      <section className="rounded-xl border border-line bg-white p-4 shadow-xs space-y-3">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-2">
            <button
              type="button"
              onClick={() => setShowSchema('dsl')}
              className={`px-3 py-1.5 rounded-lg text-xs font-medium ${
                showSchema === 'dsl'
                  ? 'bg-ink text-white'
                  : 'bg-slate-100 text-slate-700 hover:bg-slate-200/70'
              }`}
            >
              Chatflow DSL ({dslPayload?.filename || 'boardops_triage_chatflow.yml'})
            </button>
            <button
              type="button"
              onClick={() => setShowSchema('openapi')}
              className={`px-3 py-1.5 rounded-lg text-xs font-medium ${
                showSchema === 'openapi'
                  ? 'bg-ink text-white'
                  : 'bg-slate-100 text-slate-700 hover:bg-slate-200/70'
              }`}
            >
              只读 Custom Tool OpenAPI 3.1
            </button>
          </div>

          <button
            type="button"
            disabled={!dslPayload?.yaml}
            onClick={handleDownloadDsl}
            className="px-3 py-1.5 rounded-lg border border-line bg-white hover:bg-slate-50 disabled:opacity-50 text-xs font-medium text-ink"
          >
            下载可导入 Dify DSL (.yml)
          </button>
        </div>

        <pre className="max-h-80 overflow-auto scroll-thin rounded-lg bg-slate-950 text-slate-100 p-3.5 text-[11px] font-mono leading-relaxed">
          {showSchema === 'dsl' ? dslPayload?.yaml || '正在加载 DSL…' : openApiJson || '正在加载 OpenAPI…'}
        </pre>
      </section>
    </div>
  );
}
