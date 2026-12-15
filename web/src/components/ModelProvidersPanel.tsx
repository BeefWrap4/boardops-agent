import { useCallback, useEffect, useId, useRef, useState } from 'react';
import { ApiError, boardopsApi } from '../api/client';
import type {
  ModelProviderRecord,
  ModelProviderTestResult,
  ModelProvidersListPayload,
  ProviderName,
  ProviderPreset,
} from '../types/api';

interface ModelProvidersPanelProps {
  onProvidersChanged?: () => void;
}

export function ModelProvidersPanel({ onProvidersChanged }: ModelProvidersPanelProps) {
  const formId = useId();
  const deleteDialogRef = useRef<HTMLDialogElement | null>(null);

  const [data, setData] = useState<ModelProvidersListPayload | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [statusNotice, setStatusNotice] = useState<string | null>(null);

  const [editingId, setEditingId] = useState<string | null>(null);
  const [name, setName] = useState('');
  const [providerType, setProviderType] = useState<ProviderName>('openai_compat');
  const [baseUrl, setBaseUrl] = useState('');
  const [apiKey, setApiKey] = useState('');
  const [defaultModel, setDefaultModel] = useState('');
  const [modelsText, setModelsText] = useState('');
  const [isDefault, setIsDefault] = useState(true);
  const [saving, setSaving] = useState(false);

  const [testingId, setTestingId] = useState<string | null>(null);
  const [testResults, setTestResults] = useState<Record<string, ModelProviderTestResult>>({});
  const [pendingDelete, setPendingDelete] = useState<ModelProviderRecord | null>(null);

  const loadProviders = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const payload = await boardopsApi.listModelProviders();
      setData(payload);
    } catch (err) {
      if (err instanceof ApiError && err.status === 403) {
        setError('模型供应商管理仅对管理员（oncall_admin / platform_admin）开放。');
      } else {
        setError(err instanceof Error ? err.message : '加载模型供应商列表失败。');
      }
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void loadProviders();
  }, [loadProviders]);

  useEffect(() => {
    const dlg = deleteDialogRef.current;
    if (!dlg) {
      return;
    }
    if (pendingDelete && !dlg.open) {
      dlg.showModal();
    } else if (!pendingDelete && dlg.open) {
      dlg.close();
    }
  }, [pendingDelete]);

  const resetForm = () => {
    setEditingId(null);
    setName('');
    setProviderType('openai_compat');
    setBaseUrl('');
    setApiKey('');
    setDefaultModel('');
    setModelsText('');
    setIsDefault(true);
  };

  const applyPreset = (preset: ProviderPreset) => {
    setEditingId(null);
    setName(preset.label);
    setProviderType(preset.provider_type);
    setBaseUrl(preset.base_url);
    setApiKey('');
    setDefaultModel(preset.default_model);
    setModelsText(preset.models.join(', '));
    setIsDefault((data?.providers.length ?? 0) === 0);
  };

  const startEdit = (item: ModelProviderRecord) => {
    setEditingId(item.provider_id);
    setName(item.name);
    setProviderType(item.provider_type);
    setBaseUrl(item.base_url);
    setApiKey('');
    setDefaultModel(item.default_model);
    setModelsText(item.models.join(', '));
    setIsDefault(item.is_default);
    setStatusNotice(`正在编辑「${item.name}」（API Key 留空则保持原加密密钥不变）`);
  };

  const handleSave = async (e: React.FormEvent) => {
    e.preventDefault();
    setSaving(true);
    setError(null);
    setStatusNotice(null);
    const parsedModels = modelsText
      .split(',')
      .map((s) => s.trim())
      .filter(Boolean);
    const effDefault = defaultModel.trim() || parsedModels[0] || '';
    try {
      if (editingId) {
        await boardopsApi.updateModelProvider(editingId, {
          name: name.trim(),
          provider_type: providerType,
          base_url: baseUrl.trim(),
          api_key: apiKey.trim() || undefined,
          models: parsedModels.length > 0 ? parsedModels : [effDefault],
          default_model: effDefault,
          is_default: isDefault,
          is_cloud: providerType !== 'local',
        });
        setStatusNotice(`已热更新模型供应商「${name.trim()}」，连接池已自动重载。`);
      } else {
        await boardopsApi.createModelProvider({
          name: name.trim(),
          provider_type: providerType,
          base_url: baseUrl.trim(),
          api_key: apiKey.trim(),
          models: parsedModels.length > 0 ? parsedModels : [effDefault],
          default_model: effDefault,
          is_default: isDefault,
          is_cloud: providerType !== 'local',
          enabled: true,
        });
        setStatusNotice(`已加密接入模型供应商「${name.trim()}」，立即可在对话台选用。`);
      }
      resetForm();
      await loadProviders();
      onProvidersChanged?.();
    } catch (err) {
      setError(err instanceof Error ? err.message : '保存模型供应商失败。');
    } finally {
      setSaving(false);
    }
  };

  const handleTest = async (providerId: string) => {
    setTestingId(providerId);
    setError(null);
    setStatusNotice(null);
    try {
      const res = await boardopsApi.testModelProvider(providerId);
      setTestResults((prev) => ({ ...prev, [providerId]: res }));
      if (res.ok) {
        setStatusNotice(
          `连通性测试通过（${res.latency_ms} ms，发现 ${res.discovered_models.length} 个模型）。`,
        );
      } else {
        setError(`连通性测试失败：${res.error || `HTTP ${res.status_code}`}`);
      }
      await loadProviders();
    } catch (err) {
      setError(err instanceof Error ? err.message : '连通性探测请求失败。');
    } finally {
      setTestingId(null);
    }
  };

  const handleSyncDiscoveredModels = async (item: ModelProviderRecord, discovered: string[]) => {
    if (discovered.length === 0) {
      return;
    }
    const merged = Array.from(new Set([item.default_model, ...discovered.slice(0, 16)])).filter(
      Boolean,
    );
    try {
      await boardopsApi.updateModelProvider(item.provider_id, {
        models: merged,
        default_model: item.default_model || merged[0],
      });
      setStatusNotice(`已将 ${merged.length} 个探测到的模型同步至「${item.name}」。`);
      await loadProviders();
      onProvidersChanged?.();
    } catch (err) {
      setError(err instanceof Error ? err.message : '同步模型列表失败。');
    }
  };

  const handleSetDefault = async (item: ModelProviderRecord) => {
    try {
      await boardopsApi.updateModelProvider(item.provider_id, {
        is_default: true,
        enabled: true,
      });
      setStatusNotice(`已将「${item.name}」设为租户默认模型供应商。`);
      await loadProviders();
      onProvidersChanged?.();
    } catch (err) {
      setError(err instanceof Error ? err.message : '切换默认供应商失败。');
    }
  };

  const handleToggleEnabled = async (item: ModelProviderRecord) => {
    try {
      await boardopsApi.updateModelProvider(item.provider_id, { enabled: !item.enabled });
      await loadProviders();
      onProvidersChanged?.();
    } catch (err) {
      setError(err instanceof Error ? err.message : '切换启用状态失败。');
    }
  };

  const confirmDelete = async () => {
    if (!pendingDelete) {
      return;
    }
    try {
      await boardopsApi.deleteModelProvider(pendingDelete.provider_id);
      setStatusNotice(`已移除模型供应商「${pendingDelete.name}」。`);
      setPendingDelete(null);
      await loadProviders();
      onProvidersChanged?.();
    } catch (err) {
      setError(err instanceof Error ? err.message : '删除供应商失败。');
      setPendingDelete(null);
    }
  };

  return (
    <div className="h-full overflow-y-auto p-6">
      <div className="max-w-5xl mx-auto space-y-6">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div>
            <h2 className="text-base font-semibold text-ink">动态模型供应商注册表（热重载）</h2>
            <p className="text-xs text-muted mt-0.5">
              无需修改 .env 或重启服务。所有 API Key 经 HKDF + AES-256-GCM 租户绑定加密存库，本地私有模型与 L2 涉密主权路由无缝协同。
            </p>
          </div>
          {data && (
            <div className="rounded-xl border border-line bg-white px-3 py-1.5 text-xs text-muted">
              当前生效默认：
              <span className="font-mono font-semibold text-ink ml-1">
                {data.effective_default_provider}:{data.effective_default_model}
              </span>
            </div>
          )}
        </div>

        {statusNotice && (
          <div
            role="status"
            aria-live="polite"
            className="rounded-xl border border-emerald-200 bg-emerald-50 px-4 py-2.5 text-xs text-emerald-800"
          >
            {statusNotice}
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

        {loading ? (
          <div className="rounded-2xl border border-line bg-white p-6 text-xs text-muted">
            正在加载模型供应商配置…
          </div>
        ) : (
          <div className="grid grid-cols-1 lg:grid-cols-12 gap-5 items-start">
            <section className="lg:col-span-7 space-y-3">
              <div className="flex items-center justify-between">
                <h3 className="text-xs font-semibold uppercase tracking-wide text-muted">
                  已接入供应商（{data?.providers.length ?? 0}）
                </h3>
              </div>

              {!data || data.providers.length === 0 ? (
                <div className="rounded-2xl border border-dashed border-line bg-white p-6 text-center space-y-2">
                  <p className="text-xs font-medium text-ink">尚未配置动态模型供应商</p>
                  <p className="text-xs text-muted">
                    在右侧选择预设（本地 Ollama、内网 vLLM、DeepSeek、百炼、MiniMax、Gemini）一键添加即可热生效。
                  </p>
                </div>
              ) : (
                data.providers.map((item) => {
                  const testRes = testResults[item.provider_id];
                  const healthOk = item.last_test_status === 'ok';
                  const healthErr = item.last_test_status === 'error';
                  return (
                    <article
                      key={item.provider_id}
                      className="rounded-2xl border border-line bg-white p-4 space-y-3 shadow-xs"
                    >
                      <div className="flex flex-wrap items-start justify-between gap-2">
                        <div className="space-y-1 min-w-0">
                          <div className="flex flex-wrap items-center gap-1.5">
                            <span className="text-sm font-semibold text-ink">{item.name}</span>
                            {item.is_default && (
                              <span className="px-2 py-0.5 rounded-full bg-slate-900 text-white text-[11px] font-medium">
                                默认
                              </span>
                            )}
                            <span
                              className={`px-2 py-0.5 rounded-full text-[11px] font-medium ${
                                item.is_cloud
                                  ? 'bg-sky-50 text-sky-700'
                                  : 'bg-emerald-50 text-emerald-700'
                              }`}
                            >
                              {item.is_cloud ? '云端 · 自动 DLP 脱敏' : '本地私有 · L2 安全'}
                            </span>
                            {!item.enabled && (
                              <span className="px-2 py-0.5 rounded-full bg-slate-100 text-slate-500 text-[11px]">
                                已停用
                              </span>
                            )}
                          </div>
                          <div className="text-xs font-mono text-muted truncate">
                            {item.base_url || '(Gemini 默认端点)'}
                          </div>
                        </div>

                        <div className="text-right text-[11px] shrink-0">
                          {healthOk ? (
                            <span className="inline-flex items-center px-2 py-0.5 rounded-full bg-emerald-50 text-emerald-700 font-medium">
                              已连通
                              {item.last_test_latency_ms !== null
                                ? ` · ${item.last_test_latency_ms}ms`
                                : ''}
                            </span>
                          ) : healthErr ? (
                            <span className="inline-flex items-center px-2 py-0.5 rounded-full bg-rose-50 text-rose-700 font-medium">
                              探测异常
                            </span>
                          ) : (
                            <span className="inline-flex items-center px-2 py-0.5 rounded-full bg-slate-100 text-slate-600">
                              未探测
                            </span>
                          )}
                        </div>
                      </div>

                      <div className="flex flex-wrap items-center gap-x-4 gap-y-1 text-xs text-muted">
                        <span>
                          默认模型：<code className="text-ink font-medium">{item.default_model}</code>
                        </span>
                        <span>
                          密钥：
                          <code className="text-ink">
                            {item.has_api_key ? item.api_key_masked || '已加密' : '无'}
                          </code>
                        </span>
                      </div>

                      <div className="flex flex-wrap gap-1.5">
                        {item.models.map((m) => (
                          <span
                            key={m}
                            className="px-2 py-0.5 rounded-md bg-slate-100 text-slate-700 font-mono text-[11px]"
                          >
                            {m}
                          </span>
                        ))}
                      </div>

                      {item.last_test_error && (
                        <div className="rounded-lg bg-rose-50 px-3 py-1.5 text-[11px] text-rose-700 break-all">
                          {item.last_test_error}
                        </div>
                      )}

                      {testRes && testRes.ok && testRes.discovered_models.length > 0 && (
                        <div className="rounded-lg border border-emerald-200 bg-emerald-50/70 px-3 py-2 flex flex-wrap items-center justify-between gap-2 text-xs">
                          <span className="text-emerald-800">
                            探测到 {testRes.discovered_models.length} 个远程模型（如{' '}
                            <code>{testRes.discovered_models.slice(0, 3).join(', ')}</code>）
                          </span>
                          {data.can_manage && (
                            <button
                              type="button"
                              onClick={() =>
                                void handleSyncDiscoveredModels(item, testRes.discovered_models)
                              }
                              className="px-2.5 py-1 rounded-md bg-emerald-700 hover:bg-emerald-800 text-white text-[11px] font-medium"
                            >
                              同步模型清单
                            </button>
                          )}
                        </div>
                      )}

                      {data.can_manage && (
                        <div className="pt-2 border-t border-line flex flex-wrap items-center gap-2">
                          <button
                            type="button"
                            disabled={testingId === item.provider_id}
                            onClick={() => void handleTest(item.provider_id)}
                            className="px-3 py-1 rounded-lg border border-line hover:bg-slate-50 text-xs font-medium text-ink disabled:opacity-50"
                          >
                            {testingId === item.provider_id ? '探测中…' : '测试连通性'}
                          </button>
                          {!item.is_default && (
                            <button
                              type="button"
                              onClick={() => void handleSetDefault(item)}
                              className="px-3 py-1 rounded-lg border border-line hover:bg-slate-50 text-xs text-ink"
                            >
                              设为默认
                            </button>
                          )}
                          <button
                            type="button"
                            onClick={() => startEdit(item)}
                            className="px-3 py-1 rounded-lg border border-line hover:bg-slate-50 text-xs text-ink"
                          >
                            编辑
                          </button>
                          <button
                            type="button"
                            onClick={() => void handleToggleEnabled(item)}
                            className="px-3 py-1 rounded-lg border border-line hover:bg-slate-50 text-xs text-muted"
                          >
                            {item.enabled ? '停用' : '启用'}
                          </button>
                          <button
                            type="button"
                            onClick={() => setPendingDelete(item)}
                            className="ml-auto px-3 py-1 rounded-lg border border-rose-200 hover:bg-rose-50 text-xs text-rose-700"
                          >
                            删除
                          </button>
                        </div>
                      )}
                    </article>
                  );
                })
              )}
            </section>

            {data?.can_manage && (
              <section className="lg:col-span-5 rounded-2xl border border-line bg-white p-5 space-y-4 shadow-xs">
                <div className="flex items-center justify-between gap-2">
                  <h3 className="text-sm font-semibold text-ink">
                    {editingId ? '编辑模型供应商' : '新增模型供应商'}
                  </h3>
                  {editingId && (
                    <button
                      type="button"
                      onClick={resetForm}
                      className="text-xs text-muted hover:text-ink underline"
                    >
                      取消编辑
                    </button>
                  )}
                </div>

                {!editingId && data.presets.length > 0 && (
                  <div className="space-y-1.5">
                    <div className="text-[11px] font-medium text-muted">快速填充常用预设</div>
                    <div className="flex flex-wrap gap-1.5">
                      {data.presets.map((preset) => (
                        <button
                          key={preset.preset_id}
                          type="button"
                          onClick={() => applyPreset(preset)}
                          className="px-2 py-1 rounded-lg border border-line bg-slate-50 hover:bg-slate-100 text-[11px] text-ink transition"
                        >
                          {preset.label}
                        </button>
                      ))}
                    </div>
                  </div>
                )}

                <form onSubmit={(e) => void handleSave(e)} className="space-y-3">
                  <div className="space-y-1">
                    <label htmlFor={`${formId}-name`} className="block text-xs font-medium text-ink">
                      显示名称
                    </label>
                    <input
                      id={`${formId}-name`}
                      type="text"
                      required
                      value={name}
                      onChange={(e) => setName(e.target.value)}
                      placeholder="例如：DeepSeek 研发通道"
                      className="w-full rounded-lg border border-line px-3 py-1.5 text-xs text-ink"
                    />
                  </div>

                  <div className="space-y-1">
                    <label htmlFor={`${formId}-type`} className="block text-xs font-medium text-ink">
                      协议类型
                    </label>
                    <select
                      id={`${formId}-type`}
                      value={providerType}
                      onChange={(e) => setProviderType(e.target.value as ProviderName)}
                      className="w-full rounded-lg border border-line px-3 py-1.5 text-xs text-ink bg-white"
                    >
                      <option value="openai_compat">OpenAI 兼容云端 (DeepSeek / 百炼 / OpenAI)</option>
                      <option value="local">本地私有部署 (Ollama / vLLM)</option>
                      <option value="minimax">MiniMax OpenAI 兼容</option>
                      <option value="gemini">Google Gemini API</option>
                    </select>
                  </div>

                  <div className="space-y-1">
                    <label htmlFor={`${formId}-url`} className="block text-xs font-medium text-ink">
                      Base URL
                    </label>
                    <input
                      id={`${formId}-url`}
                      type="url"
                      required={providerType !== 'gemini'}
                      value={baseUrl}
                      onChange={(e) => setBaseUrl(e.target.value)}
                      placeholder="https://api.deepseek.com/v1"
                      className="w-full rounded-lg border border-line px-3 py-1.5 text-xs font-mono text-ink"
                    />
                  </div>

                  <div className="space-y-1">
                    <label htmlFor={`${formId}-key`} className="block text-xs font-medium text-ink">
                      API Key {editingId ? '（留空则保留原密文）' : '（本地可留空）'}
                    </label>
                    <input
                      id={`${formId}-key`}
                      type="password"
                      autoComplete="off"
                      value={apiKey}
                      onChange={(e) => setApiKey(e.target.value)}
                      placeholder={editingId ? '••••••••（留空不修改）' : 'sk-...'}
                      className="w-full rounded-lg border border-line px-3 py-1.5 text-xs font-mono text-ink"
                    />
                  </div>

                  <div className="space-y-1">
                    <label htmlFor={`${formId}-dm`} className="block text-xs font-medium text-ink">
                      默认模型 ID
                    </label>
                    <input
                      id={`${formId}-dm`}
                      type="text"
                      required
                      value={defaultModel}
                      onChange={(e) => setDefaultModel(e.target.value)}
                      placeholder="deepseek-chat"
                      className="w-full rounded-lg border border-line px-3 py-1.5 text-xs font-mono text-ink"
                    />
                  </div>

                  <div className="space-y-1">
                    <label htmlFor={`${formId}-ms`} className="block text-xs font-medium text-ink">
                      可用模型清单（逗号分隔）
                    </label>
                    <input
                      id={`${formId}-ms`}
                      type="text"
                      value={modelsText}
                      onChange={(e) => setModelsText(e.target.value)}
                      placeholder="deepseek-chat, deepseek-reasoner"
                      className="w-full rounded-lg border border-line px-3 py-1.5 text-xs font-mono text-ink"
                    />
                  </div>

                  <label className="inline-flex items-center gap-2 text-xs text-ink cursor-pointer">
                    <input
                      type="checkbox"
                      checked={isDefault}
                      onChange={(e) => setIsDefault(e.target.checked)}
                    />
                    设为当前租户默认模型供应商
                  </label>

                  <button
                    type="submit"
                    disabled={saving}
                    className="w-full py-2 rounded-lg bg-ink hover:bg-slate-800 disabled:opacity-50 text-white text-xs font-semibold transition"
                  >
                    {saving ? '保存中…' : editingId ? '保存修改并热重载' : '加密保存并立即生效'}
                  </button>
                </form>
              </section>
            )}
          </div>
        )}
      </div>

      <dialog
        ref={deleteDialogRef}
        onCancel={(e) => {
          e.preventDefault();
          setPendingDelete(null);
        }}
        className="rounded-2xl border border-line p-6 max-w-sm w-full shadow-xl backdrop:bg-slate-900/35"
      >
        <h3 className="text-sm font-semibold text-ink">确认删除模型供应商？</h3>
        <p className="text-xs text-muted mt-2 leading-relaxed">
          将永久移除「{pendingDelete?.name}」及其加密凭据，并立即释放对应模型连接池。
        </p>
        <div className="mt-5 flex justify-end gap-2">
          <button
            type="button"
            onClick={() => setPendingDelete(null)}
            className="px-3.5 py-1.5 rounded-lg border border-line text-xs text-ink hover:bg-slate-50"
          >
            取消
          </button>
          <button
            type="button"
            onClick={() => void confirmDelete()}
            className="px-3.5 py-1.5 rounded-lg bg-rose-600 hover:bg-rose-700 text-white text-xs font-semibold"
          >
            确认删除
          </button>
        </div>
      </dialog>
    </div>
  );
}
