import { useCallback, useEffect, useId, useMemo, useRef, useState } from 'react';
import { boardopsApi } from './api/client';
import { ChatWorkbench } from './components/ChatWorkbench';
import { DifyBridgePanel } from './components/DifyBridgePanel';
import { LoginDialog, RenameSessionDialog } from './components/Modals';
import { ModelProvidersPanel } from './components/ModelProvidersPanel';
import { OpsMetricsPanel } from './components/OpsMetricsPanel';
import { PluginSettingsPanel } from './components/PluginSettingsPanel';
import { SetupWizard } from './components/SetupWizard';
import { Sidebar } from './components/Sidebar';
import { TrajectoryView } from './components/TrajectoryView';
import { useAuth } from './hooks/useAuth';
import { useChatStream } from './hooks/useChatStream';
import type {
  ChatSession,
  ModelDescriptor,
  PermissionPreset,
  PluginsCatalogPayload,
  ProviderName,
} from './types/api';

type StudioTabId = 'chat' | 'trajectory' | 'plugins' | 'providers' | 'ops' | 'dify';

const STUDIO_TABS: ReadonlyArray<{ id: StudioTabId; label: string }> = [
  { id: 'chat', label: '对话与审批' },
  { id: 'trajectory', label: '轨迹账本' },
  { id: 'plugins', label: '插件与策略' },
  { id: 'providers', label: '模型供应商' },
  { id: 'ops', label: '实时运营' },
  { id: 'dify', label: 'Dify 桥接' },
];

export function App() {
  const {
    auth,
    setupStatus,
    needsSetup,
    loading: authLoading,
    completeSetup,
    loginWithPassword,
    switchDemoAccount,
    logout,
  } = useAuth();
  const chat = useChatStream();
  const tabBaseId = useId();
  const tabRefs = useRef<Record<StudioTabId, HTMLButtonElement | null>>({
    chat: null,
    trajectory: null,
    plugins: null,
    providers: null,
    ops: null,
    dify: null,
  });

  const [activeTab, setActiveTab] = useState<StudioTabId>('chat');
  const [sessions, setSessions] = useState<ChatSession[]>([]);
  const [activeSessionId, setActiveSessionId] = useState<string | null>(null);
  const [models, setModels] = useState<ModelDescriptor[]>([]);
  const [selectedModelKey, setSelectedModelKey] = useState('');
  const [permissionPreset, setPermissionPreset] = useState<PermissionPreset>('guarded_standard');
  const [pluginsCatalog, setPluginsCatalog] = useState<PluginsCatalogPayload | null>(null);

  const [loginOpen, setLoginOpen] = useState(false);
  const [renamingSession, setRenamingSession] = useState<ChatSession | null>(null);
  const [exitedSetupRoute, setExitedSetupRoute] = useState(false);

  const isSetupRoute = !exitedSetupRoute && window.location.pathname === '/setup';
  const showSetupScreen = !authLoading && (needsSetup || isSetupRoute);

  const principal = auth?.principal ?? null;
  const canApproveWrite = useMemo(() => {
    if (!principal) {
      return false;
    }
    return (
      ['engineer', 'oncall_admin', 'platform_admin'].includes(principal.role) &&
      (principal.scopes.includes('*') || principal.scopes.includes('tools:write'))
    );
  }, [principal]);

  const loadWorkspaceData = useCallback(async () => {
    if (!principal) {
      setSessions([]);
      setPluginsCatalog(null);
      setModels([]);
      return;
    }
    const [sessRes, modelRes, plugRes] = await Promise.allSettled([
      boardopsApi.listSessions(50),
      boardopsApi.getModels(),
      boardopsApi.getPlugins(),
    ]);
    if (sessRes.status === 'fulfilled') {
      setSessions(sessRes.value);
    }
    if (modelRes.status === 'fulfilled') {
      const list = modelRes.value.models || [];
      setModels(list);
      const validKeys = new Set(list.map((m) => `${m.provider}::${m.id || m.model || ''}`));
      if (list.length > 0 && (!selectedModelKey || !validKeys.has(selectedModelKey))) {
        const defProv = modelRes.value.default_provider;
        const defMod = modelRes.value.default_model;
        const defKey = defProv && defMod ? `${defProv}::${defMod}` : '';
        if (defKey && validKeys.has(defKey)) {
          setSelectedModelKey(defKey);
        } else {
          const first = list[0];
          setSelectedModelKey(`${first.provider}::${first.id || first.model || ''}`);
        }
      }
    }
    if (plugRes.status === 'fulfilled') {
      setPluginsCatalog(plugRes.value);
    }
  }, [principal, selectedModelKey]);

  useEffect(() => {
    void loadWorkspaceData();
  }, [loadWorkspaceData]);

  useEffect(() => {
    const active = STUDIO_TABS.find((t) => t.id === activeTab);
    document.title = `${active?.label ?? 'Studio'} | BoardOps Studio`;
  }, [activeTab]);

  const handleSelectSession = async (sessionId: string) => {
    setActiveSessionId(sessionId);
    await chat.loadSession(sessionId);
  };

  const handleNewSession = () => {
    setActiveSessionId(null);
    chat.clearConversation();
    setActiveTab('chat');
  };

  const handleSendMessage = async (text: string) => {
    const [rawProvider, rawModel] = selectedModelKey.includes('::')
      ? selectedModelKey.split('::', 2)
      : ['', ''];
    const enabled = pluginsCatalog?.default_enabled || ['boardops-rag', 'boardops-diagnostics'];
    await chat.sendMessage({
      sessionId: activeSessionId,
      message: text,
      enabledPlugins: enabled,
      provider: (rawProvider || undefined) as ProviderName | undefined,
      model: rawModel || undefined,
      permissionPreset,
      onSessionBound: (sid) => setActiveSessionId(sid),
      onCompleted: () => {
        void loadWorkspaceData();
      },
    });
  };

  const handleTogglePin = async (session: ChatSession) => {
    await boardopsApi.patchSession(session.session_id, { pinned: !session.pinned });
    await loadWorkspaceData();
  };

  const handleConfirmRename = async (nextTitle: string) => {
    if (!renamingSession) {
      return;
    }
    await boardopsApi.patchSession(renamingSession.session_id, { title: nextTitle });
    await loadWorkspaceData();
  };

  const handleForkSession = async (sessionId: string) => {
    const forked = await boardopsApi.forkSession(sessionId);
    await loadWorkspaceData();
    setActiveSessionId(forked.session_id);
    await chat.loadSession(forked.session_id);
    setActiveTab('chat');
  };

  const handleDeleteSession = async (session: ChatSession) => {
    await boardopsApi.deleteSession(session.session_id);
    if (activeSessionId === session.session_id) {
      setActiveSessionId(null);
      chat.clearConversation();
    }
    await loadWorkspaceData();
  };

  const handleTabKeyDown = (e: React.KeyboardEvent<HTMLDivElement>) => {
    const idx = STUDIO_TABS.findIndex((t) => t.id === activeTab);
    if (idx < 0) {
      return;
    }
    let nextIdx = idx;
    if (e.key === 'ArrowRight') {
      nextIdx = (idx + 1) % STUDIO_TABS.length;
    } else if (e.key === 'ArrowLeft') {
      nextIdx = (idx - 1 + STUDIO_TABS.length) % STUDIO_TABS.length;
    } else if (e.key === 'Home') {
      nextIdx = 0;
    } else if (e.key === 'End') {
      nextIdx = STUDIO_TABS.length - 1;
    } else {
      return;
    }
    e.preventDefault();
    const nextTab = STUDIO_TABS[nextIdx].id;
    setActiveTab(nextTab);
    tabRefs.current[nextTab]?.focus();
  };

  if (showSetupScreen) {
    return (
      <SetupWizard
        setupStatus={setupStatus}
        onComplete={async (payload) => {
          await completeSetup(payload);
          setExitedSetupRoute(true);
        }}
        onEnterStudio={() => {
          window.history.replaceState({}, '', '/studio');
          setExitedSetupRoute(true);
        }}
      />
    );
  }

  return (
    <div className="h-screen w-screen overflow-hidden flex flex-col bg-white text-ink">
      <header className="h-14 shrink-0 border-b border-line bg-white px-4 flex items-center justify-between gap-3">
        <div className="flex items-center gap-3 min-w-0">
          <h1 className="text-sm font-semibold tracking-tight text-ink whitespace-nowrap">
            BoardOps-Agent
          </h1>
          <nav
            aria-label="主工作台切换"
            className="hidden sm:flex items-center bg-slate-100 p-0.5 rounded-xl text-xs font-medium"
          >
            <a
              href="/"
              className="px-3 py-1 rounded-lg text-slate-600 hover:text-ink transition whitespace-nowrap"
            >
              经典工作台 (ESM)
            </a>
            <a
              href="/studio"
              aria-current="page"
              className="px-3 py-1 rounded-lg bg-white text-ink shadow-xs whitespace-nowrap"
            >
              Studio (React·TS)
            </a>
            <a
              href="/admin"
              className="px-3 py-1 rounded-lg text-slate-600 hover:text-ink transition whitespace-nowrap"
            >
              监控与 IAM
            </a>
          </nav>
        </div>

        <div
          role="tablist"
          aria-label="Studio 功能视图"
          onKeyDown={handleTabKeyDown}
          className="flex items-center gap-1 overflow-x-auto"
        >
          {STUDIO_TABS.map((tab) => {
            const selected = activeTab === tab.id;
            return (
              <button
                key={tab.id}
                ref={(el) => {
                  tabRefs.current[tab.id] = el;
                }}
                id={`${tabBaseId}-tab-${tab.id}`}
                type="button"
                role="tab"
                aria-selected={selected}
                tabIndex={selected ? 0 : -1}
                onClick={() => setActiveTab(tab.id)}
                className="studio-tab px-3 py-1.5 text-xs font-medium text-muted hover:text-ink whitespace-nowrap transition"
              >
                {tab.label}
              </button>
            );
          })}
        </div>
      </header>

      <div className="flex-1 flex min-h-0 overflow-hidden">
        <Sidebar
          auth={auth}
          sessions={sessions}
          activeSessionId={activeSessionId}
          onSelectSession={(sid) => void handleSelectSession(sid)}
          onNewSession={handleNewSession}
          onTogglePin={(s) => void handleTogglePin(s)}
          onRequestRename={(s) => setRenamingSession(s)}
          onForkSession={(s) => void handleForkSession(s.session_id)}
          onDeleteSession={(s) => void handleDeleteSession(s)}
          onOpenLogin={() => setLoginOpen(true)}
          onSwitchDemo={(username) => {
            void switchDemoAccount(username).then(() => {
              setActiveSessionId(null);
              chat.clearConversation();
            });
          }}
          onLogout={() => {
            void logout().then(() => {
              setActiveSessionId(null);
              chat.clearConversation();
            });
          }}
        />

        <main className="flex-1 flex flex-col min-w-0 min-h-0 bg-canvas">
          {authLoading ? (
            <div className="p-8 text-xs text-muted">正在校验会话令牌与 RBAC 策略…</div>
          ) : !principal ? (
            <div className="flex-1 flex items-center justify-center p-6">
              <div className="max-w-sm w-full rounded-2xl border border-line bg-white p-6 text-center space-y-3 shadow-xs">
                <h2 className="text-base font-semibold text-ink">请先登录 BoardOps Studio</h2>
                <p className="text-xs text-muted leading-relaxed">
                  生产模式严格开启 <code>AUTH_MODE=required</code>，请使用密码登录获取 HttpOnly 会话 Cookie。
                </p>
                <button
                  type="button"
                  onClick={() => setLoginOpen(true)}
                  className="px-4 py-2 rounded-lg bg-ink hover:bg-slate-800 text-white text-xs font-semibold"
                >
                  打开登录窗口
                </button>
              </div>
            </div>
          ) : (
            <>
              <div
                role="tabpanel"
                aria-labelledby={`${tabBaseId}-tab-chat`}
                hidden={activeTab !== 'chat'}
                className="flex-1 min-h-0"
              >
                {activeTab === 'chat' && (
                  <ChatWorkbench
                    sessionId={activeSessionId}
                    messages={chat.messages}
                    draft={chat.draft}
                    streaming={chat.streaming}
                    telemetry={chat.telemetry}
                    pendingCheckpoints={chat.pendingCheckpoints}
                    models={models}
                    selectedModelKey={selectedModelKey}
                    onSelectModelKey={setSelectedModelKey}
                    permissionPreset={permissionPreset}
                    onChangePreset={setPermissionPreset}
                    canApproveWrite={canApproveWrite}
                    streamError={chat.streamError}
                    onSend={(t) => void handleSendMessage(t)}
                    onCancel={() => void chat.cancelActiveRun()}
                    onApprove={async (ckpt, approved, reason) => {
                      if (!activeSessionId) {
                        return;
                      }
                      await chat.resolveApproval(activeSessionId, ckpt, approved, reason);
                      await loadWorkspaceData();
                    }}
                    onJumpTrajectory={() => setActiveTab('trajectory')}
                  />
                )}
              </div>

              <div
                role="tabpanel"
                aria-labelledby={`${tabBaseId}-tab-trajectory`}
                hidden={activeTab !== 'trajectory'}
                className="flex-1 min-h-0"
              >
                {activeTab === 'trajectory' && (
                  <TrajectoryView
                    sessionId={activeSessionId}
                    onForkHere={(sid) => handleForkSession(sid)}
                  />
                )}
              </div>

              <div
                role="tabpanel"
                aria-labelledby={`${tabBaseId}-tab-plugins`}
                hidden={activeTab !== 'plugins'}
                className="flex-1 min-h-0"
              >
                {activeTab === 'plugins' && (
                  <PluginSettingsPanel
                    catalog={pluginsCatalog}
                    onReloadCatalog={async () => {
                      const next = await boardopsApi.getPlugins();
                      setPluginsCatalog(next);
                    }}
                  />
                )}
              </div>

              <div
                role="tabpanel"
                aria-labelledby={`${tabBaseId}-tab-providers`}
                hidden={activeTab !== 'providers'}
                className="flex-1 min-h-0"
              >
                {activeTab === 'providers' && (
                  <ModelProvidersPanel
                    onProvidersChanged={() => {
                      void loadWorkspaceData();
                    }}
                  />
                )}
              </div>

              <div
                role="tabpanel"
                aria-labelledby={`${tabBaseId}-tab-ops`}
                hidden={activeTab !== 'ops'}
                className="flex-1 min-h-0"
              >
                {activeTab === 'ops' && <OpsMetricsPanel />}
              </div>

              <div
                role="tabpanel"
                aria-labelledby={`${tabBaseId}-tab-dify`}
                hidden={activeTab !== 'dify'}
                className="flex-1 min-h-0"
              >
                {activeTab === 'dify' && <DifyBridgePanel />}
              </div>
            </>
          )}
        </main>
      </div>

      <LoginDialog
        open={loginOpen}
        onClose={() => setLoginOpen(false)}
        onSubmit={async (username, password) => {
          await loginWithPassword(username, password);
          setActiveSessionId(null);
          chat.clearConversation();
        }}
      />

      <RenameSessionDialog
        open={renamingSession !== null}
        initialTitle={renamingSession?.title || ''}
        onClose={() => setRenamingSession(null)}
        onConfirm={handleConfirmRename}
      />
    </div>
  );
}
