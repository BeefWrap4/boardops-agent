import { useEffect, useState } from 'react';
import { ApiError, boardopsApi } from '../api/client';
import type { PluginsCatalogPayload } from '../types/api';

interface PluginSettingsPanelProps {
  catalog: PluginsCatalogPayload | null;
  onReloadCatalog: () => Promise<void>;
}

export function PluginSettingsPanel({ catalog, onReloadCatalog }: PluginSettingsPanelProps) {
  const [enabledPlugins, setEnabledPlugins] = useState<string[]>([]);
  const [disabledTools, setDisabledTools] = useState<string[]>([]);
  const [revision, setRevision] = useState<number>(0);
  const [saving, setSaving] = useState(false);
  const [statusMsg, setStatusMsg] = useState<string | null>(null);
  const [conflictMsg, setConflictMsg] = useState<string | null>(null);

  useEffect(() => {
    if (!catalog) {
      return;
    }
    setEnabledPlugins(catalog.default_enabled || []);
    setDisabledTools(catalog.disabled_tools || []);
    setRevision(catalog.settings_revision || 0);
  }, [catalog]);

  if (!catalog) {
    return <div className="p-8 text-xs text-muted">正在加载插件与工具权限矩阵…</div>;
  }

  const togglePlugin = (name: string) => {
    setConflictMsg(null);
    setStatusMsg(null);
    setEnabledPlugins((prev) =>
      prev.includes(name) ? prev.filter((item) => item !== name) : [...prev, name],
    );
  };

  const toggleTool = (fullName: string) => {
    setConflictMsg(null);
    setStatusMsg(null);
    setDisabledTools((prev) =>
      prev.includes(fullName) ? prev.filter((item) => item !== fullName) : [...prev, fullName],
    );
  };

  const handleSave = async () => {
    setSaving(true);
    setStatusMsg(null);
    setConflictMsg(null);
    try {
      const saved = await boardopsApi.savePluginSettings({
        default_enabled_plugins: enabledPlugins,
        disabled_tools: disabledTools,
        expected_revision: revision,
      });
      setRevision(saved.revision);
      setStatusMsg(`已持久化保存（乐观锁版本 rev=${saved.revision}，PG 16 FORCE RLS 租户隔离）。`);
      await onReloadCatalog();
    } catch (err) {
      if (err instanceof ApiError && err.status === 409) {
        setConflictMsg(
          `409 乐观锁冲突（expected_revision=${revision}）：该配置已在其他标签页或客户端更新，请点击「拉取最新版本」避免静默覆盖。`,
        );
      } else {
        setConflictMsg(err instanceof Error ? err.message : '保存插件配置失败');
      }
    } finally {
      setSaving(false);
    }
  };

  return (
    <div className="h-full overflow-y-auto scroll-thin p-5 space-y-5">
      <div className="flex flex-wrap items-center justify-between gap-3 pb-3 border-b border-line">
        <div className="space-y-0.5">
          <h2 className="text-sm font-semibold text-ink">
            领域插件与单工具细粒度开关（RBAC + 409 乐观锁）
          </h2>
          <p className="text-xs text-muted">
            无权限写插件由服务端 RBAC 自动灰化锁定；保存时携带 <code>expected_revision={revision}</code> 防多标签页竞态覆盖。
          </p>
        </div>
        <div className="flex items-center gap-2">
          <button
            type="button"
            onClick={() => void onReloadCatalog()}
            className="px-3 py-1.5 rounded-lg border border-line bg-white hover:bg-slate-50 text-xs font-medium text-ink"
          >
            拉取最新版本
          </button>
          <button
            type="button"
            disabled={saving}
            onClick={() => void handleSave()}
            className="px-4 py-1.5 rounded-lg bg-ink hover:bg-slate-800 disabled:opacity-50 text-white text-xs font-semibold"
          >
            {saving ? '保存中…' : `保存配置 (rev ${revision})`}
          </button>
        </div>
      </div>

      {statusMsg && (
        <p aria-live="polite" className="text-xs text-tealx bg-emerald-50 border border-emerald-200 rounded-lg px-3.5 py-2.5">
          {statusMsg}
        </p>
      )}
      {conflictMsg && (
        <div role="alert" className="text-xs text-rose-800 bg-rose-50 border border-rose-200 rounded-lg px-3.5 py-2.5 flex flex-wrap items-center justify-between gap-2">
          <span>{conflictMsg}</span>
          <button
            type="button"
            onClick={() => {
              setConflictMsg(null);
              void onReloadCatalog();
            }}
            className="px-2.5 py-1 rounded bg-white border border-rose-300 text-rose-700 font-medium"
          >
            立即拉取最新配置
          </button>
        </div>
      )}

      <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
        {catalog.plugins.map((plugin) => {
          const isChecked = enabledPlugins.includes(plugin.name);
          return (
            <section
              key={plugin.name}
              className={`rounded-xl border p-4 space-y-3 ${
                plugin.permitted ? 'border-line bg-white shadow-xs' : 'border-line/70 bg-slate-50 opacity-75'
              }`}
            >
              <div className="flex items-start justify-between gap-3">
                <div className="space-y-1 min-w-0">
                  <div className="flex items-center gap-2 flex-wrap">
                    <h3 className="text-sm font-semibold font-mono text-ink">{plugin.name}</h3>
                    <span className="px-1.5 py-0.5 rounded bg-slate-100 text-[10px] font-mono text-muted">
                      v{plugin.version}
                    </span>
                    <span
                      className={`px-1.5 py-0.5 rounded text-[10px] font-mono ${
                        plugin.access_mode === 'read-only'
                          ? 'bg-emerald-50 text-tealx'
                          : 'bg-amber-50 text-amberx'
                      }`}
                    >
                      {plugin.access_mode}
                    </span>
                  </div>
                  <p className="text-xs text-muted leading-relaxed">{plugin.description}</p>
                </div>

                <label className="inline-flex items-center gap-1.5 text-xs font-medium text-ink shrink-0 cursor-pointer">
                  <input
                    type="checkbox"
                    checked={isChecked}
                    disabled={!plugin.permitted}
                    onChange={() => togglePlugin(plugin.name)}
                    className="w-4 h-4 rounded border-slate-300"
                  />
                  <span>{plugin.permitted ? (isChecked ? '已启用' : '未启用') : 'RBAC 锁定'}</span>
                </label>
              </div>

              <div className="pt-2 border-t border-slate-100 space-y-1.5">
                <p className="text-[11px] font-medium text-muted">
                  工具清单（{plugin.tool_descriptors.length} 项 · 取消勾选即单工具禁用）
                </p>
                <div className="grid grid-cols-1 gap-1.5">
                  {plugin.tool_descriptors.map((tool) => {
                    const toolEnabled = !disabledTools.includes(tool.full_name);
                    return (
                      <label
                        key={tool.full_name}
                        className="flex items-center justify-between gap-2 px-2.5 py-1.5 rounded-lg bg-slate-50/80 border border-line/60 text-xs cursor-pointer"
                      >
                        <span className="flex items-center gap-2 min-w-0">
                          <input
                            type="checkbox"
                            checked={toolEnabled}
                            disabled={!plugin.permitted}
                            onChange={() => toggleTool(tool.full_name)}
                            className="w-3.5 h-3.5"
                          />
                          <code className="text-[11px] text-ink truncate">{tool.short_name}</code>
                        </span>
                        <span
                          className={`text-[10px] font-mono px-1.5 py-0.5 rounded shrink-0 ${
                            tool.is_write
                              ? 'bg-amber-50 text-amberx border border-amber-200/70'
                              : 'bg-white text-muted border border-line'
                          }`}
                        >
                          {tool.is_write ? 'WRITE · HITL' : 'READ'}
                        </span>
                      </label>
                    );
                  })}
                </div>
              </div>
            </section>
          );
        })}
      </div>
    </div>
  );
}
