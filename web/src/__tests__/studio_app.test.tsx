import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { DifyBridgePanel } from '../components/DifyBridgePanel';
import { PluginSettingsPanel } from '../components/PluginSettingsPanel';
import type { PluginsCatalogPayload } from '../types/api';

describe('BoardOps Studio React + TS components', () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it('renders Dify bridge metadata and executes live External Knowledge retrieval', async () => {
    const fetchMock = vi.spyOn(globalThis, 'fetch').mockImplementation(async (input) => {
      const url = typeof input === 'string' ? input : input.toString();
      if (url.endsWith('/integrations/dify/knowledge-bases')) {
        return new Response(
          JSON.stringify({
            endpoint_path: '/integrations/dify/retrieval',
            caller: {
              username: 'rf_eng',
              role: 'engineer',
              dept: 'rf_hw',
              tenant_id: 'default',
              security_clearance: 2,
            },
            knowledge_bases: [
              {
                knowledge_id: 'boardops-all',
                display_name: '全量知识库',
                description: 'All docs',
                doc_types: ['*'],
                default_use_reranker: true,
              },
            ],
          }),
          { status: 200, headers: { 'Content-Type': 'application/json' } },
        );
      }
      if (url.endsWith('/integrations/dify/workflow-dsl')) {
        return new Response(
          JSON.stringify({
            filename: 'boardops_triage_chatflow.yml',
            format: 'dify-dsl-v0.1.5',
            mode: 'advanced-chat',
            available: true,
            yaml: 'kind: app\nversion: 0.1.5\n',
            knowledge_bases: [],
            routing_boundary: [
              {
                scenario: '主备区换包',
                recommended_tier: 'Tier 2 · BoardOps HITL',
                reason: '禁写 Active 主区',
                write_allowed: true,
                entry_endpoint: 'POST /chat/sessions/{session_id}/approve',
              },
            ],
          }),
          { status: 200, headers: { 'Content-Type': 'application/json' } },
        );
      }
      if (url.endsWith('/integrations/dify/openapi.json')) {
        return new Response(JSON.stringify({ openapi: '3.1.0', paths: {} }), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        });
      }
      if (url.endsWith('/integrations/dify/retrieval')) {
        return new Response(
          JSON.stringify({
            records: [
              {
                title: 'ti_ina228.pdf (P.29)',
                score: 0.9125,
                content: 'DIAG_ALRT register 0x0B monitors alert flags.',
                metadata: { security_level: 0, doc_type: 'datasheet_pdf' },
              },
            ],
          }),
          { status: 200, headers: { 'Content-Type': 'application/json' } },
        );
      }
      return new Response('{}', { status: 404 });
    });

    render(<DifyBridgePanel />);

    await waitFor(() => {
      expect(screen.getByText(/rf_eng/)).toBeInTheDocument();
      expect(screen.getByText('主备区换包')).toBeInTheDocument();
    });

    fireEvent.click(screen.getByRole('button', { name: '执行 ACL 检索' }));

    await waitFor(() => {
      expect(screen.getByText('ti_ina228.pdf (P.29)')).toBeInTheDocument();
      expect(screen.getByText(/score=0.9125/)).toBeInTheDocument();
    });
    expect(fetchMock).toHaveBeenCalledWith(
      '/integrations/dify/retrieval',
      expect.objectContaining({ method: 'POST' }),
    );
  });

  it('surfaces 409 optimistic lock conflict banner when plugin settings revision is stale', async () => {
    vi.spyOn(globalThis, 'fetch').mockResolvedValueOnce(
      new Response(JSON.stringify({ detail: '插件配置已被其他窗口修改' }), {
        status: 409,
        headers: { 'Content-Type': 'application/json' },
      }),
    );

    const catalog: PluginsCatalogPayload = {
      plugins: [
        {
          name: 'boardops-rag',
          version: '5.3.0',
          description: '只读知识库插件',
          access_mode: 'read-only',
          permitted: true,
          tool_descriptors: [
            {
              full_name: 'boardops-rag__search_docs',
              short_name: 'search_docs',
              description: 'search',
              risk_level: 'read',
              requires_approval: false,
              is_write: false,
              timeout_sec: 30,
            },
          ],
        },
      ],
      default_enabled: ['boardops-rag'],
      disabled_tools: [],
      plugin_configs: {},
      settings_revision: 3,
    };

    const reloadSpy = vi.fn(async () => undefined);
    render(<PluginSettingsPanel catalog={catalog} onReloadCatalog={reloadSpy} />);

    fireEvent.click(screen.getByRole('button', { name: /保存配置/ }));

    await waitFor(() => {
      expect(screen.getByRole('alert')).toHaveTextContent('409 乐观锁冲突');
    });
  });
});
