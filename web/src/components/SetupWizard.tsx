import { useId, useState } from 'react';
import type {
  ModelProviderWritePayload,
  ProviderName,
  ProviderPreset,
  SetupInitializePayload,
  SetupStatusPayload,
} from '../types/api';

interface SetupWizardProps {
  setupStatus: SetupStatusPayload | null;
  onComplete: (payload: SetupInitializePayload) => Promise<void>;
  onEnterStudio?: () => void;
}

const FALLBACK_PRESETS: ProviderPreset[] = [
  {
    preset_id: 'ollama_local',
    label: '本地 Ollama（私有部署）',
    provider_type: 'local',
    base_url: 'http://127.0.0.1:11434/v1',
    default_model: 'qwen3:8b',
    models: ['qwen3:8b', 'qwen3:30b-a3b'],
    is_cloud: false,
    requires_api_key: false,
  },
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
  {
    preset_id: 'dashscope',
    label: '阿里云百炼 DashScope',
    provider_type: 'openai_compat',
    base_url: 'https://dashscope.aliyuncs.com/compatible-mode/v1',
    default_model: 'qwen-plus',
    models: ['qwen-plus', 'qwen-max'],
    is_cloud: true,
    requires_api_key: true,
  },
];

export function SetupWizard({ setupStatus, onComplete, onEnterStudio }: SetupWizardProps) {
  const formId = useId();
  const presets =
    setupStatus?.provider_presets && setupStatus.provider_presets.length > 0
      ? setupStatus.provider_presets
      : FALLBACK_PRESETS;

  const [orgName, setOrgName] = useState('BoardOps Engineering');
  const [username, setUsername] = useState('admin');
  const [displayName, setDisplayName] = useState('Platform Administrator');
  const [password, setPassword] = useState('');
  const [confirmPassword, setConfirmPassword] = useState('');

  const [configureProvider, setConfigureProvider] = useState(true);
  const [providerName, setProviderName] = useState(presets[0]?.label || '本地 Ollama');
  const [providerType, setProviderType] = useState<ProviderName>(
    presets[0]?.provider_type || 'local',
  );
  const [baseUrl, setBaseUrl] = useState(presets[0]?.base_url || 'http://127.0.0.1:11434/v1');
  const [apiKey, setApiKey] = useState('');
  const [defaultModel, setDefaultModel] = useState(presets[0]?.default_model || 'qwen3:8b');
  const [extraModels, setExtraModels] = useState((presets[0]?.models || ['qwen3:8b']).join(', '));

  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  if (setupStatus && !setupStatus.needs_setup) {
    return (
      <div className="min-h-screen w-screen bg-canvas flex items-center justify-center p-6">
        <div className="max-w-md w-full rounded-2xl border border-line bg-white p-8 shadow-xs space-y-4 text-center">
          <div className="inline-flex items-center justify-center px-3 py-1 rounded-full bg-emerald-50 text-emerald-700 text-xs font-medium">
            实例已完成初始化
          </div>
          <h1 className="text-lg font-semibold text-ink">BoardOps-Agent 已就绪</h1>
          <p className="text-xs text-muted leading-relaxed">
            首个平台管理员账号已建立，首启引导入口已自动永久锁定。请直接前往工作台登录使用。
          </p>
          <div className="pt-2 flex justify-center">
            <button
              type="button"
              onClick={() => {
                if (onEnterStudio) {
                  onEnterStudio();
                } else {
                  window.location.href = '/studio';
                }
              }}
              className="px-5 py-2 rounded-lg bg-ink hover:bg-slate-800 text-white text-xs font-semibold transition"
            >
              进入工作台
            </button>
          </div>
        </div>
      </div>
    );
  }

  const applyPreset = (preset: ProviderPreset) => {
    setProviderName(preset.label);
    setProviderType(preset.provider_type);
    setBaseUrl(preset.base_url);
    setDefaultModel(preset.default_model);
    setExtraModels(preset.models.join(', '));
  };

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    setError(null);
    if (password.length < 12) {
      setError('管理员密码长度不得少于 12 位。');
      return;
    }
    if (password !== confirmPassword) {
      setError('两次输入的密码不一致。');
      return;
    }

    let initialProvider: ModelProviderWritePayload | null = null;
    if (configureProvider) {
      if (!defaultModel.trim()) {
        setError('请填写默认模型 ID，或取消勾选「同步接入首个模型供应商」。');
        return;
      }
      const parsedModels = extraModels
        .split(',')
        .map((m) => m.trim())
        .filter(Boolean);
      initialProvider = {
        name: providerName.trim() || 'Default Model Provider',
        provider_type: providerType,
        base_url: baseUrl.trim(),
        api_key: apiKey.trim(),
        default_model: defaultModel.trim(),
        models: parsedModels.length > 0 ? parsedModels : [defaultModel.trim()],
        is_default: true,
        is_cloud: providerType !== 'local',
        enabled: true,
      };
    }

    setSubmitting(true);
    try {
      await onComplete({
        org_name: orgName.trim() || 'BoardOps Engineering',
        username: username.trim(),
        display_name: displayName.trim() || 'Platform Administrator',
        password,
        initial_provider: initialProvider,
      });
    } catch (err) {
      setError(err instanceof Error ? err.message : '初始化失败，请检查表单项后重试。');
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <div className="min-h-screen w-screen overflow-y-auto bg-canvas py-10 px-4">
      <div className="max-w-3xl mx-auto space-y-6">
        <div className="space-y-1.5">
          <div className="inline-flex items-center gap-2 px-2.5 py-1 rounded-full bg-slate-100 text-slate-700 text-xs font-medium">
            <span>零配置首启向导</span>
            <span aria-hidden="true">·</span>
            <span>自动高熵密钥已就绪</span>
          </div>
          <h1 className="text-2xl font-semibold tracking-tight text-ink">
            欢迎部署 BoardOps-Agent
          </h1>
          <p className="text-xs text-muted leading-relaxed">
            无需手动编辑 .env 文件。完成下方初始化后，将原子创建首个平台管理员并永久锁定首启接口；所有模型 API Key 均在服务端经 HKDF + AES-256-GCM 信封加密落库。
          </p>
        </div>

        <form onSubmit={(e) => void handleSubmit(e)} className="space-y-5">
          <section className="rounded-2xl border border-line bg-white p-6 space-y-4 shadow-xs">
            <div>
              <h2 className="text-sm font-semibold text-ink">1. 创建组织与首个平台管理员</h2>
              <p className="text-xs text-muted mt-0.5">
                密码要求至少 12 位并包含字母、数字或符号中的至少两种组合。
              </p>
            </div>

            <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
              <div className="space-y-1">
                <label htmlFor={`${formId}-org`} className="block text-xs font-medium text-ink">
                  组织 / 团队名称
                </label>
                <input
                  id={`${formId}-org`}
                  type="text"
                  required
                  value={orgName}
                  onChange={(e) => setOrgName(e.target.value)}
                  placeholder="例如：研发效能与运维平台组"
                  className="w-full rounded-lg border border-line px-3 py-2 text-xs text-ink focus:outline-none focus:ring-2 focus:ring-slate-300"
                />
              </div>

              <div className="space-y-1">
                <label htmlFor={`${formId}-user`} className="block text-xs font-medium text-ink">
                  管理员用户名
                </label>
                <input
                  id={`${formId}-user`}
                  type="text"
                  required
                  minLength={3}
                  maxLength={64}
                  autoComplete="username"
                  value={username}
                  onChange={(e) => setUsername(e.target.value)}
                  className="w-full rounded-lg border border-line px-3 py-2 text-xs text-ink focus:outline-none focus:ring-2 focus:ring-slate-300"
                />
              </div>

              <div className="space-y-1 md:col-span-2">
                <label htmlFor={`${formId}-disp`} className="block text-xs font-medium text-ink">
                  显示名称
                </label>
                <input
                  id={`${formId}-disp`}
                  type="text"
                  value={displayName}
                  onChange={(e) => setDisplayName(e.target.value)}
                  className="w-full rounded-lg border border-line px-3 py-2 text-xs text-ink focus:outline-none focus:ring-2 focus:ring-slate-300"
                />
              </div>

              <div className="space-y-1">
                <label htmlFor={`${formId}-pw`} className="block text-xs font-medium text-ink">
                  管理员密码（≥12 位）
                </label>
                <input
                  id={`${formId}-pw`}
                  type="password"
                  required
                  minLength={12}
                  autoComplete="new-password"
                  value={password}
                  onChange={(e) => setPassword(e.target.value)}
                  placeholder="至少 12 位强密码"
                  className="w-full rounded-lg border border-line px-3 py-2 text-xs text-ink focus:outline-none focus:ring-2 focus:ring-slate-300"
                />
              </div>

              <div className="space-y-1">
                <label htmlFor={`${formId}-pw2`} className="block text-xs font-medium text-ink">
                  确认密码
                </label>
                <input
                  id={`${formId}-pw2`}
                  type="password"
                  required
                  minLength={12}
                  autoComplete="new-password"
                  value={confirmPassword}
                  onChange={(e) => setConfirmPassword(e.target.value)}
                  placeholder="再次输入密码"
                  className="w-full rounded-lg border border-line px-3 py-2 text-xs text-ink focus:outline-none focus:ring-2 focus:ring-slate-300"
                />
              </div>
            </div>
          </section>

          <section className="rounded-2xl border border-line bg-white p-6 space-y-4 shadow-xs">
            <div className="flex items-start justify-between gap-3">
              <div>
                <h2 className="text-sm font-semibold text-ink">2. 接入首个大模型供应商（可选）</h2>
                <p className="text-xs text-muted mt-0.5">
                  支持本地 Ollama/vLLM 或 DeepSeek/百炼/MiniMax/OpenAI/Gemini，登录后可随时热修改并一键测通。
                </p>
              </div>
              <label className="inline-flex items-center gap-2 text-xs font-medium text-ink cursor-pointer shrink-0">
                <input
                  type="checkbox"
                  checked={configureProvider}
                  onChange={(e) => setConfigureProvider(e.target.checked)}
                  className="rounded border-line"
                />
                同步配置
              </label>
            </div>

            {configureProvider && (
              <div className="space-y-4 pt-1">
                <div className="flex flex-wrap gap-1.5">
                  {presets.map((preset) => (
                    <button
                      key={preset.preset_id}
                      type="button"
                      onClick={() => applyPreset(preset)}
                      className="px-2.5 py-1 rounded-lg border border-line bg-slate-50 hover:bg-slate-100 text-xs text-ink transition"
                    >
                      {preset.label}
                    </button>
                  ))}
                </div>

                <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
                  <div className="space-y-1">
                    <label
                      htmlFor={`${formId}-pname`}
                      className="block text-xs font-medium text-ink"
                    >
                      供应商显示名
                    </label>
                    <input
                      id={`${formId}-pname`}
                      type="text"
                      value={providerName}
                      onChange={(e) => setProviderName(e.target.value)}
                      className="w-full rounded-lg border border-line px-3 py-2 text-xs text-ink"
                    />
                  </div>

                  <div className="space-y-1">
                    <label
                      htmlFor={`${formId}-ptype`}
                      className="block text-xs font-medium text-ink"
                    >
                      协议与数据主权类型
                    </label>
                    <select
                      id={`${formId}-ptype`}
                      value={providerType}
                      onChange={(e) => setProviderType(e.target.value as ProviderName)}
                      className="w-full rounded-lg border border-line px-3 py-2 text-xs text-ink bg-white"
                    >
                      <option value="local">本地私有部署 (Ollama / vLLM · L2 涉密安全)</option>
                      <option value="openai_compat">OpenAI 兼容云端 (DeepSeek / 百炼 / OpenAI)</option>
                      <option value="minimax">MiniMax OpenAI 兼容 API</option>
                      <option value="gemini">Google Gemini API</option>
                    </select>
                  </div>

                  <div className="space-y-1 md:col-span-2">
                    <label
                      htmlFor={`${formId}-url`}
                      className="block text-xs font-medium text-ink"
                    >
                      Base URL
                    </label>
                    <input
                      id={`${formId}-url`}
                      type="url"
                      value={baseUrl}
                      onChange={(e) => setBaseUrl(e.target.value)}
                      placeholder="https://api.deepseek.com/v1"
                      className="w-full rounded-lg border border-line px-3 py-2 text-xs font-mono text-ink"
                    />
                  </div>

                  <div className="space-y-1">
                    <label
                      htmlFor={`${formId}-key`}
                      className="block text-xs font-medium text-ink"
                    >
                      API Key（本地 Ollama 可留空）
                    </label>
                    <input
                      id={`${formId}-key`}
                      type="password"
                      autoComplete="off"
                      value={apiKey}
                      onChange={(e) => setApiKey(e.target.value)}
                      placeholder="sk-..."
                      className="w-full rounded-lg border border-line px-3 py-2 text-xs font-mono text-ink"
                    />
                  </div>

                  <div className="space-y-1">
                    <label
                      htmlFor={`${formId}-model`}
                      className="block text-xs font-medium text-ink"
                    >
                      默认模型 ID
                    </label>
                    <input
                      id={`${formId}-model`}
                      type="text"
                      value={defaultModel}
                      onChange={(e) => setDefaultModel(e.target.value)}
                      placeholder="deepseek-chat / qwen3:8b"
                      className="w-full rounded-lg border border-line px-3 py-2 text-xs font-mono text-ink"
                    />
                  </div>

                  <div className="space-y-1 md:col-span-2">
                    <label
                      htmlFor={`${formId}-models`}
                      className="block text-xs font-medium text-ink"
                    >
                      可选模型列表（英文逗号分隔）
                    </label>
                    <input
                      id={`${formId}-models`}
                      type="text"
                      value={extraModels}
                      onChange={(e) => setExtraModels(e.target.value)}
                      placeholder="deepseek-chat, deepseek-reasoner"
                      className="w-full rounded-lg border border-line px-3 py-2 text-xs font-mono text-ink"
                    />
                  </div>
                </div>
              </div>
            )}
          </section>

          {error && (
            <div
              role="alert"
              className="rounded-xl border border-rose-200 bg-rose-50 px-4 py-3 text-xs text-rose-700"
            >
              {error}
            </div>
          )}

          <div className="flex items-center justify-end gap-3">
            <button
              type="submit"
              disabled={submitting}
              className="px-5 py-2.5 rounded-xl bg-ink hover:bg-slate-800 disabled:opacity-50 text-white text-xs font-semibold transition"
            >
              {submitting ? '正在原子初始化实例…' : '完成初始化并进入工作台'}
            </button>
          </div>
        </form>
      </div>
    </div>
  );
}
