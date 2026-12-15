import { useCallback, useEffect, useMemo, useState } from 'react';
import { ApiError, boardopsApi } from '../api/client';
import type { OpsOverviewPayload, OpsTimeseriesPayload } from '../types/api';

type WindowOption = {
  id: '24h' | '7d' | '30d';
  label: string;
  windowHours: number;
  bucket: 'hour' | 'day';
};

const WINDOW_OPTIONS: ReadonlyArray<WindowOption> = [
  { id: '24h', label: '近 24 小时（按小时）', windowHours: 24, bucket: 'hour' },
  { id: '7d', label: '近 7 天（按天）', windowHours: 168, bucket: 'day' },
  { id: '30d', label: '近 30 天（按天）', windowHours: 720, bucket: 'day' },
];

export function OpsMetricsPanel() {
  const [selectedWin, setSelectedWin] = useState<WindowOption>(WINDOW_OPTIONS[0]);
  const [timeseries, setTimeseries] = useState<OpsTimeseriesPayload | null>(null);
  const [overview, setOverview] = useState<OpsOverviewPayload | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const loadMetrics = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const [ts, ov] = await Promise.all([
        boardopsApi.getOpsTimeseries(selectedWin.windowHours, selectedWin.bucket),
        boardopsApi.getOpsOverview(),
      ]);
      setTimeseries(ts);
      setOverview(ov);
    } catch (err) {
      if (err instanceof ApiError && err.status === 403) {
        setError('实时运营监控仅限 oncall_admin / platform_admin 角色查看。');
      } else {
        setError(err instanceof Error ? err.message : '加载实时运营指标失败。');
      }
    } finally {
      setLoading(false);
    }
  }, [selectedWin]);

  useEffect(() => {
    void loadMetrics();
  }, [loadMetrics]);

  const reqChart = useMemo(() => {
    const series = timeseries?.series ?? [];
    const maxReq = Math.max(1, ...series.map((s) => s.requests));
    const width = 640;
    const height = 150;
    const padX = 12;
    const padY = 14;
    const innerW = width - padX * 2;
    const innerH = height - padY * 2;
    const step = series.length > 0 ? innerW / series.length : innerW;
    const barW = Math.max(4, Math.min(26, step * 0.68));
    return {
      width,
      height,
      bars: series.map((s, idx) => {
        const h = Math.max(s.requests > 0 ? 3 : 0, Math.round((s.requests / maxReq) * innerH));
        const hitH = Math.round((s.cache_hits / maxReq) * innerH);
        const x = Math.round(padX + idx * step + (step - barW) / 2);
        return {
          key: s.bucket_start,
          label: s.label,
          requests: s.requests,
          cacheHits: s.cache_hits,
          x,
          y: height - padY - h,
          h,
          hitY: height - padY - hitH,
          hitH,
          barW: Math.round(barW),
        };
      }),
    };
  }, [timeseries]);

  const latChart = useMemo(() => {
    const series = timeseries?.series ?? [];
    const maxLat = Math.max(10, ...series.map((s) => s.p95_latency_ms));
    const width = 640;
    const height = 150;
    const padX = 14;
    const padY = 16;
    const innerW = width - padX * 2;
    const innerH = height - padY * 2;
    const count = series.length;
    const pts = series.map((s, idx) => {
      const x = count <= 1 ? padX : Math.round(padX + (idx / (count - 1)) * innerW);
      const y = Math.round(height - padY - (s.p95_latency_ms / maxLat) * innerH);
      return { x, y, val: s.p95_latency_ms, label: s.label, key: s.bucket_start };
    });
    return {
      width,
      height,
      maxLat: Math.round(maxLat),
      polyline: pts.map((p) => `${p.x},${p.y}`).join(' '),
      pts,
    };
  }, [timeseries]);

  const summary = timeseries?.summary;

  return (
    <div className="h-full overflow-y-auto p-6">
      <div className="max-w-6xl mx-auto space-y-6">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div>
            <h2 className="text-base font-semibold text-ink">实时运营观测台（当前租户真实流量）</h2>
            <p className="text-xs text-muted mt-0.5">
              全部图表实时聚合自本实例 request_traces、session_events、tool_approval_checkpoints 与 ingest_jobs；离线实验基准报告已彻底解耦至 eval/render_benchmark_report.py。
            </p>
          </div>
          <div className="flex flex-wrap items-center gap-2">
            <div className="inline-flex rounded-xl border border-line bg-white p-0.5">
              {WINDOW_OPTIONS.map((opt) => (
                <button
                  key={opt.id}
                  type="button"
                  onClick={() => setSelectedWin(opt)}
                  className={`px-3 py-1 rounded-lg text-xs font-medium transition ${
                    selectedWin.id === opt.id
                      ? 'bg-slate-900 text-white'
                      : 'text-slate-600 hover:text-ink'
                  }`}
                >
                  {opt.label}
                </button>
              ))}
            </div>
            <button
              type="button"
              onClick={() => void loadMetrics()}
              className="px-3 py-1.5 rounded-xl border border-line bg-white hover:bg-slate-50 text-xs font-medium text-ink"
            >
              刷新
            </button>
          </div>
        </div>

        {error && (
          <div
            role="alert"
            className="rounded-xl border border-rose-200 bg-rose-50 px-4 py-3 text-xs text-rose-700"
          >
            {error}
          </div>
        )}

        {loading && !timeseries ? (
          <div className="rounded-2xl border border-line bg-white p-6 text-xs text-muted">
            正在聚合当前租户实时运行数据…
          </div>
        ) : (
          summary && (
            <>
              <section className="grid grid-cols-2 md:grid-cols-3 lg:grid-cols-6 gap-3">
                <div className="rounded-2xl border border-line bg-white p-4">
                  <div className="text-[11px] text-muted">窗口请求量</div>
                  <div className="text-xl font-semibold text-ink mt-1">
                    {summary.total_requests.toLocaleString()}
                  </div>
                  <div className="text-[11px] text-muted mt-1">
                    缓存命中 {summary.cache_hit_rate_pct}%
                  </div>
                </div>
                <div className="rounded-2xl border border-line bg-white p-4">
                  <div className="text-[11px] text-muted">真实 P50 / P95 延迟</div>
                  <div className="text-xl font-semibold text-ink mt-1">
                    {summary.p95_latency_ms} <span className="text-xs font-normal">ms</span>
                  </div>
                  <div className="text-[11px] text-muted mt-1">
                    P50 {summary.p50_latency_ms} ms
                  </div>
                </div>
                <div className="rounded-2xl border border-line bg-white p-4">
                  <div className="text-[11px] text-muted">累计消耗 Token</div>
                  <div className="text-xl font-semibold text-ink mt-1">
                    {summary.total_tokens.toLocaleString()}
                  </div>
                  <div className="text-[11px] text-muted mt-1">
                    平均延迟 {summary.avg_latency_ms} ms
                  </div>
                </div>
                <div className="rounded-2xl border border-line bg-white p-4">
                  <div className="text-[11px] text-muted">工具调用 / 异常</div>
                  <div className="text-xl font-semibold text-ink mt-1">
                    {summary.tool_calls}{' '}
                    <span className="text-xs font-normal text-rose-600">
                      / {summary.tool_errors}
                    </span>
                  </div>
                  <div className="text-[11px] text-muted mt-1">来自事件账本</div>
                </div>
                <div className="rounded-2xl border border-line bg-white p-4">
                  <div className="text-[11px] text-muted">待审批 HITL 队列</div>
                  <div className="text-xl font-semibold text-ink mt-1">
                    {summary.pending_approvals}
                  </div>
                  <div className="text-[11px] text-muted mt-1">
                    总工单{' '}
                    {Object.values(summary.approvals_by_status).reduce((a, b) => a + b, 0)}
                  </div>
                </div>
                <div className="rounded-2xl border border-line bg-white p-4">
                  <div className="text-[11px] text-muted">运行基础设施</div>
                  <div className="text-sm font-semibold text-ink mt-1.5">
                    {overview?.pg_enabled ? 'PG 16 RLS' : 'SQLite 单机'}
                  </div>
                  <div className="text-[11px] text-muted mt-1">
                    动态模型源 {overview?.dynamic_provider_count ?? 0} 个 ·{' '}
                    {overview?.rag_backend || 'qdrant'}
                  </div>
                </div>
              </section>

              <section className="grid grid-cols-1 lg:grid-cols-2 gap-4">
                <div className="rounded-2xl border border-line bg-white p-5 space-y-3">
                  <div className="flex items-center justify-between">
                    <h3 className="text-xs font-semibold text-ink">请求量与缓存命中趋势</h3>
                    <span className="text-[11px] text-muted">深色=总请求 · 绿=缓存命中</span>
                  </div>
                  <svg
                    viewBox={`0 0 ${reqChart.width} ${reqChart.height}`}
                    role="img"
                    aria-label="请求量与缓存命中时序柱状图"
                    className="w-full h-40 overflow-visible"
                  >
                    <line
                      x1="12"
                      y1={reqChart.height - 14}
                      x2={reqChart.width - 12}
                      y2={reqChart.height - 14}
                      stroke="#e2e8f0"
                      strokeWidth="1"
                    />
                    {reqChart.bars.map((b) => (
                      <g key={b.key}>
                        <rect
                          x={b.x}
                          y={b.y}
                          width={b.barW}
                          height={b.h}
                          rx="2"
                          fill="#0f172a"
                        >
                          <title>{`${b.label}: ${b.requests} 次请求（缓存命中 ${b.cacheHits}）`}</title>
                        </rect>
                        {b.hitH > 0 && (
                          <rect
                            x={b.x}
                            y={b.hitY}
                            width={b.barW}
                            height={b.hitH}
                            rx="2"
                            fill="#10b981"
                          />
                        )}
                      </g>
                    ))}
                  </svg>
                  <div className="flex justify-between text-[10px] font-mono text-muted">
                    <span>{timeseries?.series[0]?.label || ''}</span>
                    <span>
                      {timeseries?.series[Math.floor((timeseries.series.length || 1) / 2)]?.label ||
                        ''}
                    </span>
                    <span>{timeseries?.series[timeseries.series.length - 1]?.label || ''}</span>
                  </div>
                </div>

                <div className="rounded-2xl border border-line bg-white p-5 space-y-3">
                  <div className="flex items-center justify-between">
                    <h3 className="text-xs font-semibold text-ink">真实 P95 延迟趋势（ms）</h3>
                    <span className="text-[11px] text-muted">峰值 {latChart.maxLat} ms</span>
                  </div>
                  <svg
                    viewBox={`0 0 ${latChart.width} ${latChart.height}`}
                    role="img"
                    aria-label="P95 延迟时序折线图"
                    className="w-full h-40 overflow-visible"
                  >
                    <line
                      x1="14"
                      y1={latChart.height - 16}
                      x2={latChart.width - 14}
                      y2={latChart.height - 16}
                      stroke="#e2e8f0"
                      strokeWidth="1"
                    />
                    {latChart.polyline && (
                      <polyline
                        fill="none"
                        stroke="#2563eb"
                        strokeWidth="2"
                        points={latChart.polyline}
                      />
                    )}
                    {latChart.pts.map((p) => (
                      <circle key={p.key} cx={p.x} cy={p.y} r="3" fill="#2563eb">
                        <title>{`${p.label}: P95 ${p.val} ms`}</title>
                      </circle>
                    ))}
                  </svg>
                  <div className="flex justify-between text-[10px] font-mono text-muted">
                    <span>{timeseries?.series[0]?.label || ''}</span>
                    <span>
                      {timeseries?.series[Math.floor((timeseries.series.length || 1) / 2)]?.label ||
                        ''}
                    </span>
                    <span>{timeseries?.series[timeseries.series.length - 1]?.label || ''}</span>
                  </div>
                </div>
              </section>

              <section className="grid grid-cols-1 lg:grid-cols-2 gap-4">
                <div className="rounded-2xl border border-line bg-white p-5 space-y-3">
                  <h3 className="text-xs font-semibold text-ink">模型调用与延迟分布</h3>
                  {timeseries.by_model.length === 0 ? (
                    <p className="text-xs text-muted">当前时间窗口暂无模型调用记录。</p>
                  ) : (
                    <div className="overflow-x-auto">
                      <table className="w-full text-left text-xs">
                        <thead>
                          <tr className="border-b border-line text-[11px] text-muted">
                            <th className="py-1.5 pr-3 font-medium">模型</th>
                            <th className="py-1.5 pr-3 font-medium">请求数</th>
                            <th className="py-1.5 pr-3 font-medium">Token</th>
                            <th className="py-1.5 font-medium">P95 延迟</th>
                          </tr>
                        </thead>
                        <tbody>
                          {timeseries.by_model.map((m) => (
                            <tr
                              key={`${m.provider}:${m.model}`}
                              className="border-b border-slate-100 last:border-0"
                            >
                              <td className="py-2 pr-3 font-mono text-ink">
                                {m.provider}:{m.model}
                              </td>
                              <td className="py-2 pr-3">{m.requests}</td>
                              <td className="py-2 pr-3">{m.total_tokens.toLocaleString()}</td>
                              <td className="py-2">{m.p95_latency_ms} ms</td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    </div>
                  )}
                </div>

                <div className="rounded-2xl border border-line bg-white p-5 space-y-3">
                  <h3 className="text-xs font-semibold text-ink">核心路由流量分布</h3>
                  {timeseries.by_endpoint.length === 0 ? (
                    <p className="text-xs text-muted">当前时间窗口暂无路由流量记录。</p>
                  ) : (
                    <div className="overflow-x-auto">
                      <table className="w-full text-left text-xs">
                        <thead>
                          <tr className="border-b border-line text-[11px] text-muted">
                            <th className="py-1.5 pr-3 font-medium">接口路径</th>
                            <th className="py-1.5 pr-3 font-medium">请求数</th>
                            <th className="py-1.5 pr-3 font-medium">Token</th>
                            <th className="py-1.5 font-medium">平均延迟</th>
                          </tr>
                        </thead>
                        <tbody>
                          {timeseries.by_endpoint.map((ep) => (
                            <tr
                              key={ep.endpoint}
                              className="border-b border-slate-100 last:border-0"
                            >
                              <td className="py-2 pr-3 font-mono text-ink">{ep.endpoint}</td>
                              <td className="py-2 pr-3">{ep.requests}</td>
                              <td className="py-2 pr-3">{ep.total_tokens.toLocaleString()}</td>
                              <td className="py-2">{ep.avg_latency_ms} ms</td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    </div>
                  )}
                </div>
              </section>
            </>
          )
        )}
      </div>
    </div>
  );
}
