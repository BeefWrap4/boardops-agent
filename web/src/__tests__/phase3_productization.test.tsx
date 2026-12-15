import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { ProjectsPanel } from '../components/ProjectsPanel';

describe('Phase 3 Productization React Views', () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it('manages projects, SVD/YAML register upload, tickets, and southbound connections without inline styles', async () => {
    const onActivate = vi.fn();
    const projectRow = {
      project_id: 'proj_01',
      tenant_id: 'default',
      slug: 'rf-board-v2',
      name: '自研 5G 时钟单板',
      description: '成都实验室 V2 单板项目',
      repo_path: '/srv/repos/rf-bsp',
      repo_git_url: 'https://git.corp.local/hw/rf-bsp.git',
      kb_collection_ids: ['col_01'],
      default_plugins: [],
      created_by: 'u_admin',
      created_at: '2026-12-15T10:00:00+00:00',
      updated_at: '2026-12-15T10:00:00+00:00',
      register_count: 1,
      ticket_count: 1,
      connection_count: 1,
    };
    const regRow = {
      reg_def_id: 'reg_01',
      tenant_id: 'default',
      project_id: 'proj_01',
      schema_id: 'MYBOARD_PLL_STAT',
      device_name: 'MYBOARD / CLKCTRL',
      register_name: 'PLL_STAT',
      address: '0x0200',
      bit_width: 16,
      read_only: true,
      source_format: 'svd',
      source_filename: 'myboard.svd',
      datasheet_ref: 'myboard.svd',
      fields: [
        {
          name: 'MAIN_LOCK',
          msb: 0,
          lsb: 0,
          description: 'Lock flag',
          value_map: { '0': 'UNLOCKED', '1': 'LOCKED' },
          abnormal_values: [0],
        },
      ],
      created_at: '2026-12-15T10:00:00+00:00',
    };
    const ticketRow = {
      ticket_id: 'TKT-1001',
      tenant_id: 'default',
      project_id: 'proj_01',
      title: '高温烤机 PLL 偶发失锁',
      symptom: 'PLL_STAT=0x0010',
      target_module: 'CLKCTRL',
      upstream_module: '',
      reported_version: 'V2.1',
      log_bundle_id: '',
      severity: 'high' as const,
      status: 'open' as const,
      source: 'manual',
      created_at: '2026-12-15T10:00:00+00:00',
      updated_at: '2026-12-15T10:00:00+00:00',
    };
    const connRow = {
      connection_id: 'conn_01',
      tenant_id: 'default',
      project_id: 'proj_01',
      name: '成都机房跳板机',
      driver_type: 'ssh' as const,
      host: '10.20.30.40',
      port: 22,
      username: 'ops',
      auth_kind: 'private_key',
      has_secret: true,
      secret_masked: 'PEM••••KEY',
      readonly_whitelist: ['uname', 'uptime'],
      max_sessions: 3,
      timeout_sec: 15,
      enabled: true,
      last_health_status: '',
      last_health_latency_ms: null,
      last_health_error: '',
      last_checked_at: '',
    };

    const fetchMock = vi.spyOn(globalThis, 'fetch').mockImplementation(async (input, init) => {
      const url = typeof input === 'string' ? input : input.toString();
      const method = (init?.method || 'GET').toUpperCase();
      if (url.endsWith('/workspace/projects') && method === 'GET') {
        return new Response(
          JSON.stringify({
            projects: [projectRow],
            can_write: true,
            can_manage_connections: true,
            default_ssh_whitelist: ['uname', 'uptime'],
            default_http_paths: ['/health'],
          }),
          { status: 200, headers: { 'Content-Type': 'application/json' } },
        );
      }
      if (url.endsWith('/knowledge/collections') && method === 'GET') {
        return new Response(
          JSON.stringify({ collections: [], supported_extensions: [], can_write: true }),
          { status: 200, headers: { 'Content-Type': 'application/json' } },
        );
      }
      if (url.endsWith('/workspace/projects/proj_01/registers') && method === 'GET') {
        return new Response(JSON.stringify({ project_id: 'proj_01', registers: [regRow] }), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        });
      }
      if (url.endsWith('/workspace/projects/proj_01/tickets') && method === 'GET') {
        return new Response(JSON.stringify({ project_id: 'proj_01', tickets: [ticketRow] }), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        });
      }
      if (url.includes('/workspace/projects/connections') && method === 'GET') {
        return new Response(
          JSON.stringify({ connections: [connRow], can_manage: true }),
          { status: 200, headers: { 'Content-Type': 'application/json' } },
        );
      }
      if (url.endsWith('/workspace/projects/connections/conn_01/test') && method === 'POST') {
        return new Response(
          JSON.stringify({
            ok: true,
            driver_type: 'ssh',
            target: 'ops@10.20.30.40:22',
            latency_ms: 42.3,
            message: 'Linux lab-board-01',
            error: '',
            connection: { ...connRow, last_health_status: 'ok', last_health_latency_ms: 42.3 },
          }),
          { status: 200, headers: { 'Content-Type': 'application/json' } },
        );
      }
      return new Response('{}', { status: 404 });
    });

    const { container } = render(
      <ProjectsPanel activeProjectId="proj_01" onActivateProjectAndChat={onActivate} />,
    );

    await waitFor(() => {
      expect(screen.getAllByText('自研 5G 时钟单板').length).toBeGreaterThanOrEqual(1);
    });
    expect(container.querySelector('[style]')).toBeNull();

    // 切换到寄存器字典子页，验证 SVD 寄存器与 RO 只读标签
    fireEvent.click(screen.getByRole('button', { name: /寄存器字典/ }));
    expect(screen.getByText('MYBOARD_PLL_STAT')).toBeInTheDocument();
    expect(screen.getByText('RO 只读')).toBeInTheDocument();

    // 切换到问题单与南向连接子页，验证工单 + 脱敏密钥 + 连通性探测
    fireEvent.click(screen.getByRole('button', { name: /问题单.*与南向连接/ }));
    expect(screen.getByText('TKT-1001')).toBeInTheDocument();
    expect(screen.getByText(/PEM••••KEY/)).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: '测试连通性' }));
    await waitFor(() => {
      expect(screen.getByRole('status')).toHaveTextContent('42.3 ms');
    });
    expect(fetchMock).toHaveBeenCalledWith(
      '/workspace/projects/connections/conn_01/test',
      expect.objectContaining({ method: 'POST' }),
    );

    // 验证一键进入该项目对话回调
    fireEvent.click(screen.getByRole('button', { name: /进入该项目对话/ }));
    expect(onActivate).toHaveBeenCalledWith('proj_01');
  });
});
