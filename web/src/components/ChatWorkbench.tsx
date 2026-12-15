import { useEffect, useId, useMemo, useRef, useState } from 'react';
import { boardopsApi } from '../api/client';
import type { StreamingDraft } from '../hooks/useChatStream';
import type {
  ChatMessageRecord,
  ContextTelemetry,
  ModelDescriptor,
  PendingCheckpoint,
  PermissionPreset,
  ToolStepItem,
} from '../types/api';
import { MarkdownRenderer, extractCitations } from './MarkdownRenderer';

interface ChatWorkbenchProps {
  sessionId: string | null;
  messages: ChatMessageRecord[];
  draft: StreamingDraft | null;
  streaming: boolean;
  telemetry: ContextTelemetry;
  pendingCheckpoints: PendingCheckpoint[];
  models: ModelDescriptor[];
  selectedModelKey: string;
  onSelectModelKey: (key: string) => void;
  permissionPreset: PermissionPreset;
  onChangePreset: (preset: PermissionPreset) => void;
  canApproveWrite: boolean;
  streamError: string | null;
  prefillPrompt?: string;
  onPrefillConsumed?: () => void;
  onSend: (text: string, attachment?: { imageBase64: string; imageMime: string }) => void;
  onCancel: () => void;
  onApprove: (ckpt: PendingCheckpoint, approved: boolean, reason: string) => Promise<void>;
  onJumpTrajectory: () => void;
  onNavigateKnowledge?: () => void;
  onNavigateLogs?: () => void;
}

const SLASH_HINTS = [
  { cmd: '/rag ', desc: '在已上传的工程文档与知识库中检索并溯源' },
  { cmd: '/inspect ', desc: '执行确定性日志巡检与隐患规则扫描' },
  { cmd: '/decode ', desc: '精确解码芯片十六进制寄存器位域' },
  { cmd: '/code ', desc: '分析驱动源码或定位版本回归问题' },
];

function StepCardList({
  steps,
  onJumpTrajectory,
}: {
  steps: ToolStepItem[];
  onJumpTrajectory: () => void;
}) {
  if (!steps.length) {
    return null;
  }
  return (
    <div className="mb-2.5 space-y-1.5">
      {steps.map((step, idx) => (
        <details
          key={step.call_id || `${step.tool_name}-${idx}`}
          className="rounded-lg border border-line bg-slate-50/80 px-3 py-2 text-xs"
        >
          <summary className="cursor-pointer flex items-center justify-between gap-2 font-mono text-[11px] text-ink">
            <span className="truncate">
              {step.risk_level === 'write' || step.risk_level === 'high' ? '🔐 ' : '⚙️ '}
              {step.tool_name || step.plugin || 'tool_call'}
            </span>
            <span className="flex items-center gap-2 shrink-0 text-muted">
              {typeof step.duration_ms === 'number' && <span>{Math.round(step.duration_ms)}ms</span>}
              <span className="px-1.5 py-0.5 rounded bg-white border border-line text-[10px]">
                {step.status || 'ok'}
              </span>
            </span>
          </summary>
          <div className="mt-2 pt-2 border-t border-line/70 space-y-1.5 font-mono text-[11px]">
            {step.input_preview && (
              <div>
                <p className="text-[10px] text-muted uppercase">IN (脱敏预览)</p>
                <pre className="whitespace-pre-wrap break-all bg-white p-2 rounded border border-line/70 text-slate-700">
                  {step.input_preview}
                </pre>
              </div>
            )}
            {step.output_preview && (
              <div>
                <p className="text-[10px] text-muted uppercase">OUT (脱敏预览)</p>
                <pre className="whitespace-pre-wrap break-all bg-white p-2 rounded border border-line/70 text-slate-700">
                  {step.output_preview}
                </pre>
              </div>
            )}
            <button
              type="button"
              onClick={onJumpTrajectory}
              className="text-[11px] font-sans font-medium text-cobalt hover:underline"
            >
              在轨迹账本中定位此步骤 →
            </button>
          </div>
        </details>
      ))}
    </div>
  );
}

export function ChatWorkbench({
  sessionId,
  messages,
  draft,
  streaming,
  telemetry,
  pendingCheckpoints,
  models,
  selectedModelKey,
  onSelectModelKey,
  permissionPreset,
  onChangePreset,
  canApproveWrite,
  streamError,
  prefillPrompt,
  onPrefillConsumed,
  onSend,
  onCancel,
  onApprove,
  onJumpTrajectory,
  onNavigateKnowledge,
  onNavigateLogs,
}: ChatWorkbenchProps) {
  const inputId = useId();
  const modelSelectId = useId();
  const presetSelectId = useId();
  const reasonId = useId();
  const attachInputRef = useRef<HTMLInputElement | null>(null);

  const [input, setInput] = useState('');
  const [composing, setComposing] = useState(false);
  const [approvalReason, setApprovalReason] = useState('');
  const [approvingId, setApprovingId] = useState<string | null>(null);
  const [drawerOpen, setDrawerOpen] = useState(false);
  const [selectedCitation, setSelectedCitation] = useState<string | null>(null);
  const [dragActive, setDragActive] = useState(false);
  const [attachBusy, setAttachBusy] = useState(false);
  const [attachError, setAttachError] = useState<string | null>(null);
  const [attachedImage, setAttachedImage] = useState<{
    name: string;
    base64: string;
    mime: string;
  } | null>(null);

  useEffect(() => {
    if (prefillPrompt && prefillPrompt.trim()) {
      setInput(prefillPrompt);
      onPrefillConsumed?.();
    }
  }, [prefillPrompt, onPrefillConsumed]);

  const activeCheckpoint = pendingCheckpoints[0] ?? null;

  const allCitations = useMemo(() => {
    const found = new Set<string>();
    for (const m of messages) {
      if (m.role !== 'assistant') {
        continue;
      }
      for (const c of extractCitations(m.content || '')) {
        found.add(c);
      }
    }
    if (draft?.content) {
      for (const c of extractCitations(draft.content)) {
        found.add(c);
      }
    }
    return Array.from(found);
  }, [messages, draft]);

  const allToolSteps = useMemo(() => {
    const out: ToolStepItem[] = [];
    for (const m of messages) {
      if (m.meta?.steps) {
        out.push(...m.meta.steps);
      }
    }
    if (draft?.steps) {
      out.push(...draft.steps);
    }
    return out;
  }, [messages, draft]);

  const handleAttachFile = async (file: File) => {
    setAttachError(null);
    const mime = (file.type || '').toLowerCase();
    const nameLower = file.name.toLowerCase();

    if (
      mime.startsWith('image/') ||
      /\.(png|jpe?g|gif|webp)$/.test(nameLower)
    ) {
      if (file.size > 8 * 1024 * 1024) {
        setAttachError('图片大小不得超过 8 MiB。');
        return;
      }
      const dataUrl = await new Promise<string>((resolve, reject) => {
        const reader = new FileReader();
        reader.onload = () => resolve(String(reader.result || ''));
        reader.onerror = () => reject(new Error('读取图片失败'));
        reader.readAsDataURL(file);
      });
      const b64 = dataUrl.includes(',') ? dataUrl.split(',', 2)[1] : dataUrl;
      setAttachedImage({
        name: file.name,
        base64: b64,
        mime: mime || 'image/png',
      });
      return;
    }

    if (/\.(log|txt|out|zip|tgz|tar\.gz)$/.test(nameLower)) {
      setAttachBusy(true);
      try {
        const res = await boardopsApi.uploadLogBundle(file);
        const top = res.report.findings
          .slice(0, 5)
          .map((f) => `- [${f.severity}] ${f.category} (${f.evidence}): ${f.summary}`)
          .join('\n');
        const injected = [
          `已上传并巡检日志「${res.bundle.name}」（健康状态：${res.report.health_status}，噪音折叠 ${res.report.stats.noise_compression_pct}%）：`,
          top || '- 确定性规则未检出致命告警',
          '\n请结合上述日志证据进行深度分析并给出排查建议。',
        ].join('\n');
        setInput((prev) => (prev.trim() ? `${prev}\n\n${injected}` : injected));
      } catch (err) {
        setAttachError(err instanceof Error ? err.message : '上传日志附件失败。');
      } finally {
        setAttachBusy(false);
      }
      return;
    }

    setAttachError('对话附件支持图片（PNG/JPG/WEBP）或日志（.log/.txt/.zip/.tar.gz）；知识库文档请前往「知识库」页面上传。');
  };

  const handleExportReport = async () => {
    if (!sessionId) {
      return;
    }
    try {
      const resp = await fetch(`/chat/sessions/${encodeURIComponent(sessionId)}/export`, {
        credentials: 'same-origin',
      });
      if (!resp.ok) {
        return;
      }
      const blob = await resp.blob();
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = `boardops_report_${sessionId}.md`;
      document.body.appendChild(a);
      a.click();
      a.remove();
      URL.revokeObjectURL(url);
    } catch {
      // ignore export network errors
    }
  };

  const handleSubmit = (e?: React.FormEvent) => {
    e?.preventDefault();
    const clean = input.trim();
    if (!clean || streaming) {
      return;
    }
    const imgPayload = attachedImage
      ? { imageBase64: attachedImage.base64, imageMime: attachedImage.mime }
      : undefined;
    setInput('');
    setAttachedImage(null);
    onSend(clean, imgPayload);
  };

  const handleApprovalClick = async (approved: boolean) => {
    if (!activeCheckpoint || !sessionId) {
      return;
    }
    setApprovingId(activeCheckpoint.checkpoint_id);
    try {
      await onApprove(
        activeCheckpoint,
        approved,
        approvalReason.trim() || (approved ? '已核验目标与变更范围，批准执行' : '人工驳回高危写操作'),
      );
      setApprovalReason('');
    } finally {
      setApprovingId(null);
    }
  };

  const ctxPct = Math.min(100, Math.max(0, Number(telemetry.utilization_pct || 0)));
  const cachedTokens = Number(telemetry.kv_cache?.cached_tokens || 0);

  return (
    <div
      className="flex h-full min-h-0 overflow-hidden"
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
          void handleAttachFile(f);
        }
      }}
    >
      <div className="flex-1 flex flex-col min-w-0 min-h-0">
        {/* 顶部上下文遥测与导出栏 */}
        <div className="px-5 py-2.5 border-b border-line bg-slate-50/70 flex flex-wrap items-center justify-between gap-2 text-xs shrink-0">
          <div className="flex flex-wrap items-center gap-3 font-mono text-[11px] text-muted">
            <span>会话: {sessionId || '新会话'}</span>
            <span>上下文: {ctxPct.toFixed(1)}%</span>
            <span>KV Cache: {cachedTokens.toLocaleString()} tok</span>
          </div>
          <div className="flex items-center gap-2">
            {sessionId && (
              <button
                type="button"
                onClick={() => void handleExportReport()}
                className="px-2.5 py-1 rounded-lg border border-line bg-white hover:bg-slate-50 text-[11px] font-medium text-ink"
              >
                导出 Markdown 报告
              </button>
            )}
            <button
              type="button"
              onClick={() => setDrawerOpen((v) => !v)}
              className={`px-2.5 py-1 rounded-lg border text-[11px] font-medium transition ${
                drawerOpen
                  ? 'border-slate-400 bg-slate-900 text-white'
                  : 'border-line bg-white hover:bg-slate-50 text-ink'
              }`}
            >
              证据引用 ({allCitations.length})
            </button>
            <button
              type="button"
              onClick={onJumpTrajectory}
              className="text-[11px] font-medium text-cobalt hover:underline"
            >
              轨迹账本
            </button>
          </div>
        </div>

        {/* 消息流区域 */}
        <div
          className={`flex-1 overflow-y-auto scroll-thin px-5 py-5 space-y-4 min-h-0 transition ${
            dragActive ? 'bg-blue-50/40' : ''
          }`}
        >
          {messages.length === 0 && !draft ? (
            <div className="max-w-2xl mx-auto py-10 space-y-6">
              <div className="space-y-1.5">
                <h2 className="text-lg font-semibold text-ink">今天想排查或解决什么工程问题？</h2>
                <p className="text-xs text-muted leading-relaxed">
                  可直接提问、拖拽示波器/原理图截图或现网日志文件到窗口，或使用斜杠指令调用知识库检索、确定性日志巡检与受控运维工具。
                </p>
              </div>

              <div className="grid grid-cols-1 sm:grid-cols-2 gap-2.5">
                {SLASH_HINTS.map((item) => (
                  <button
                    key={item.cmd}
                    type="button"
                    onClick={() => setInput(item.cmd)}
                    className="text-left p-3.5 rounded-xl border border-line bg-white hover:border-slate-400 transition space-y-1"
                  >
                    <div className="text-xs font-mono font-semibold text-ink">{item.cmd.trim()}</div>
                    <div className="text-[11px] text-muted">{item.desc}</div>
                  </button>
                ))}
              </div>

              <div className="flex flex-wrap gap-2 pt-1">
                {onNavigateKnowledge && (
                  <button
                    type="button"
                    onClick={onNavigateKnowledge}
                    className="px-3.5 py-1.5 rounded-xl border border-line bg-white hover:bg-slate-50 text-xs font-medium text-ink"
                  >
                    上传团队知识库文档 →
                  </button>
                )}
                {onNavigateLogs && (
                  <button
                    type="button"
                    onClick={onNavigateLogs}
                    className="px-3.5 py-1.5 rounded-xl border border-line bg-white hover:bg-slate-50 text-xs font-medium text-ink"
                  >
                    上传现网日志包巡检 →
                  </button>
                )}
              </div>
            </div>
          ) : (
            <div className="max-w-3xl mx-auto space-y-4">
              {messages.map((msg, idx) => {
                const isUser = msg.role === 'user';
                return (
                  <article
                    key={msg.id ?? `${msg.role}-${idx}`}
                    className={`flex flex-col ${isUser ? 'items-end' : 'items-start'}`}
                  >
                    <div
                      className={`max-w-[92%] rounded-2xl px-4 py-3 text-sm leading-relaxed ${
                        isUser
                          ? 'bg-ink text-white'
                          : 'bg-white border border-line text-ink shadow-xs w-full'
                      }`}
                    >
                      {!isUser && msg.meta?.steps && (
                        <StepCardList steps={msg.meta.steps} onJumpTrajectory={onJumpTrajectory} />
                      )}
                      {isUser ? (
                        <div className="whitespace-pre-wrap break-words">{msg.content}</div>
                      ) : (
                        <MarkdownRenderer
                          content={msg.content}
                          onSelectCitation={(cit) => {
                            setSelectedCitation(cit);
                            setDrawerOpen(true);
                          }}
                        />
                      )}
                      {!isUser && msg.meta?.model && (
                        <div className="mt-2.5 pt-2 border-t border-slate-100 flex flex-wrap items-center gap-3 text-[11px] font-mono text-muted">
                          <span>模型: {msg.meta.model}</span>
                          {msg.meta.timing?.model_ms !== undefined && (
                            <span>推理: {Math.round(msg.meta.timing.model_ms)}ms</span>
                          )}
                          {msg.meta.timing?.tool_ms !== undefined && (
                            <span>工具: {Math.round(msg.meta.timing.tool_ms)}ms</span>
                          )}
                        </div>
                      )}
                    </div>
                  </article>
                );
              })}

              {draft && (
                <article className="w-full rounded-2xl border border-blue-200 bg-blue-50/30 px-4 py-3 text-sm">
                  <StepCardList steps={draft.steps} onJumpTrajectory={onJumpTrajectory} />
                  {draft.content ? (
                    <MarkdownRenderer content={draft.content} />
                  ) : (
                    <div className="text-xs text-muted">模型推理与工具调度中…</div>
                  )}
                  <p className="mt-2 text-[11px] font-mono text-cobalt" aria-live="polite">
                    SSE 流式接收中 {draft.runId ? `· run=${draft.runId}` : ''}
                  </p>
                </article>
              )}
            </div>
          )}
        </div>

        {/* 底部 HITL 高危人工审批接管面板 */}
        {activeCheckpoint && (
          <section
            role="alert"
            className="mx-5 mb-2 p-3.5 rounded-xl border border-amber-300 bg-amber-50/90 space-y-2.5 shrink-0"
          >
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="space-y-0.5">
                <p className="text-xs font-semibold text-amber-950">
                  ⚠️ 待人工审批（HITL 断点挂起）· {activeCheckpoint.tool_name}
                </p>
                <p className="text-[11px] font-mono text-amber-800">
                  checkpoint={activeCheckpoint.checkpoint_id} · risk={activeCheckpoint.risk_level}
                  {activeCheckpoint.tainted ? ' · TAINTED(外源污点升级)' : ''}
                </p>
              </div>
              <span className="px-2 py-0.5 rounded bg-white/80 border border-amber-200 text-[10px] font-mono text-amber-900">
                原子 pending→executing 锁保护
              </span>
            </div>

            <pre className="text-[11px] font-mono bg-white/90 border border-amber-200/80 rounded-lg p-2 overflow-x-auto text-slate-800">
              {JSON.stringify(activeCheckpoint.arguments, null, 2)}
            </pre>

            <div className="flex flex-wrap items-center gap-2">
              <label htmlFor={reasonId} className="sr-only">
                审批备注
              </label>
              <input
                id={reasonId}
                type="text"
                value={approvalReason}
                onChange={(e) => setApprovalReason(e.target.value)}
                placeholder="输入审批/驳回理由（写入不可篡改审计日志）…"
                className="flex-1 min-w-[200px] px-2.5 py-1.5 rounded-lg border border-amber-300 bg-white text-xs text-ink"
              />
              <button
                type="button"
                disabled={!canApproveWrite || approvingId === activeCheckpoint.checkpoint_id}
                onClick={() => void handleApprovalClick(false)}
                className="px-3 py-1.5 rounded-lg border border-rose-300 bg-white hover:bg-rose-50 disabled:opacity-50 text-xs font-medium text-rose-700"
              >
                驳回写操作
              </button>
              <button
                type="button"
                disabled={!canApproveWrite || approvingId === activeCheckpoint.checkpoint_id}
                onClick={() => void handleApprovalClick(true)}
                className="px-3.5 py-1.5 rounded-lg bg-amberx hover:bg-amber-700 disabled:opacity-50 text-white text-xs font-semibold"
              >
                {approvingId === activeCheckpoint.checkpoint_id ? '恢复执行中…' : '批准并续跑'}
              </button>
            </div>
            {!canApproveWrite && (
              <p className="text-[11px] text-amber-900">
                当前角色无 <code>tools:write</code> 审批权限，请使用具备审批权限的账号登录处理。
              </p>
            )}
          </section>
        )}

        {(streamError || attachError) && (
          <div
            role="alert"
            className="mx-5 mb-2 px-3.5 py-2 rounded-lg border border-rose-200 bg-rose-50 text-xs text-rose-800 shrink-0"
          >
            {streamError || attachError}
          </div>
        )}

        {/* 底部输入控制栏 */}
        <form
          onSubmit={handleSubmit}
          className="px-5 py-3.5 border-t border-line bg-white space-y-2.5 shrink-0"
        >
          <div className="flex flex-wrap items-center gap-3 text-xs">
            <div className="flex items-center gap-1.5">
              <label htmlFor={modelSelectId} className="text-muted">
                模型
              </label>
              <select
                id={modelSelectId}
                value={selectedModelKey}
                onChange={(e) => onSelectModelKey(e.target.value)}
                className="px-2 py-1 rounded-lg border border-line bg-slate-50 text-xs text-ink font-mono max-w-[240px]"
              >
                {models.length === 0 ? (
                  <option value="">默认后端模型</option>
                ) : (
                  models.map((m) => {
                    const id = m.id || m.model || '';
                    const key = `${m.provider}::${id}`;
                    return (
                      <option key={key} value={key}>
                        {m.label || id} ({m.provider})
                      </option>
                    );
                  })
                )}
              </select>
            </div>

            <div className="flex items-center gap-1.5">
              <label htmlFor={presetSelectId} className="text-muted">
                权限策略
              </label>
              <select
                id={presetSelectId}
                value={permissionPreset}
                onChange={(e) => onChangePreset(e.target.value as PermissionPreset)}
                className="px-2 py-1 rounded-lg border border-line bg-slate-50 text-xs text-ink font-mono"
              >
                <option value="guarded_standard">guarded_standard（标准写审批）</option>
                <option value="readonly_patrol">readonly_patrol（严格只读）</option>
                <option value="lab_auto_review">lab_auto_review（实验室自动审校）</option>
              </select>
            </div>

            <input
              ref={attachInputRef}
              type="file"
              accept=".png,.jpg,.jpeg,.gif,.webp,.log,.txt,.out,.zip,.gz,.tgz"
              onChange={(e) => {
                const f = e.target.files?.[0];
                if (f) {
                  void handleAttachFile(f);
                  e.target.value = '';
                }
              }}
              className="hidden"
            />
            <button
              type="button"
              disabled={attachBusy}
              onClick={() => attachInputRef.current?.click()}
              className="px-2.5 py-1 rounded-lg border border-line bg-slate-50 hover:bg-slate-100 text-xs text-ink"
            >
              {attachBusy ? '解析附件中…' : '+ 附加截图/日志'}
            </button>

            {attachedImage && (
              <span className="inline-flex items-center gap-1.5 px-2.5 py-1 rounded-lg bg-blue-50 border border-blue-200 text-[11px] font-mono text-cobalt">
                <span>🖼️ {attachedImage.name}</span>
                <button
                  type="button"
                  onClick={() => setAttachedImage(null)}
                  className="hover:text-rose-700 font-bold"
                  aria-label="移除图片附件"
                >
                  ×
                </button>
              </span>
            )}
          </div>

          <div className="flex items-end gap-2">
            <label htmlFor={inputId} className="sr-only">
              输入工程问题或排障指令
            </label>
            <textarea
              id={inputId}
              rows={2}
              value={input}
              onChange={(e) => setInput(e.target.value)}
              onCompositionStart={() => setComposing(true)}
              onCompositionEnd={() => setComposing(false)}
              onKeyDown={(e) => {
                if (e.key === 'Enter' && !e.shiftKey && !composing) {
                  e.preventDefault();
                  handleSubmit();
                }
              }}
              placeholder="输入技术问题、拖拽图片/日志文件，或输入 /rag、/inspect、/decode（Enter 发送，Shift+Enter 换行）…"
              className="flex-1 px-3.5 py-2.5 rounded-xl border border-line bg-slate-50/60 focus:bg-white text-sm text-ink resize-none"
            />
            {streaming ? (
              <button
                type="button"
                onClick={() => void onCancel()}
                className="px-4 py-2.5 rounded-xl bg-rose-600 hover:bg-rose-700 text-white text-xs font-semibold shrink-0"
              >
                停止生成
              </button>
            ) : (
              <button
                type="submit"
                disabled={!input.trim()}
                className="px-4 py-2.5 rounded-xl bg-ink hover:bg-slate-800 disabled:opacity-40 text-white text-xs font-semibold shrink-0"
              >
                发送
              </button>
            )}
          </div>
        </form>
      </div>

      {/* 右侧来源切片与证据引用抽屉 */}
      {drawerOpen && (
        <aside
          aria-label="证据与来源引用抽屉"
          className="w-80 shrink-0 border-l border-line bg-white flex flex-col min-h-0"
        >
          <div className="px-4 py-3 border-b border-line flex items-center justify-between">
            <h3 className="text-xs font-semibold text-ink">来源切片与工具证据</h3>
            <button
              type="button"
              onClick={() => setDrawerOpen(false)}
              className="text-xs text-muted hover:text-ink"
            >
              关闭
            </button>
          </div>
          <div className="flex-1 overflow-y-auto p-4 space-y-4 text-xs">
            <div className="space-y-1.5">
              <div className="text-[11px] font-semibold text-muted uppercase">
                提取的文档与日志行引用 ({allCitations.length})
              </div>
              {allCitations.length === 0 ? (
                <p className="text-muted text-[11px]">当前会话尚未产生文档页码或日志行号引用。</p>
              ) : (
                <div className="flex flex-wrap gap-1.5">
                  {allCitations.map((cit) => (
                    <button
                      key={cit}
                      type="button"
                      onClick={() => setSelectedCitation(cit)}
                      className={`px-2 py-1 rounded-lg border font-mono text-[11px] transition ${
                        selectedCitation === cit
                          ? 'border-cobalt bg-blue-50 text-cobalt font-semibold'
                          : 'border-line bg-slate-50 text-ink hover:bg-slate-100'
                      }`}
                    >
                      {cit}
                    </button>
                  ))}
                </div>
              )}
            </div>

            <div className="space-y-2">
              <div className="text-[11px] font-semibold text-muted uppercase">
                工具调用原始证据 ({allToolSteps.length})
              </div>
              {allToolSteps.length === 0 ? (
                <p className="text-muted text-[11px]">暂无工具调用证据。</p>
              ) : (
                allToolSteps.map((st, idx) => (
                  <div
                    key={st.call_id || idx}
                    className="rounded-xl border border-line bg-slate-50/70 p-2.5 space-y-1"
                  >
                    <div className="font-mono text-[11px] font-semibold text-ink">
                      {st.tool_name || st.plugin || 'tool'}
                    </div>
                    {st.output_preview && (
                      <pre className="whitespace-pre-wrap break-all text-[10px] font-mono text-slate-700 max-h-36 overflow-y-auto bg-white p-2 rounded border border-line/70">
                        {st.output_preview}
                      </pre>
                    )}
                  </div>
                ))
              )}
            </div>
          </div>
        </aside>
      )}
    </div>
  );
}
