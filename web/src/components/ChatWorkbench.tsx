import { useId, useState } from 'react';
import type { StreamingDraft } from '../hooks/useChatStream';
import type {
  ChatMessageRecord,
  ContextTelemetry,
  ModelDescriptor,
  PendingCheckpoint,
  PermissionPreset,
  ToolStepItem,
} from '../types/api';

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
  onSend: (text: string) => void;
  onCancel: () => void;
  onApprove: (ckpt: PendingCheckpoint, approved: boolean, reason: string) => Promise<void>;
  onJumpTrajectory: () => void;
}

const QUICK_PROMPTS = [
  '/inspect site_rru_memleak_patrol',
  '/rag INA228 DIAG_ALRT 0x0B 告警位域定义',
  '/upgrade 查询 RRU-02 主备区状态并申请刷写 Standby 备区 V2.4.1',
];

function StepCardList({ steps, onJumpTrajectory }: { steps: ToolStepItem[]; onJumpTrajectory: () => void }) {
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
  onSend,
  onCancel,
  onApprove,
  onJumpTrajectory,
}: ChatWorkbenchProps) {
  const inputId = useId();
  const modelSelectId = useId();
  const presetSelectId = useId();
  const reasonId = useId();

  const [input, setInput] = useState('');
  const [composing, setComposing] = useState(false);
  const [approvalReason, setApprovalReason] = useState('');
  const [approvingId, setApprovingId] = useState<string | null>(null);

  const activeCheckpoint = pendingCheckpoints[0] ?? null;

  const handleSubmit = (e?: React.FormEvent) => {
    e?.preventDefault();
    const clean = input.trim();
    if (!clean || streaming) {
      return;
    }
    setInput('');
    onSend(clean);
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
        approvalReason.trim() || (approved ? '已核验备区与签名，批准执行' : '人工驳回高危写操作'),
      );
      setApprovalReason('');
    } finally {
      setApprovingId(null);
    }
  };

  const ctxPct = Math.min(100, Math.max(0, Number(telemetry.utilization_pct || 0)));
  const cachedTokens = Number(telemetry.kv_cache?.cached_tokens || 0);

  return (
    <div className="flex flex-col h-full min-h-0">
      {/* 顶部实时上下文与 KV-Cache 遥测条 */}
      <div className="px-5 py-2.5 border-b border-line bg-slate-50/70 flex flex-wrap items-center justify-between gap-2 text-xs shrink-0">
        <div className="flex items-center gap-3 font-mono text-[11px] text-muted">
          <span>会话: {sessionId || '未创建（首条消息自动建档）'}</span>
          <span>上下文占用: {ctxPct.toFixed(1)}%</span>
          <span>KV Prefix Cache: {cachedTokens.toLocaleString()} tok</span>
        </div>
        <button
          type="button"
          onClick={onJumpTrajectory}
          className="text-xs font-medium text-cobalt hover:underline"
        >
          查看追加式轨迹账本
        </button>
      </div>

      {/* 消息流区域 */}
      <div className="flex-1 overflow-y-auto scroll-thin px-5 py-5 space-y-4 min-h-0">
        {messages.length === 0 && !draft ? (
          <div className="max-w-2xl mx-auto py-10 space-y-5">
            <div className="space-y-1.5">
              <h2 className="text-lg font-semibold text-ink">
                BoardOps Studio · 强类型 Agent Harness 对话与审批台
              </h2>
              <p className="text-sm text-muted leading-relaxed">
                共享后端统一多租户鉴权、116K ES/Qdrant 混合检索、LangGraph 7 节点高危审批断点续跑与
                SSE <code>Last-Event-ID</code> 流式通道。点击下方高频指令即可现场验证：
              </p>
            </div>
            <div className="grid grid-cols-1 gap-2">
              {QUICK_PROMPTS.map((prompt) => (
                <button
                  key={prompt}
                  type="button"
                  onClick={() => onSend(prompt)}
                  className="text-left px-3.5 py-2.5 rounded-xl border border-line bg-white hover:border-cobalt/50 hover:bg-blue-50/30 text-xs font-mono text-ink transition"
                >
                  {prompt}
                </button>
              ))}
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
                    className={`max-w-[90%] rounded-2xl px-4 py-3 text-sm leading-relaxed ${
                      isUser
                        ? 'bg-ink text-white'
                        : 'bg-white border border-line text-ink shadow-xs w-full'
                    }`}
                  >
                    {!isUser && msg.meta?.steps && (
                      <StepCardList steps={msg.meta.steps} onJumpTrajectory={onJumpTrajectory} />
                    )}
                    <div className="whitespace-pre-wrap break-words">{msg.content}</div>
                    {!isUser && msg.meta?.model && (
                      <div className="mt-2 pt-2 border-t border-slate-100 flex flex-wrap items-center gap-3 text-[11px] font-mono text-muted">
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
                <div className="whitespace-pre-wrap break-words text-ink">
                  {draft.content || '模型推理与工具调度中…'}
                </div>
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
              当前角色无 <code>tools:write</code> 审批权限，请切换为值班专家（oncall_lead）或登录管理员后审批。
            </p>
          )}
        </section>
      )}

      {streamError && (
        <div
          role="alert"
          className="mx-5 mb-2 px-3.5 py-2 rounded-lg border border-rose-200 bg-rose-50 text-xs text-rose-800 shrink-0"
        >
          {streamError}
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
              className="px-2 py-1 rounded-lg border border-line bg-slate-50 text-xs text-ink font-mono"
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
              权限预设
            </label>
            <select
              id={presetSelectId}
              value={permissionPreset}
              onChange={(e) => onChangePreset(e.target.value as PermissionPreset)}
              className="px-2 py-1 rounded-lg border border-line bg-slate-50 text-xs text-ink font-mono"
            >
              <option value="guarded_standard">guarded_standard（标准写审批）</option>
              <option value="readonly_patrol">readonly_patrol（严格只读巡检）</option>
              <option value="lab_auto_review">lab_auto_review（实验室自动审校）</option>
            </select>
          </div>
        </div>

        <div className="flex items-end gap-2">
          <label htmlFor={inputId} className="sr-only">
            输入排障指令或技术问题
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
            placeholder="输入 /inspect、/rag、/upgrade 或自然语言排障指令（Enter 发送，Shift+Enter 换行）…"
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
  );
}
