import { useCallback, useEffect, useState } from 'react';
import { boardopsApi } from '../api/client';
import type { SessionEventRecord } from '../types/api';

interface TrajectoryViewProps {
  sessionId: string | null;
  onForkHere: (sessionId: string) => Promise<void>;
}

const EVENT_LABELS: Record<string, { label: string; tone: string }> = {
  'turn/start': { label: '轮次启动', tone: 'bg-slate-100 text-slate-700' },
  'tool/call': { label: '工具调用', tone: 'bg-blue-50 text-cobalt' },
  'tool/result': { label: '工具返回', tone: 'bg-emerald-50 text-tealx' },
  'approval/asked': { label: 'HITL 审批挂起', tone: 'bg-amber-50 text-amberx' },
  'approval/resolved': { label: '审批裁决', tone: 'bg-amber-100 text-amber-900' },
  'runtime_context/snapshot': { label: '上下文快照', tone: 'bg-indigo-50 text-indigo-700' },
  'session/forked': { label: '会话分叉', tone: 'bg-purple-50 text-purple-700' },
};

export function TrajectoryView({ sessionId, onForkHere }: TrajectoryViewProps) {
  const [events, setEvents] = useState<SessionEventRecord[]>([]);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [filterType, setFilterType] = useState<string>('all');

  const fetchEvents = useCallback(async () => {
    if (!sessionId) {
      setEvents([]);
      return;
    }
    setLoading(true);
    setError(null);
    try {
      const res = await boardopsApi.getSessionEvents(sessionId, 200);
      setEvents(res.events || []);
    } catch (err) {
      setError(err instanceof Error ? err.message : '加载事件账本失败');
    } finally {
      setLoading(false);
    }
  }, [sessionId]);

  useEffect(() => {
    void fetchEvents();
  }, [fetchEvents]);

  if (!sessionId) {
    return (
      <div className="p-8 text-center text-sm text-muted">
        请先在左侧选择或发起一个排障会话，即可回放 <code>session_events</code> 追加式轨迹账本。
      </div>
    );
  }

  const eventTypes = Array.from(new Set(events.map((e) => e.event_type)));
  const visible =
    filterType === 'all' ? events : events.filter((e) => e.event_type === filterType);

  return (
    <div className="h-full flex flex-col min-h-0">
      <div className="px-5 py-3 border-b border-line bg-slate-50/70 flex flex-wrap items-center justify-between gap-2 shrink-0">
        <div className="space-y-0.5">
          <h2 className="text-sm font-semibold text-ink">
            追加式事件账本（session_events）· {sessionId}
          </h2>
          <p className="text-xs text-muted">
            记录每一轮工具调用、脱敏入出参、HITL 审批裁决与运行时上下文快照，支持一键分叉假设排障。
          </p>
        </div>
        <div className="flex items-center gap-2">
          <button
            type="button"
            onClick={() => void fetchEvents()}
            className="px-3 py-1.5 rounded-lg border border-line bg-white hover:bg-slate-50 text-xs font-medium text-ink"
          >
            刷新账本
          </button>
          <button
            type="button"
            onClick={() => void onForkHere(sessionId)}
            className="px-3 py-1.5 rounded-lg bg-cobalt hover:bg-blue-700 text-white text-xs font-semibold"
          >
            从当前会话 /fork 分叉
          </button>
        </div>
      </div>

      <div className="px-5 py-2 border-b border-line/70 flex flex-wrap items-center gap-1.5 text-xs shrink-0">
        <button
          type="button"
          onClick={() => setFilterType('all')}
          className={`px-2.5 py-1 rounded-md font-mono text-[11px] ${
            filterType === 'all' ? 'bg-ink text-white' : 'bg-slate-100 text-slate-600'
          }`}
        >
          全部 ({events.length})
        </button>
        {eventTypes.map((et) => (
          <button
            key={et}
            type="button"
            onClick={() => setFilterType(et)}
            className={`px-2.5 py-1 rounded-md font-mono text-[11px] ${
              filterType === et ? 'bg-ink text-white' : 'bg-slate-100 text-slate-600'
            }`}
          >
            {et}
          </button>
        ))}
      </div>

      <div className="flex-1 overflow-y-auto scroll-thin p-5 space-y-2.5 min-h-0">
        {loading && <p className="text-xs text-muted">正在加载轨迹账本…</p>}
        {error && (
          <p role="alert" className="text-xs text-rose-700 bg-rose-50 border border-rose-200 rounded-lg p-3">
            {error}
          </p>
        )}
        {!loading && visible.length === 0 && (
          <p className="text-xs text-muted">当前会话尚无匹配类型的事件记录。</p>
        )}
        {visible.map((ev, idx) => {
          const meta = EVENT_LABELS[ev.event_type] || {
            label: ev.event_type,
            tone: 'bg-slate-100 text-slate-700',
          };
          return (
            <article
              key={ev.event_id || ev.id || `${ev.event_type}-${idx}`}
              className="rounded-xl border border-line bg-white p-3.5 shadow-xs space-y-2"
            >
              <div className="flex flex-wrap items-center justify-between gap-2 text-xs">
                <div className="flex items-center gap-2">
                  <span className={`px-2 py-0.5 rounded font-medium text-[11px] ${meta.tone}`}>
                    {meta.label}
                  </span>
                  <code className="text-[11px] text-muted">{ev.event_type}</code>
                </div>
                <span className="font-mono text-[11px] text-muted">
                  {ev.created_at || `#${idx + 1}`}
                </span>
              </div>
              {ev.payload && (
                <pre className="text-[11px] font-mono bg-slate-50 border border-line/80 rounded-lg p-2.5 overflow-x-auto text-slate-700">
                  {JSON.stringify(ev.payload, null, 2)}
                </pre>
              )}
            </article>
          );
        })}
      </div>
    </div>
  );
}
