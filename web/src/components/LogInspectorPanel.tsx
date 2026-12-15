import { useCallback, useEffect, useRef, useState } from 'react';
import { boardopsApi } from '../api/client';
import type { LogBundleRecord, LogInspectionReport } from '../types/api';

interface LogInspectorPanelProps {
  onSendReportToChat?: (prompt: string) => void;
}

function healthBadgeClass(status: string): string {
  switch (status) {
    case 'CRITICAL':
      return 'bg-rose-100 text-rose-800 border-rose-200';
    case 'HIGH_RISK':
      return 'bg-amber-100 text-amber-800 border-amber-200';
    case 'WARNING':
      return 'bg-yellow-50 text-yellow-800 border-yellow-200';
    default:
      return 'bg-emerald-50 text-emerald-700 border-emerald-200';
  }
}

export function LogInspectorPanel({ onSendReportToChat }: LogInspectorPanelProps) {
  const fileInputRef = useRef<HTMLInputElement | null>(null);
  const [bundles, setBundles] = useState<LogBundleRecord[]>([]);
  const [activeReport, setActiveReport] = useState<LogInspectionReport | null>(null);
  const [activeBundle, setActiveBundle] = useState<LogBundleRecord | null>(null);
  const [loading, setLoading] = useState(true);
  const [uploading, setUploading] = useState(false);
  const [dragActive, setDragActive] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  const loadBundles = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const res = await boardopsApi.listLogBundles();
      setBundles(res.bundles || []);
    } catch (err) {
      setError(err instanceof Error ? err.message : '加载已上传日志包失败。');
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void loadBundles();
  }, [loadBundles]);

  const handleUpload = async (file: File) => {
    setUploading(true);
    setError(null);
    setNotice(null);
    try {
      const res = await boardopsApi.uploadLogBundle(file);
      setActiveBundle(res.bundle);
      setActiveReport(res.report);
      setNotice(
        `已完成「${res.bundle.name}」安全解包与确定性巡检：健康状态 ${res.report.health_status}，共发现 ${res.report.findings.length} 项异常。`,
      );
      await loadBundles();
    } catch (err) {
      setError(err instanceof Error ? err.message : '上传并巡检日志失败。');
    } finally {
      setUploading(false);
    }
  };

  const handleInspect = async (bundle: LogBundleRecord) => {
    setError(null);
    try {
      const res = await boardopsApi.inspectLogBundle(bundle.bundle_id);
      setActiveBundle(res.bundle);
      setActiveReport(res.report);
    } catch (err) {
      setError(err instanceof Error ? err.message : '巡检该日志包失败。');
    }
  };

  const handleDelete = async (bundle: LogBundleRecord) => {
    setError(null);
    try {
      await boardopsApi.deleteLogBundle(bundle.bundle_id);
      if (activeBundle?.bundle_id === bundle.bundle_id) {
        setActiveBundle(null);
        setActiveReport(null);
      }
      setNotice(`已删除日志包「${bundle.name}」。`);
      await loadBundles();
    } catch (err) {
      setError(err instanceof Error ? err.message : '删除日志包失败。');
    }
  };

  const handleEscalateToChat = () => {
    if (!activeReport || !activeBundle || !onSendReportToChat) {
      return;
    }
    const topFindings = activeReport.findings
      .slice(0, 6)
      .map((f) => `- [${f.severity}] ${f.category} (${f.evidence}): ${f.summary}`)
      .join('\n');
    const prompt = [
      `我刚刚完成了离线日志包「${activeBundle.name}」（${activeReport.files_inspected.join(', ')}）的确定性巡检：`,
      `- 健康评级：${activeReport.health_status}（总行数 ${activeReport.stats.total_lines}，噪音折叠 ${activeReport.stats.noise_compression_pct}%）`,
      `- 受影响模块：${activeReport.affected_modules.join(', ') || '无'}`,
      topFindings ? `\n核心异常证据：\n${topFindings}` : '',
      '\n请结合知识库手册与运维 SOP，给出根因链路分析与分步排查/恢复建议。',
    ].join('\n');
    onSendReportToChat(prompt);
  };

  return (
    <div className="h-full overflow-y-auto p-6">
      <div className="max-w-6xl mx-auto space-y-5">
        <div>
          <h2 className="text-base font-semibold text-ink">BYOD 离线日志上传与确定性巡检引擎</h2>
          <p className="text-xs text-muted mt-0.5">
            上传自己的单文件日志（.log / .txt / .out）或归档包（.zip / .tar.gz），先由确定性解析器执行防 Zip Slip 安全解包、心跳噪音折叠、内存泄漏趋势/看门狗复位扫描与外源提示词注入污点检测，再按需送入大模型深度分析。
          </p>
        </div>

        {notice && (
          <div
            role="status"
            aria-live="polite"
            className="rounded-xl border border-emerald-200 bg-emerald-50 px-4 py-2.5 text-xs text-emerald-800"
          >
            {notice}
          </div>
        )}
        {error && (
          <div
            role="alert"
            className="rounded-xl border border-rose-200 bg-rose-50 px-4 py-2.5 text-xs text-rose-700"
          >
            {error}
          </div>
        )}

        {/* 上传拖拽区 */}
        <div
          onDragOver={(e) => {
            e.preventDefault();
            setDragActive(true);
          }}
          onDragLeave={() => setDragActive(false)}
          onDrop={(e) => {
            e.preventDefault();
            setDragActive(false);
            const f = e.dataTransfer.files?.[0];
            if (f) {
              void handleUpload(f);
            }
          }}
          className={`rounded-2xl border-2 border-dashed p-5 flex flex-wrap items-center justify-between gap-3 transition ${
            dragActive ? 'border-cobalt bg-blue-50/50' : 'border-line bg-white'
          }`}
        >
          <div>
            <p className="text-xs font-semibold text-ink">
              拖拽现网日志文件或日志压缩包到此处，立即生成带行号证据的巡检报告
            </p>
            <p className="text-[11px] text-muted mt-0.5">
              支持 .log / .txt / .out / .zip / .tar.gz / .tgz（租户+用户目录严格隔离，防压缩炸弹 ≤32 MiB）
            </p>
          </div>
          <input
            ref={fileInputRef}
            type="file"
            accept=".log,.txt,.out,.csv,.json,.zip,.gz,.tgz,.tar"
            onChange={(e) => {
              const f = e.target.files?.[0];
              if (f) {
                void handleUpload(f);
                e.target.value = '';
              }
            }}
            className="hidden"
          />
          <button
            type="button"
            disabled={uploading}
            onClick={() => fileInputRef.current?.click()}
            className="px-4 py-2 rounded-xl bg-ink hover:bg-slate-800 disabled:opacity-50 text-white text-xs font-semibold shrink-0"
          >
            {uploading ? '安全解包与巡检中…' : '上传日志并巡检'}
          </button>
        </div>

        <div className="grid grid-cols-1 lg:grid-cols-12 gap-5 items-start">
          {/* 左侧已上传日志包列表 */}
          <section className="lg:col-span-4 rounded-2xl border border-line bg-white p-4 space-y-2.5 shadow-xs">
            <h3 className="text-xs font-semibold text-ink">我的离线日志包（{bundles.length}）</h3>
            {loading ? (
              <p className="text-xs text-muted py-4">加载中…</p>
            ) : bundles.length === 0 ? (
              <p className="text-xs text-muted py-4">
                尚未上传离线日志包。上传任意 .log 或 .zip 即可开始确定性扫描。
              </p>
            ) : (
              <ul className="space-y-2">
                {bundles.map((b) => {
                  const selected = activeBundle?.bundle_id === b.bundle_id;
                  return (
                    <li
                      key={b.bundle_id}
                      className={`rounded-xl border p-3 space-y-1.5 transition ${
                        selected ? 'border-slate-400 bg-slate-50' : 'border-line bg-white'
                      }`}
                    >
                      <div className="flex items-start justify-between gap-2">
                        <button
                          type="button"
                          onClick={() => void handleInspect(b)}
                          className="text-left min-w-0 flex-1"
                        >
                          <div className="text-xs font-semibold text-ink truncate">{b.name}</div>
                          <div className="text-[11px] font-mono text-muted truncate">
                            {b.source_filename} · {b.file_count} 文件
                          </div>
                        </button>
                        <span
                          className={`px-2 py-0.5 rounded-full border text-[10px] font-semibold shrink-0 ${healthBadgeClass(
                            b.last_health_status,
                          )}`}
                        >
                          {b.last_health_status || 'READY'}
                        </span>
                      </div>
                      <div className="flex items-center justify-between pt-1 border-t border-slate-100 text-[11px]">
                        <button
                          type="button"
                          onClick={() => void handleInspect(b)}
                          className="text-cobalt hover:underline font-medium"
                        >
                          查看巡检报告
                        </button>
                        <button
                          type="button"
                          onClick={() => void handleDelete(b)}
                          className="text-rose-700 hover:underline"
                        >
                          删除
                        </button>
                      </div>
                    </li>
                  );
                })}
              </ul>
            )}
          </section>

          {/* 右侧巡检报告详情 */}
          <section className="lg:col-span-8 rounded-2xl border border-line bg-white p-5 space-y-4 shadow-xs">
            {!activeReport ? (
              <div className="py-10 text-center space-y-1.5">
                <p className="text-xs font-medium text-ink">上传或从左侧选择一个日志包查看巡检详情</p>
                <p className="text-[11px] text-muted">
                  确定性规则涵盖：高频心跳噪音折叠、RSS 连续单调增长（内存泄漏）、看门狗复位/内核 Panic、寄存器位域解码与外源注入污点检测。
                </p>
              </div>
            ) : (
              <>
                <div className="flex flex-wrap items-center justify-between gap-2 border-b border-line pb-3">
                  <div>
                    <div className="flex items-center gap-2">
                      <h3 className="text-sm font-semibold text-ink">
                        {activeBundle?.name || activeReport.bundle_id}
                      </h3>
                      <span
                        className={`px-2 py-0.5 rounded-full border text-[11px] font-semibold ${healthBadgeClass(
                          activeReport.health_status,
                        )}`}
                      >
                        {activeReport.health_status}
                      </span>
                    </div>
                    <p className="text-[11px] font-mono text-muted mt-0.5">
                      已扫描：{activeReport.files_inspected.join(', ')}
                    </p>
                  </div>
                  {onSendReportToChat && (
                    <button
                      type="button"
                      onClick={handleEscalateToChat}
                      className="px-3.5 py-1.5 rounded-xl bg-ink hover:bg-slate-800 text-white text-xs font-semibold"
                    >
                      带入对话深度追问 →
                    </button>
                  )}
                </div>

                {activeReport.tainted_external_log && (
                  <div
                    role="alert"
                    className="rounded-xl border border-amber-300 bg-amber-50 px-3.5 py-2.5 text-xs text-amber-900"
                  >
                    <strong>⚠️ 检测到外源提示词注入特征（Tainted）：</strong>
                    发现 {activeReport.injection_warnings.length} 处可疑指令片段（如{' '}
                    <code>
                      {activeReport.injection_warnings[0]?.file}:L
                      {activeReport.injection_warnings[0]?.line}
                    </code>
                    ），后续进入 Agent 对话将自动触发污点写操作阻断护栏。
                  </div>
                )}

                <div className="grid grid-cols-2 sm:grid-cols-4 gap-2.5">
                  <div className="rounded-xl border border-line p-3 bg-slate-50/70">
                    <div className="text-[11px] text-muted">总扫描行数</div>
                    <div className="text-base font-semibold text-ink mt-0.5">
                      {activeReport.stats.total_lines.toLocaleString()}
                    </div>
                  </div>
                  <div className="rounded-xl border border-line p-3 bg-slate-50/70">
                    <div className="text-[11px] text-muted">噪音折叠率</div>
                    <div className="text-base font-semibold text-ink mt-0.5">
                      {activeReport.stats.noise_compression_pct}%
                    </div>
                  </div>
                  <div className="rounded-xl border border-line p-3 bg-slate-50/70">
                    <div className="text-[11px] text-muted">检出异常项</div>
                    <div className="text-base font-semibold text-ink mt-0.5">
                      {activeReport.findings.length}
                    </div>
                  </div>
                  <div className="rounded-xl border border-line p-3 bg-slate-50/70">
                    <div className="text-[11px] text-muted">解码寄存器</div>
                    <div className="text-base font-semibold text-ink mt-0.5">
                      {activeReport.decoded_registers.length}
                    </div>
                  </div>
                </div>

                <div className="space-y-2">
                  <h4 className="text-xs font-semibold text-ink">异常与隐患证据清单</h4>
                  {activeReport.findings.length === 0 ? (
                    <p className="text-xs text-emerald-700 bg-emerald-50 border border-emerald-200 rounded-xl px-3 py-2">
                      未发现致命错误、未恢复高级别告警或单调内存泄漏趋势。
                    </p>
                  ) : (
                    <div className="space-y-2 max-h-80 overflow-y-auto">
                      {activeReport.findings.map((f, idx) => (
                        <div
                          key={`${f.evidence}-${idx}`}
                          className="rounded-xl border border-line p-3 text-xs space-y-1"
                        >
                          <div className="flex flex-wrap items-center justify-between gap-2">
                            <span className="font-semibold text-ink">
                              [{f.severity}] {f.category}
                            </span>
                            <code className="px-1.5 py-0.5 rounded bg-slate-100 text-[11px] text-slate-700">
                              {f.evidence}
                            </code>
                          </div>
                          <p className="text-slate-700 leading-relaxed">{f.summary}</p>
                        </div>
                      ))}
                    </div>
                  )}
                </div>
              </>
            )}
          </section>
        </div>
      </div>
    </div>
  );
}
