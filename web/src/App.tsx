import { useCallback, useEffect, useId, useMemo, useRef, useState } from 'react';
import { boardopsApi } from './api/client';
import { AccountSettingsDialog } from './components/AccountSettingsDialog';
import { ChatWorkbench } from './components/ChatWorkbench';
import { DifyBridgePanel } from './components/DifyBridgePanel';
import { IamAdminPanel } from './components/IamAdminPanel';
import { KnowledgeBasePanel } from './components/KnowledgeBasePanel';
import { LogInspectorPanel } from './components/LogInspectorPanel';
import { LoginDialog, RenameSessionDialog } from './components/Modals';
import { ModelProvidersPanel } from './components/ModelProvidersPanel';
import { OpsMetricsPanel } from './components/OpsMetricsPanel';
import { PluginSettingsPanel } from './components/PluginSettingsPanel';
import { ProjectsPanel } from './components/ProjectsPanel';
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
  ProjectRecord,
  ProviderName,
} from './types/api';

type MainSectionId =
  | 'chat'
  | 'trajectory'
  | 'projects'
  | 'knowledge'
  | 'logs'
  | 'integrations'
  | 'admin';
type IntegrationSubTab = 'providers' | 'plugins' | 'dify';
type AdminSubTab = 'metrics' | 'iam';

const NAV_ITEMS: ReadonlyArray<{ id: MainSectionId; label: string; path: string }> = [
  { id: 'chat', label: '对话与排障', path: '/' },
  { id: 'projects', label: '项目空间', path: '/projects' },
  { id: 'knowledge', label: '知识库', path: '/knowledge' },
  { id: 'logs', label: '日志巡检', path: '/logs' },
  { id: 'integrations', label: '模型与集成', path: '/integrations' },
  { id: 'admin', label: '运营与治理', path: '/admin' },
];

function sectionFromPathname(pathname: string): MainSectionId {
  const clean = (pathname || '/').replace(/\/+$/, '') || '/';
  if (clean === '/projects') {
    return 'projects';
  }
  if (clean === '/knowledge') {
    return 'knowledge';
  }
  if (clean === '/logs') {
    return 'logs';
  }
  if (clean === '/integrations') {
    return 'integrations';
  }
  if (clean === '/admin') {
    return 'admin';
  }
  return 'chat';
}

export function App() {
  const {
    auth,
    setupStatus,
    needsSetup,
    loading: authLoading,
    refreshAuth,
    completeSetup,
    loginWithPassword,
    switchDemoAccount,
    logout,
  } = useAuth();
  const chat = useChatStream();
  const tabBaseId = useId();
  const tabRefs = useRef<Partial<Record<MainSectionId, HTMLButtonElement | null>>>({});

  const [activeSection, setActiveSection] = useState<MainSectionId>(() =>
    sectionFromPathname(window.location.pathname),
  );
  const [integrationSubTab, setIntegrationSubTab] = useState<IntegrationSubTab>('providers');
  const [adminSubTab, setAdminSubTab] = useState<AdminSubTab>('metrics');

  const [sessions, setSessions] = useState<ChatSession[]>([]);
  const [projects, setProjects] = useState<ProjectRecord[]>([]);
  const [activeProjectId, setActiveProjectId] = useState<string>('');
  const [activeSessionId, setActiveSessionId] = useState<string | null>(null);
  const [models, setModels] = useState<ModelDescriptor[]>([]);
  const [selectedModelKey, setSelectedModelKey] = useState('');
  const [permissionPreset, setPermissionPreset] = useState<PermissionPreset>('guarded_standard');
  const [pluginsCatalog, setPluginsCatalog] = useState<PluginsCatalogPayload | null>(null);
  const [prefillPrompt, setPrefillPrompt] = useState('');

  const [loginOpen, setLoginOpen] = useState(false);
  const [accountOpen, setAccountOpen] = useState(false);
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

  const navigateSection = useCallback((next: MainSectionId) => {
    setActiveSection(next);
    const navMeta = NAV_ITEMS.find((n) => n.id === next);
    if (navMeta && window.location.pathname !== navMeta.path) {
      window.history.pushState({}, '', navMeta.path);
    }
  }, []);

  useEffect(() => {
    const onPopState = () => {
      setActiveSection(sectionFromPathname(window.location.pathname));
    };
    window.addEventListener('popstate', onPopState);
    return () => window.removeEventListener('popstate', onPopState);
  }, []);

  const loadWorkspaceData = useCallback(async () => {
    if (!principal) {
      setSessions([]);
      setProjects([]);
      setPluginsCatalog(null);
      setModels([]);
      return;
    }
    const [sessRes, modelRes, plugRes, projRes] = await Promise.allSettled([
      boardopsApi.listSessions(50, activeProjectId || undefined),
      boardopsApi.getModels(),
      boardopsApi.getPlugins(),
      boardopsApi.listProjects(),
    ]);
    if (sessRes.status === 'fulfilled') {
      setSessions(sessRes.value);
    }
    if (projRes.status === 'fulfilled') {
      setProjects(projRes.value.projects || []);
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
  }, [activeProjectId, principal, selectedModelKey]);

  useEffect(() => {
    void loadWorkspaceData();
  }, [loadWorkspaceData]);

  useEffect(() => {
    const labelMap: Record<MainSectionId, string> = {
      chat: '对话与排障',
      trajectory: '轨迹账本',
      projects: '项目空间',
      knowledge: '知识库',
      logs: '日志巡检',
      integrations: '模型与集成',
      admin: '运营与治理',
    };
    document.title = `${labelMap[activeSection]} | BoardOps-Agent`;
  }, [activeSection]);

  const handleSelectSession = async (sessionId: string) => {
    setActiveSessionId(sessionId);
    await chat.loadSession(sessionId);
    if (activeSection !== 'chat' && activeSection !== 'trajectory') {
      navigateSection('chat');
    }
  };

  const handleNewSession = () => {
    setActiveSessionId(null);
    chat.clearConversation();
    navigateSection('chat');
  };

  const handleSendMessage = async (
    text: string,
    attachment?: { imageBase64: string; imageMime: string },
  ) => {
    const [rawProvider, rawModel] = selectedModelKey.includes('::')
      ? selectedModelKey.split('::', 2)
      : ['', ''];
    const enabled = pluginsCatalog?.default_enabled || ['boardops-rag', 'boardops-diagnostics'];
    await chat.sendMessage({
      sessionId: activeSessionId,
      projectId: activeProjectId || undefined,
      message: text,
      enabledPlugins: enabled,
      provider: (rawProvider || undefined) as ProviderName | undefined,
      model: rawModel || undefined,
      permissionPreset,
      imageBase64: attachment?.imageBase64,
      imageMime: attachment?.imageMime,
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
    navigateSection('chat');
  };

  const handleDeleteSession = async (session: ChatSession) => {
    await boardopsApi.deleteSession(session.session_id);
    if (activeSessionId === session.session_id) {
      setActiveSessionId(null);
      chat.clearConversation();
    }
    await loadWorkspaceData();
  };

  const handleNavKeyDown = (e: React.KeyboardEvent<HTMLDivElement>) => {
    const effective = activeSection === 'trajectory' ? 'chat' : activeSection;
    const idx = NAV_ITEMS.findIndex((t) => t.id === effective);
    if (idx < 0) {
      return;
    }
    let nextIdx = idx;
    if (e.key === 'ArrowRight') {
      nextIdx = (idx + 1) % NAV_ITEMS.length;
    } else if (e.key === 'ArrowLeft') {
      nextIdx = (idx - 1 + NAV_ITEMS.length) % NAV_ITEMS.length;
    } else if (e.key === 'Home') {
      nextIdx = 0;
    } else if (e.key === 'End') {
      nextIdx = NAV_ITEMS.length - 1;
    } else {
      return;
    }
    e.preventDefault();
    const nextId = NAV_ITEMS[nextIdx].id;
    navigateSection(nextId);
    tabRefs.current[nextId]?.focus();
  };

  if (showSetupScreen) {
    return (
      <SetupWizard
        setupStatus={setupStatus}
        onComplete={async (payload) => {
          await completeSetup(payload);
          setExitedSetupRoute(true);
          window.history.replaceState({}, '', '/');
        }}
        onEnterStudio={() => {
          window.history.replaceState({}, '', '/');
          setExitedSetupRoute(true);
        }}
      />
    );
  }

  const highlightedNav = activeSection === 'trajectory' ? 'chat' : activeSection;

  return (
    <div className="h-screen w-screen overflow-hidden flex flex-col bg-white text-ink">
      {/* 单一统一产品导航顶栏（彻底消除三套前端跳转割裂） */}
      <header className="h-14 shrink-0 border-b border-line bg-white px-4 flex items-center justify-between gap-3">
        <div className="flex items-center gap-3 min-w-0">
          <h1 className="text-sm font-semibold tracking-tight text-ink whitespace-nowrap">
            BoardOps-Agent
          </h1>
          {principal && projects.length > 0 ? (
            <select
              aria-label="当前激活项目工作区"
              value={activeProjectId}
              onChange={(e) => {
                setActiveProjectId(e.target.value);
                setActiveSessionId(null);
                chat.clearConversation();
              }}
              className="hidden sm:inline-flex rounded-lg border border-line bg-slate-50 px-2.5 py-1 text-[11px] font-medium text-ink max-w-[180px]"
            >
              <option value="">全部工作区（默认）</option>
              {projects.map((p) => (
                <option key={p.project_id} value={p.project_id}>
                  项目：{p.name}
                </option>
              ))}
            </select>
          ) : (
            <span className="hidden md:inline-flex px-2 py-0.5 rounded-full bg-slate-100 text-[11px] text-slate-600 whitespace-nowrap">
              企业级 AI 研发与运维工作台
            </span>
          )}
        </div>

        <nav
          role="tablist"
          aria-label="主功能导航"
          onKeyDown={handleNavKeyDown}
          className="flex items-center gap-1 overflow-x-auto"
        >
          {NAV_ITEMS.map((item) => {
            const selected = highlightedNav === item.id;
            return (
              <button
                key={item.id}
                ref={(el) => {
                  tabRefs.current[item.id] = el;
                }}
                id={`${tabBaseId}-tab-${item.id}`}
                type="button"
                role="tab"
                aria-selected={selected}
                tabIndex={selected ? 0 : -1}
                onClick={() => navigateSection(item.id)}
                className="studio-tab px-3 py-1.5 text-xs font-medium text-muted hover:text-ink whitespace-nowrap transition"
              >
                {item.label}
              </button>
            );
          })}
        </nav>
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
          onOpenAccountSettings={() => setAccountOpen(true)}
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
                <h2 className="text-base font-semibold text-ink">请登录 BoardOps-Agent</h2>
                <p className="text-xs text-muted leading-relaxed">
                  生产模式严格开启 <code>AUTH_MODE=required</code>，请使用账号密码登录以访问工作区、知识库与模型网关。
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
              {activeSection === 'chat' && (
                <div className="flex-1 min-h-0">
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
                    prefillPrompt={prefillPrompt}
                    onPrefillConsumed={() => setPrefillPrompt('')}
                    onSend={(t, att) => void handleSendMessage(t, att)}
                    onCancel={() => void chat.cancelActiveRun()}
                    onApprove={async (ckpt, approved, reason) => {
                      if (!activeSessionId) {
                        return;
                      }
                      await chat.resolveApproval(activeSessionId, ckpt, approved, reason);
                      await loadWorkspaceData();
                    }}
                    onJumpTrajectory={() => setActiveSection('trajectory')}
                    onNavigateKnowledge={() => navigateSection('knowledge')}
                    onNavigateLogs={() => navigateSection('logs')}
                  />
                </div>
              )}

              {activeSection === 'trajectory' && (
                <div className="flex-1 flex flex-col min-h-0">
                  <div className="px-5 py-2 border-b border-line bg-white flex items-center justify-between text-xs shrink-0">
                    <span className="font-semibold text-ink">会话追加式轨迹账本与分叉</span>
                    <button
                      type="button"
                      onClick={() => setActiveSection('chat')}
                      className="text-cobalt hover:underline font-medium"
                    >
                      ← 返回对话视图
                    </button>
                  </div>
                  <div className="flex-1 min-h-0">
                    <TrajectoryView
                      sessionId={activeSessionId}
                      onForkHere={(sid) => handleForkSession(sid)}
                    />
                  </div>
                </div>
              )}

              {activeSection === 'projects' && (
                <div className="flex-1 min-h-0">
                  <ProjectsPanel
                    activeProjectId={activeProjectId}
                    onActivateProjectAndChat={(pid, prompt) => {
                      setActiveProjectId(pid);
                      setActiveSessionId(null);
                      chat.clearConversation();
                      if (prompt) {
                        setPrefillPrompt(prompt);
                      }
                      navigateSection('chat');
                    }}
                    onProjectsChanged={() => void loadWorkspaceData()}
                  />
                </div>
              )}

              {activeSection === 'knowledge' && (
                <div className="flex-1 min-h-0">
                  <KnowledgeBasePanel />
                </div>
              )}

              {activeSection === 'logs' && (
                <div className="flex-1 min-h-0">
                  <LogInspectorPanel
                    onSendReportToChat={(prompt) => {
                      setPrefillPrompt(prompt);
                      navigateSection('chat');
                    }}
                  />
                </div>
              )}

              {activeSection === 'integrations' && (
                <div className="flex-1 flex flex-col min-h-0">
                  <div className="px-6 py-2.5 border-b border-line bg-white flex items-center gap-2 shrink-0">
                    {(
                      [
                        { id: 'providers', label: '模型供应商热配置' },
                        { id: 'plugins', label: '插件与策略（409 乐观锁）' },
                        { id: 'dify', label: 'Dify 外部知识库桥接' },
                      ] as const
                    ).map((sub) => (
                      <button
                        key={sub.id}
                        type="button"
                        onClick={() => setIntegrationSubTab(sub.id)}
                        className={`px-3 py-1.5 rounded-lg text-xs font-medium transition ${
                          integrationSubTab === sub.id
                            ? 'bg-slate-900 text-white'
                            : 'text-slate-600 hover:bg-slate-100'
                        }`}
                      >
                        {sub.label}
                      </button>
                    ))}
                  </div>
                  <div className="flex-1 min-h-0">
                    {integrationSubTab === 'providers' && (
                      <ModelProvidersPanel
                        onProvidersChanged={() => {
                          void loadWorkspaceData();
                        }}
                      />
                    )}
                    {integrationSubTab === 'plugins' && (
                      <PluginSettingsPanel
                        catalog={pluginsCatalog}
                        onReloadCatalog={async () => {
                          const next = await boardopsApi.getPlugins();
                          setPluginsCatalog(next);
                        }}
                      />
                    )}
                    {integrationSubTab === 'dify' && <DifyBridgePanel />}
                  </div>
                </div>
              )}

              {activeSection === 'admin' && (
                <div className="flex-1 flex flex-col min-h-0">
                  <div className="px-6 py-2.5 border-b border-line bg-white flex items-center gap-2 shrink-0">
                    {(
                      [
                        { id: 'metrics', label: '实时运营指标' },
                        { id: 'iam', label: 'IAM 治理与审计账本' },
                      ] as const
                    ).map((sub) => (
                      <button
                        key={sub.id}
                        type="button"
                        onClick={() => setAdminSubTab(sub.id)}
                        className={`px-3 py-1.5 rounded-lg text-xs font-medium transition ${
                          adminSubTab === sub.id
                            ? 'bg-slate-900 text-white'
                            : 'text-slate-600 hover:bg-slate-100'
                        }`}
                      >
                        {sub.label}
                      </button>
                    ))}
                  </div>
                  <div className="flex-1 min-h-0">
                    {adminSubTab === 'metrics' && <OpsMetricsPanel />}
                    {adminSubTab === 'iam' && <IamAdminPanel />}
                  </div>
                </div>
              )}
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

      <AccountSettingsDialog
        open={accountOpen}
        principal={principal}
        onClose={() => setAccountOpen(false)}
        onAuthRefreshed={() => {
          void refreshAuth();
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
