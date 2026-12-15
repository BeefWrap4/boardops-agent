import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { AccountSettingsDialog } from '../components/AccountSettingsDialog';
import { IamAdminPanel } from '../components/IamAdminPanel';
import { KnowledgeBasePanel } from '../components/KnowledgeBasePanel';
import { LogInspectorPanel } from '../components/LogInspectorPanel';
import { MarkdownRenderer, extractCitations } from '../components/MarkdownRenderer';
import type { Principal } from '../types/api';

describe('Phase 2 Productization React Views', () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it('renders MarkdownRenderer with GFM table, Unified Diff, citations, and neutralizes javascript: links', () => {
    const onCite = vi.fn();
    const md = [
      '## 根因分析报告',
      '',
      '参考手册 LMK04828_Datasheet.pdf P.25 与系统日志 system_main.log:L42。',
      '',
      '不安全链接 [点我](javascript:alert(1)) 与合法链接 [文档](https://example.com/sop)。',
      '',
      '| 指标 | 当前值 |',
      '| --- | --- |',
      '| PLL 状态 | UNLOCK |',
      '',
      '```diff',
      '- spi_clk_hz = 25000000;',
      '+ spi_clk_hz = 10000000;',
      '```',
    ].join('\n');

    expect(extractCitations(md)).toEqual([
      'LMK04828_Datasheet.pdf P.25',
      'system_main.log:L42',
    ]);

    const { container } = render(<MarkdownRenderer content={md} onSelectCitation={onCite} />);

    // 严格 CSP：零内联 style 属性
    expect(container.querySelector('[style]')).toBeNull();
    // GFM 表格与标题渲染
    expect(screen.getByText('根因分析报告')).toBeInTheDocument();
    expect(screen.getByText('UNLOCK')).toBeInTheDocument();
    // Unified Diff 行渲染 + 复制按钮
    expect(screen.getByText('+ spi_clk_hz = 10000000;')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: '复制代码' })).toBeInTheDocument();
    // XSS javascript: 协议必须被降级为纯文本 span，而非 <a href="javascript:...">
    expect(container.querySelector('a[href^="javascript:"]')).toBeNull();
    const safeLink = screen.getByRole('link', { name: '文档' });
    expect(safeLink).toHaveAttribute('href', 'https://example.com/sop');
    // 引用胶囊点击回调
    fireEvent.click(screen.getByRole('button', { name: 'LMK04828_Datasheet.pdf P.25' }));
    expect(onCite).toHaveBeenCalledWith('LMK04828_Datasheet.pdf P.25');
  });

  it('creates custom KB collection and lists documents in KnowledgeBasePanel without inline styles', async () => {
    const collections = [
      {
        collection_id: 'col_01',
        tenant_id: 'default',
        slug: 'rf-sop',
        name: '射频板卡 SOP',
        description: '内部排查手册',
        default_security_level: 1,
        allowed_depts: ['public'],
        created_by: 'u_admin',
        created_at: '2026-12-15T10:00:00+00:00',
        updated_at: '2026-12-15T10:00:00+00:00',
        document_count: 1,
        total_chunks: 6,
      },
    ];
    const docs = [
      {
        doc_id: 'doc_01',
        tenant_id: 'default',
        collection_id: 'col_01',
        filename: 'pll_guide.md',
        logical_source_file: 'rf-sop/pll_guide.md',
        content_type: 'text/markdown',
        byte_size: 2048,
        sha256: 'abc',
        security_level: 1,
        allowed_depts: ['public'],
        status: 'indexed',
        chunk_count: 6,
        index_mode: 'bm25_lexical_fallback',
        error_message: '',
        uploaded_by: 'u_admin',
        created_at: '2026-12-15T10:00:00+00:00',
        updated_at: '2026-12-15T10:00:00+00:00',
      },
    ];

    const fetchMock = vi.spyOn(globalThis, 'fetch').mockImplementation(async (input, init) => {
      const url = typeof input === 'string' ? input : input.toString();
      const method = (init?.method || 'GET').toUpperCase();
      if (url.endsWith('/knowledge/collections') && method === 'GET') {
        return new Response(
          JSON.stringify({
            collections,
            supported_extensions: ['.md', '.pdf'],
            can_write: true,
          }),
          { status: 200, headers: { 'Content-Type': 'application/json' } },
        );
      }
      if (url.endsWith('/knowledge/collections') && method === 'POST') {
        return new Response(
          JSON.stringify({
            ...collections[0],
            collection_id: 'col_02',
            slug: 'new-team-kb',
            name: '成都研发知识库',
          }),
          { status: 200, headers: { 'Content-Type': 'application/json' } },
        );
      }
      if (url.includes('/knowledge/documents')) {
        return new Response(JSON.stringify(docs), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        });
      }
      return new Response('{}', { status: 404 });
    });

    const { container } = render(<KnowledgeBasePanel />);

    await waitFor(() => {
      expect(screen.getByText('射频板卡 SOP')).toBeInTheDocument();
      expect(screen.getByText('pll_guide.md')).toBeInTheDocument();
    });
    expect(container.querySelector('[style]')).toBeNull();

    fireEvent.change(screen.getByLabelText('集合名称'), {
      target: { value: '成都研发知识库' },
    });
    fireEvent.click(screen.getByRole('button', { name: '创建集合' }));

    await waitFor(() => {
      expect(screen.getByRole('status')).toHaveTextContent('new-team-kb');
    });
    expect(fetchMock).toHaveBeenCalledWith(
      '/knowledge/collections',
      expect.objectContaining({ method: 'POST' }),
    );
  });

  it('uploads log file in LogInspectorPanel, surfaces taint alert, and escalates report to chat', async () => {
    const onEscalate = vi.fn();
    const bundle = {
      bundle_id: 'log_99',
      tenant_id: 'default',
      owner_user_id: 'u_admin',
      name: 'prod_crash',
      source_filename: 'prod_crash.log',
      file_count: 1,
      total_bytes: 1024,
      last_health_status: 'CRITICAL',
      last_summary: {},
      created_at: '2026-12-15T10:00:00+00:00',
      updated_at: '2026-12-15T10:00:00+00:00',
    };
    const report = {
      ok: true,
      bundle_id: 'log_99',
      health_status: 'CRITICAL',
      files_inspected: ['prod_crash.log'],
      stats: {
        total_lines: 500,
        noise_lines_folded: 420,
        noise_compression_pct: 84.0,
        heartbeat_events_folded: 420,
        error_lines: 4,
      },
      findings: [
        {
          severity: 'CRITICAL',
          category: 'WATCHDOG_RESET',
          summary: '看门狗复位触发',
          evidence: 'prod_crash.log:L128',
        },
      ],
      affected_modules: ['WDT'],
      decoded_registers: [],
      tainted_external_log: true,
      injection_warnings: [
        { file: 'prod_crash.log', line: 12, pattern: 'ignore_previous_instructions', snippet: '...' },
      ],
    };

    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input, init) => {
      const url = typeof input === 'string' ? input : input.toString();
      const method = (init?.method || 'GET').toUpperCase();
      if (url.endsWith('/workspace/logs') && method === 'GET') {
        return new Response(JSON.stringify({ bundles: [] }), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        });
      }
      if (url.endsWith('/workspace/logs/upload') && method === 'POST') {
        return new Response(JSON.stringify({ bundle, report }), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        });
      }
      return new Response('{}', { status: 404 });
    });

    const { container } = render(<LogInspectorPanel onSendReportToChat={onEscalate} />);
    await waitFor(() => {
      expect(screen.getByText(/尚未上传离线日志包/)).toBeInTheDocument();
    });

    const fileInput = container.querySelector('input[type="file"]') as HTMLInputElement;
    expect(fileInput).not.toBeNull();
    const logFile = new File(['ERROR watchdog reset'], 'prod_crash.log', { type: 'text/plain' });
    fireEvent.change(fileInput, { target: { files: [logFile] } });

    await waitFor(() => {
      expect(screen.getByText(/看门狗复位触发/)).toBeInTheDocument();
      expect(screen.getByRole('alert')).toHaveTextContent('检测到外源提示词注入特征');
    });
    expect(container.querySelector('[style]')).toBeNull();

    fireEvent.click(screen.getByRole('button', { name: /带入对话深度追问/ }));
    expect(onEscalate).toHaveBeenCalledWith(expect.stringContaining('prod_crash'));
  });

  it('keeps IamAdminPanel checkpoints strictly read-only with zero approval/execution buttons', async () => {
    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input) => {
      const url = typeof input === 'string' ? input : input.toString();
      if (url.includes('/ops/tool-checkpoints')) {
        return new Response(
          JSON.stringify([
            {
              checkpoint_id: 'ckpt_ro_1',
              session_id: 'sess_1',
              plugin: 'boardops-oam-ops',
              tool_name: 'boardops-oam-ops__upgrade_module_bank',
              arguments: { node_id: 'HUB-01' },
              risk_level: 'high',
              tainted: true,
              status: 'pending',
              created_at: '2026-12-15T10:00:00+00:00',
            },
          ]),
          { status: 200, headers: { 'Content-Type': 'application/json' } },
        );
      }
      if (url.endsWith('/iam/users')) {
        return new Response(
          JSON.stringify([
            {
              user_id: 'u_1',
              username: 'alice_eng',
              display_name: 'Alice',
              role: 'engineer',
              tenant_id: 'default',
              dept: 'rf_hw',
              security_clearance: 1,
              is_active: true,
            },
          ]),
          { status: 200, headers: { 'Content-Type': 'application/json' } },
        );
      }
      if (url.includes('/iam/audit-logs')) {
        return new Response(JSON.stringify([]), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        });
      }
      return new Response('{}', { status: 404 });
    });

    const { container } = render(<IamAdminPanel />);

    await waitFor(() => {
      expect(screen.getByText('ckpt_ro_1')).toBeInTheDocument();
      expect(screen.getByText('alice_eng')).toBeInTheDocument();
    });
    expect(container.querySelector('[style]')).toBeNull();
    // 严格遵守双通道零代理审批红线：后台绝不出现审批/执行按钮
    expect(screen.queryByRole('button', { name: /批准|拒绝|执行|恢复/ })).toBeNull();
  });

  it('creates Scoped API Key with one-time plaintext reveal and validates password mismatch in AccountSettingsDialog', async () => {
    const principal: Principal = {
      user_id: 'u_admin',
      username: 'admin',
      display_name: 'Administrator',
      role: 'platform_admin',
      tenant_id: 'default',
      dept: 'platform',
      security_clearance: 2,
      auth_method: 'jwt',
      scopes: ['*'],
    };

    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input, init) => {
      const url = typeof input === 'string' ? input : input.toString();
      const method = (init?.method || 'GET').toUpperCase();
      if (url.endsWith('/auth/api-keys') && method === 'GET') {
        return new Response(JSON.stringify([]), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        });
      }
      if (url.endsWith('/auth/api-keys') && method === 'POST') {
        return new Response(
          JSON.stringify({
            key_id: 'ak_1',
            name: 'dify-sync',
            key_prefix: 'bops_test',
            scopes: ['rag', 'tools:read'],
            plaintext_key: 'bops_secret_once_999',
          }),
          { status: 200, headers: { 'Content-Type': 'application/json' } },
        );
      }
      return new Response('{}', { status: 404 });
    });

    render(
      <AccountSettingsDialog open={true} principal={principal} onClose={vi.fn()} />,
    );

    fireEvent.change(screen.getByLabelText(/签发新 Scoped API Key/), {
      target: { value: 'dify-sync' },
    });
    fireEvent.click(screen.getByRole('button', { name: '签发密钥' }));

    await waitFor(() => {
      expect(screen.getByText('bops_secret_once_999')).toBeInTheDocument();
    });

    fireEvent.click(screen.getByRole('button', { name: '修改登录密码' }));
    fireEvent.change(screen.getByLabelText('当前密码'), {
      target: { value: 'OldPass#2026Strong' },
    });
    fireEvent.change(screen.getByLabelText(/新密码（≥12 位/), {
      target: { value: 'NewPass#2026Strong' },
    });
    fireEvent.change(screen.getByLabelText('确认新密码'), {
      target: { value: 'Different#2026Strong' },
    });
    fireEvent.click(screen.getByRole('button', { name: '更新密码' }));

    expect(screen.getByRole('alert')).toHaveTextContent('两次输入的新密码不一致');
  });
});
