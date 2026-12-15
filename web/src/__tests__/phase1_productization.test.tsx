import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { ModelProvidersPanel } from '../components/ModelProvidersPanel';
import { OpsMetricsPanel } from '../components/OpsMetricsPanel';
import { SetupWizard } from '../components/SetupWizard';
import type { SetupStatusPayload } from '../types/api';

describe('Phase 1 Productization React Views', () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it('validates SetupWizard password and submits atomic admin + initial provider payload', async () => {
    const onComplete = vi.fn(async () => undefined);
    const status: SetupStatusPayload = {
      needs_setup: true,
      initialized: false,
      auth_mode: 'required',
      demo_mode: false,
      has_configured_provider: false,
      default_tenant_id: 'default',
      provider_presets: [
        {
          preset_id: 'deepseek',
          label: 'DeepSeek 官方 API',
          provider_type: 'openai_compat',
          base_url: 'https://api.deepseek.com/v1',
          default_model: 'deepseek-chat',
          models: ['deepseek-chat', 'deepseek-reasoner'],
          is_cloud: true,
          requires_api_key: true,
        },
      ],
    };

    render(<SetupWizard setupStatus={status} onComplete={onComplete} />);

    fireEvent.change(screen.getByLabelText(/组织 \/ 团队名称/), {
      target: { value: 'Chengdu Core R&D' },
    });
    fireEvent.change(screen.getByLabelText(/管理员密码/), {
      target: { value: 'BoardOps#2026Strong' },
    });
    fireEvent.change(screen.getByLabelText(/确认密码/), {
      target: { value: 'Mismatch#2026' },
    });
    fireEvent.click(screen.getByRole('button', { name: /完成初始化并进入工作台/ }));

    expect(screen.getByRole('alert')).toHaveTextContent('两次输入的密码不一致');
    expect(onComplete).not.toHaveBeenCalled();

    fireEvent.change(screen.getByLabelText(/确认密码/), {
      target: { value: 'BoardOps#2026Strong' },
    });
    fireEvent.change(screen.getByLabelText(/API Key/), {
      target: { value: 'sk-test-deepseek-001' },
    });
    fireEvent.click(screen.getByRole('button', { name: /完成初始化并进入工作台/ }));

    await waitFor(() => {
      expect(onComplete).toHaveBeenCalledWith(
        expect.objectContaining({
          org_name: 'Chengdu Core R&D',
          username: 'admin',
          initial_provider: expect.objectContaining({
            provider_type: 'openai_compat',
            default_model: 'deepseek-chat',
            api_key: 'sk-test-deepseek-001',
          }),
        }),
      );
    });
  });

  it('renders already-initialized guard when setup is locked', () => {
    const status: SetupStatusPayload = {
      needs_setup: false,
      initialized: true,
      auth_mode: 'required',
      demo_mode: false,
      has_configured_provider: true,
      default_tenant_id: 'default',
      provider_presets: [],
    };
    render(<SetupWizard setupStatus={status} onComplete={async () => undefined} />);
    expect(screen.getByText('实例已完成初始化')).toBeInTheDocument();
  });

  it('loads ModelProvidersPanel and runs live connectivity test with discovered models', async () => {
    const providerRow = {
      provider_id: 'prov_abc123',
      tenant_id: 'default',
      name: 'DeepSeek 研发通道',
      provider_type: 'openai_compat',
      base_url: 'https://api.deepseek.com/v1',
      has_api_key: true,
      api_key_masked: 'sk-d••••8899',
      models: ['deepseek-chat'],
      default_model: 'deepseek-chat',
      is_default: true,
      is_cloud: true,
      enabled: true,
      last_test_status: '',
      last_test_latency_ms: null,
      last_test_error: '',
      last_tested_at: '',
      created_at: '2026-12-15T10:00:00+00:00',
      updated_at: '2026-12-15T10:00:00+00:00',
    };

    const fetchMock = vi.spyOn(globalThis, 'fetch').mockImplementation(async (input) => {
      const url = typeof input === 'string' ? input : input.toString();
      if (url.endsWith('/settings/providers')) {
        return new Response(
          JSON.stringify({
            providers: [providerRow],
            presets: [],
            effective_default_provider: 'openai_compat',
            effective_default_model: 'deepseek-chat',
            can_manage: true,
          }),
          { status: 200, headers: { 'Content-Type': 'application/json' } },
        );
      }
      if (url.endsWith('/settings/providers/prov_abc123/test')) {
        return new Response(
          JSON.stringify({
            ok: true,
            provider_id: 'prov_abc123',
            status_code: 200,
            latency_ms: 88.5,
            discovered_models: ['deepseek-chat', 'deepseek-reasoner'],
            error: '',
            provider: { ...providerRow, last_test_status: 'ok', last_test_latency_ms: 88.5 },
          }),
          { status: 200, headers: { 'Content-Type': 'application/json' } },
        );
      }
      return new Response('{}', { status: 404 });
    });

    const { container } = render(<ModelProvidersPanel />);

    await waitFor(() => {
      expect(screen.getByText('DeepSeek 研发通道')).toBeInTheDocument();
      expect(screen.getByText('sk-d••••8899')).toBeInTheDocument();
    });

    // 严守严格 CSP：禁止内联 style 属性
    expect(container.querySelector('[style]')).toBeNull();

    fireEvent.click(screen.getByRole('button', { name: '测试连通性' }));

    await waitFor(() => {
      expect(screen.getByRole('status')).toHaveTextContent('88.5 ms');
      expect(screen.getByRole('button', { name: '同步模型清单' })).toBeInTheDocument();
    });
    expect(fetchMock).toHaveBeenCalledWith(
      '/settings/providers/prov_abc123/test',
      expect.objectContaining({ method: 'POST' }),
    );
  });

  it('renders real-time OpsMetricsPanel timeseries charts without inline styles', async () => {
    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input) => {
      const url = typeof input === 'string' ? input : input.toString();
      if (url.includes('/ops/metrics/timeseries')) {
        return new Response(
          JSON.stringify({
            window_hours: 24,
            bucket: 'hour',
            generated_at: '2026-12-15T12:00:00+00:00',
            summary: {
              total_requests: 42,
              total_tokens: 12800,
              cache_hits: 14,
              cache_hit_rate_pct: 33.3,
              avg_latency_ms: 112.4,
              p50_latency_ms: 95.0,
              p95_latency_ms: 245.5,
              verified_total: 10,
              verifier_pass_rate_pct: 100.0,
              tool_calls: 19,
              tool_errors: 1,
              pending_approvals: 2,
              approvals_by_status: { pending: 2, approved: 5 },
              ingest_jobs_by_status: { completed: 3 },
            },
            series: [
              {
                bucket_start: '2026-12-15T10:00:00+00:00',
                label: '12-15 10:00',
                requests: 12,
                cache_hits: 4,
                verified_pass: 3,
                verified_fail: 0,
                total_tokens: 3400,
                avg_latency_ms: 98.0,
                p50_latency_ms: 90.0,
                p95_latency_ms: 180.0,
                approvals_created: 1,
                approvals_pending: 1,
                tool_calls: 6,
                tool_errors: 0,
              },
              {
                bucket_start: '2026-12-15T11:00:00+00:00',
                label: '12-15 11:00',
                requests: 30,
                cache_hits: 10,
                verified_pass: 7,
                verified_fail: 0,
                total_tokens: 9400,
                avg_latency_ms: 120.0,
                p50_latency_ms: 100.0,
                p95_latency_ms: 245.5,
                approvals_created: 1,
                approvals_pending: 1,
                tool_calls: 13,
                tool_errors: 1,
              },
            ],
            by_model: [
              {
                provider: 'openai_compat',
                model: 'deepseek-chat',
                requests: 42,
                total_tokens: 12800,
                avg_latency_ms: 112.4,
                p95_latency_ms: 245.5,
              },
            ],
            by_endpoint: [
              {
                endpoint: '/chat/stream',
                requests: 42,
                total_tokens: 12800,
                avg_latency_ms: 112.4,
              },
            ],
          }),
          { status: 200, headers: { 'Content-Type': 'application/json' } },
        );
      }
      if (url.endsWith('/ops/overview')) {
        return new Response(
          JSON.stringify({
            instance_id: 'api-local',
            auth_mode: 'required',
            demo_mode: false,
            pg_enabled: false,
            pg_rls_enabled: false,
            redis_enabled: false,
            redis_ok: false,
            rag_backend: 'qdrant',
            rag_collection: 'hardware_datasheets_v2',
            sandbox_backend: 'docker',
            dynamic_provider_count: 2,
            stats: {},
          }),
          { status: 200, headers: { 'Content-Type': 'application/json' } },
        );
      }
      return new Response('{}', { status: 404 });
    });

    const { container } = render(<OpsMetricsPanel />);

    await waitFor(() => {
      expect(screen.getAllByText('42').length).toBeGreaterThanOrEqual(1);
      expect(screen.getByText('openai_compat:deepseek-chat')).toBeInTheDocument();
      expect(screen.getByRole('img', { name: /请求量与缓存命中时序柱状图/ })).toBeInTheDocument();
      expect(screen.getByRole('img', { name: /P95 延迟时序折线图/ })).toBeInTheDocument();
    });

    // 严守严格 CSP：禁止内联 style 属性
    expect(container.querySelector('[style]')).toBeNull();
  });
});
