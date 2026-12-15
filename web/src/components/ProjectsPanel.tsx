import { useCallback, useEffect, useId, useRef, useState } from 'react';
import { boardopsApi } from '../api/client';
import type {
  KbCollectionRecord,
  ProjectRecord,
  ProjectRegisterDef,
  ProjectTicketRecord,
  SouthboundConnectionRecord,
} from '../types/api';

interface ProjectsPanelProps {
  activeProjectId: string;
  onActivateProjectAndChat: (projectId: string, prefill?: string) => void;
  onProjectsChanged?: () => void;
}

type DetailTab = 'overview' | 'registers' | 'ops';

export function ProjectsPanel({
  activeProjectId,
  onActivateProjectAndChat,
  onProjectsChanged,
}: ProjectsPanelProps) {
  const fid = useId();
  const regFileRef = useRef<HTMLInputElement | null>(null);
  const delDlgRef = useRef<HTMLDialogElement | null>(null);

  const [projects, setProjects] = useState<ProjectRecord[]>([]);
  const [selectedId, setSelectedId] = useState<string>(activeProjectId || '');
  const [detailTab, setDetailTab] = useState<DetailTab>('overview');
  const [canWrite, setCanWrite] = useState(false);
  const [canManageConn, setCanManageConn] = useState(false);
  const [loading, setLoading] = useState(true);

  const [kbCols, setKbCols] = useState<KbCollectionRecord[]>([]);
  const [registers, setRegisters] = useState<ProjectRegisterDef[]>([]);
  const [tickets, setTickets] = useState<ProjectTicketRecord[]>([]);
  const [connections, setConnections] = useState<SouthboundConnectionRecord[]>([]);

  // 新建项目表单
  const [newName, setNewName] = useState('');
  const [newDesc, setNewDesc] = useState('');
  const [newRepoPath, setNewRepoPath] = useState('');
  const [newGitUrl, setNewGitUrl] = useState('');
  const [creatingProj, setCreatingProj] = useState(false);

  // 编辑项目绑定
  const [editRepoPath, setEditRepoPath] = useState('');
  const [editGitUrl, setEditGitUrl] = useState('');
  const [editKbIds, setEditKbIds] = useState<string[]>([]);
  const [savingProj, setSavingProj] = useState(false);

  // 新建问题单表单
  const [tktTitle, setTktTitle] = useState('');
  const [tktSymptom, setTktSymptom] = useState('');
  const [tktModule, setTktModule] = useState('');
  const [tktVersion, setTktVersion] = useState('');
  const [tktSeverity, setTktSeverity] = useState<'low' | 'medium' | 'high' | 'critical'>('medium');

  // 新建南向连接表单
  const [connName, setConnName] = useState('');
  const [connDriver, setConnDriver] = useState<'ssh' | 'http_webhook' | 'simulated_lab'>('ssh');
  const [connHost, setConnHost] = useState('');
  const [connPort, setConnPort] = useState(22);
  const [connUser, setConnUser] = useState('ops');
  const [connSecret, setConnSecret] = useState('');
  const [testingConnId, setTestingConnId] = useState<string | null>(null);

  const [notice, setNotice] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [pendingDeleteProj, setPendingDeleteProj] = useState<ProjectRecord | null>(null);

  const selectedProject = projects.find((p) => p.project_id === selectedId) || null;

  const loadProjectDetails = useCallback(async (pid: string) => {
    if (!pid) {
      setRegisters([]);
      setTickets([]);
      setConnections([]);
      return;
    }
    const [regRes, tktRes, connRes] = await Promise.allSettled([
      boardopsApi.listProjectRegisters(pid),
      boardopsApi.listProjectTickets(pid),
      boardopsApi.listSouthboundConnections(pid),
    ]);
    if (regRes.status === 'fulfilled') {
      setRegisters(regRes.value.registers || []);
    }
    if (tktRes.status === 'fulfilled') {
      setTickets(tktRes.value.tickets || []);
    }
    if (connRes.status === 'fulfilled') {
      setConnections(connRes.value.connections || []);
    }
  }, []);

  const loadAll = useCallback(
    async (selectOverride?: string) => {
      setLoading(true);
      setError(null);
      try {
        const [projPayload, kbPayload] = await Promise.all([
          boardopsApi.listProjects(),
          boardopsApi.listKbCollections().catch(() => ({
            collections: [],
            supported_extensions: [],
            can_write: false,
          })),
        ]);
        setProjects(projPayload.projects);
        setCanWrite(projPayload.can_write);
        setCanManageConn(projPayload.can_manage_connections);
        setKbCols(kbPayload.collections || []);

        const nextId =
          selectOverride !== undefined
            ? selectOverride
            : selectedId && projPayload.projects.some((p) => p.project_id === selectedId)
              ? selectedId
              : activeProjectId && projPayload.projects.some((p) => p.project_id === activeProjectId)
                ? activeProjectId
                : (projPayload.projects[0]?.project_id ?? '');
        setSelectedId(nextId);
        const picked = projPayload.projects.find((p) => p.project_id === nextId);
        if (picked) {
          setEditRepoPath(picked.repo_path || '');
          setEditGitUrl(picked.repo_git_url || '');
          setEditKbIds(picked.kb_collection_ids || []);
        }
        await loadProjectDetails(nextId);
      } catch (err) {
        setError(err instanceof Error ? err.message : '加载项目工作区失败。');
      } finally {
        setLoading(false);
      }
    },
    [activeProjectId, loadProjectDetails, selectedId],
  );

  useEffect(() => {
    void loadAll();
  }, [loadAll]);

  useEffect(() => {
    const dlg = delDlgRef.current;
    if (!dlg) {
      return;
    }
    if (pendingDeleteProj && !dlg.open) {
      dlg.showModal();
    } else if (!pendingDeleteProj && dlg.open) {
      dlg.close();
    }
  }, [pendingDeleteProj]);

  const handleSelectProject = async (proj: ProjectRecord) => {
    setSelectedId(proj.project_id);
    setEditRepoPath(proj.repo_path || '');
    setEditGitUrl(proj.repo_git_url || '');
    setEditKbIds(proj.kb_collection_ids || []);
    setNotice(null);
    setError(null);
    await loadProjectDetails(proj.project_id);
  };

  const handleCreateProject = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!newName.trim()) {
      return;
    }
    setCreatingProj(true);
    setError(null);
    setNotice(null);
    try {
      const created = await boardopsApi.createProject({
        name: newName.trim(),
        description: newDesc.trim(),
        repo_path: newRepoPath.trim(),
        repo_git_url: newGitUrl.trim(),
      });
      setNewName('');
      setNewDesc('');
      setNewRepoPath('');
      setNewGitUrl('');
      setNotice(`已创建项目工作区「${created.name}」（slug: ${created.slug}）。`);
      onProjectsChanged?.();
      await loadAll(created.project_id);
    } catch (err) {
      setError(err instanceof Error ? err.message : '创建项目工作区失败。');
    } finally {
      setCreatingProj(false);
    }
  };

  const handleSaveBindings = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!selectedProject) {
      return;
    }
    setSavingProj(true);
    setError(null);
    setNotice(null);
    try {
      await boardopsApi.updateProject(selectedProject.project_id, {
        repo_path: editRepoPath.trim(),
        repo_git_url: editGitUrl.trim(),
        kb_collection_ids: editKbIds,
      });
      setNotice(`已更新项目「${selectedProject.name}」的代码仓与知识库集合绑定。`);
      onProjectsChanged?.();
      await loadAll(selectedProject.project_id);
    } catch (err) {
      setError(err instanceof Error ? err.message : '保存项目绑定失败。');
    } finally {
      setSavingProj(false);
    }
  };

  const handleConfirmDeleteProject = async () => {
    if (!pendingDeleteProj) {
      return;
    }
    try {
      await boardopsApi.deleteProject(pendingDeleteProj.project_id);
      setNotice(`已删除项目工作区「${pendingDeleteProj.name}」及其关联寄存器/工单/连接。`);
      setPendingDeleteProj(null);
      onProjectsChanged?.();
      await loadAll('');
    } catch (err) {
      setError(err instanceof Error ? err.message : '删除项目失败。');
      setPendingDeleteProj(null);
    }
  };

  const handleUploadRegSpec = async (file: File) => {
    if (!selectedProject) {
      return;
    }
    setError(null);
    setNotice(null);
    try {
      const res = await boardopsApi.uploadProjectRegisterSpec(selectedProject.project_id, file);
      setNotice(
        `已成功解析并导入 ${res.imported_count} 条自定义寄存器位域定义，立即生效于本项目解码与 Bring-up 审校。`,
      );
      await loadAll(selectedProject.project_id);
    } catch (err) {
      setError(err instanceof Error ? err.message : '解析寄存器字典失败。');
    }
  };

  const handleDeleteReg = async (regDefId: string) => {
    if (!selectedProject) {
      return;
    }
    try {
      await boardopsApi.deleteProjectRegister(selectedProject.project_id, regDefId);
      await loadAll(selectedProject.project_id);
    } catch (err) {
      setError(err instanceof Error ? err.message : '删除寄存器定义失败。');
    }
  };

  const handleCreateTicket = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!selectedProject || !tktTitle.trim()) {
      return;
    }
    setError(null);
    try {
      const created = await boardopsApi.createProjectTicket(selectedProject.project_id, {
        title: tktTitle.trim(),
        symptom: tktSymptom.trim(),
        target_module: tktModule.trim(),
        reported_version: tktVersion.trim(),
        severity: tktSeverity,
      });
      setTktTitle('');
      setTktSymptom('');
      setTktModule('');
      setTktVersion('');
      setNotice(`已创建项目问题单 ${created.ticket_id}。`);
      await loadAll(selectedProject.project_id);
    } catch (err) {
      setError(err instanceof Error ? err.message : '创建问题单失败。');
    }
  };

  const handleCycleTicketStatus = async (tkt: ProjectTicketRecord) => {
    if (!selectedProject) {
      return;
    }
    const nextStatus: Record<ProjectTicketRecord['status'], ProjectTicketRecord['status']> = {
      open: 'investigating',
      investigating: 'resolved',
      resolved: 'open',
    };
    try {
      await boardopsApi.updateProjectTicket(selectedProject.project_id, tkt.ticket_id, {
        status: nextStatus[tkt.status],
      });
      await loadProjectDetails(selectedProject.project_id);
    } catch (err) {
      setError(err instanceof Error ? err.message : '更新问题单状态失败。');
    }
  };

  const handleCreateConnection = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!selectedProject || !connName.trim()) {
      return;
    }
    setError(null);
    setNotice(null);
    try {
      const created = await boardopsApi.createSouthboundConnection({
        project_id: selectedProject.project_id,
        name: connName.trim(),
        driver_type: connDriver,
        host: connDriver === 'simulated_lab' ? 'sim-lab' : connHost.trim(),
        port: connDriver === 'ssh' ? Number(connPort) || 22 : 443,
        username: connDriver === 'ssh' ? connUser.trim() : '',
        auth_kind:
          connDriver === 'ssh'
            ? connSecret.trim()
              ? 'private_key'
              : 'none'
            : connDriver === 'http_webhook' && connSecret.trim()
              ? 'bearer_token'
              : 'none',
        secret: connSecret.trim(),
      });
      setConnName('');
      setConnHost('');
      setConnSecret('');
      setNotice(`已添加南向连接「${created.name}」（凭据已 AES-GCM 加密存库）。`);
      await loadAll(selectedProject.project_id);
    } catch (err) {
      setError(err instanceof Error ? err.message : '添加南向连接失败。');
    }
  };

  const handleTestConnection = async (connId: string) => {
    setTestingConnId(connId);
    setError(null);
    setNotice(null);
    try {
      const res = await boardopsApi.testSouthboundConnection(connId);
      if (res.ok) {
        setNotice(`连通性探测通过：${res.target}（${res.latency_ms} ms）· ${res.message}`);
      } else {
        setError(`连通性探测失败：${res.error || '目标不可达'}`);
      }
      if (selectedProject) {
        await loadProjectDetails(selectedProject.project_id);
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : '探测失败。');
    } finally {
      setTestingConnId(null);
    }
  };

  const handleDeleteConnection = async (connId: string) => {
    try {
      await boardopsApi.deleteSouthboundConnection(connId);
      if (selectedProject) {
        await loadAll(selectedProject.project_id);
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : '删除南向连接失败。');
    }
  };

  const toggleKbBinding = (cid: string) => {
    setEditKbIds((prev) =>
      prev.includes(cid) ? prev.filter((x) => x !== cid) : [...prev, cid],
    );
  };

  return (
    <div className="h-full overflow-y-auto p-6">
      <div className="max-w-6xl mx-auto space-y-5">
        <div className="flex flex-wrap items-start justify-between gap-3">
          <div>
            <h2 className="text-base font-semibold text-ink">
              项目工作区（Project Workspace · 代码仓 / SVD 寄存器 / 问题单 / 真实南向连接）
            </h2>
            <p className="text-xs text-muted mt-0.5">
              每个项目在租户内拥有独立隔离的代码仓、关联知识库集合、自传 CMSIS-SVD/YAML 寄存器字典、真实问题单与 SSH/HTTP 南向设备连接，多项目并行排障绝不串台。
            </p>
          </div>
        </div>

        {notice && (
          <div
            role="status"
            aria-live="polite"
            className="rounded-xl border border-emerald-200 bg-emerald-50 px-4 py-2.5 text-xs text-emerald-800"
          >
            {notice}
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

        <div className="grid grid-cols-1 lg:grid-cols-12 gap-5 items-start">
          {/* 左侧：项目清单与新建 */}
          <section className="lg:col-span-4 space-y-4">
            <div className="rounded-2xl border border-line bg-white p-4 space-y-2.5 shadow-xs">
              <div className="flex items-center justify-between">
                <h3 className="text-xs font-semibold text-ink">项目列表（{projects.length}）</h3>
                <button
                  type="button"
                  onClick={() => void loadAll()}
                  className="text-[11px] text-cobalt hover:underline"
                >
                  刷新
                </button>
              </div>
              {loading ? (
                <p className="text-xs text-muted py-4">加载中…</p>
              ) : projects.length === 0 ? (
                <p className="text-xs text-muted py-4">
                  尚未创建项目工作区。在下方新建项目后即可绑定专属代码仓、SVD 寄存器表与 SSH 节点。
                </p>
              ) : (
                <ul className="space-y-2">
                  {projects.map((p) => {
                    const active = selectedId === p.project_id;
                    const isCurrentChatProj = activeProjectId === p.project_id;
                    return (
                      <li
                        key={p.project_id}
                        className={`rounded-xl border p-3 transition ${
                          active ? 'border-slate-400 bg-slate-50' : 'border-line bg-white hover:bg-slate-50/70'
                        }`}
                      >
                        <div className="flex items-start justify-between gap-2">
                          <button
                            type="button"
                            onClick={() => void handleSelectProject(p)}
                            className="text-left min-w-0 flex-1"
                          >
                            <div className="flex items-center gap-1.5">
                              <span className="text-xs font-semibold text-ink truncate">
                                {p.name}
                              </span>
                              {isCurrentChatProj && (
                                <span className="px-1.5 py-0.5 rounded bg-blue-50 text-cobalt text-[10px] font-medium shrink-0">
                                  当前对话项目
                                </span>
                              )}
                            </div>
                            <div className="text-[11px] font-mono text-muted truncate mt-0.5">
                              {p.slug}
                            </div>
                            <div className="text-[11px] text-muted mt-1">
                              {p.register_count ?? 0} 寄存器 · {p.ticket_count ?? 0} 工单 ·{' '}
                              {p.connection_count ?? 0} 连接
                            </div>
                          </button>
                          {canWrite && (
                            <button
                              type="button"
                              onClick={() => setPendingDeleteProj(p)}
                              className="px-2 py-0.5 rounded text-[11px] text-rose-700 hover:bg-rose-50"
                            >
                              删除
                            </button>
                          )}
                        </div>
                      </li>
                    );
                  })}
                </ul>
              )}
            </div>

            {canWrite && (
              <form
                onSubmit={(e) => void handleCreateProject(e)}
                className="rounded-2xl border border-line bg-white p-4 space-y-3 shadow-xs"
              >
                <h3 className="text-xs font-semibold text-ink">新建项目工作区</h3>
                <div className="space-y-1">
                  <label htmlFor={`${fid}-pname`} className="block text-[11px] font-medium text-ink">
                    项目名称
                  </label>
                  <input
                    id={`${fid}-pname`}
                    type="text"
                    required
                    value={newName}
                    onChange={(e) => setNewName(e.target.value)}
                    placeholder="例如：自研 5G 时钟单板 / 生产网关集群"
                    className="w-full rounded-lg border border-line px-2.5 py-1.5 text-xs text-ink"
                  />
                </div>
                <div className="space-y-1">
                  <label htmlFor={`${fid}-pdesc`} className="block text-[11px] font-medium text-ink">
                    项目说明
                  </label>
                  <input
                    id={`${fid}-pdesc`}
                    type="text"
                    value={newDesc}
                    onChange={(e) => setNewDesc(e.target.value)}
                    placeholder="选填：单板架构、团队归属或运维范围"
                    className="w-full rounded-lg border border-line px-2.5 py-1.5 text-xs text-ink"
                  />
                </div>
                <div className="space-y-1">
                  <label htmlFor={`${fid}-prepo`} className="block text-[11px] font-medium text-ink">
                    本地授权代码仓路径（选填）
                  </label>
                  <input
                    id={`${fid}-prepo`}
                    type="text"
                    value={newRepoPath}
                    onChange={(e) => setNewRepoPath(e.target.value)}
                    placeholder="例如：/srv/repos/bsp-v2"
                    className="w-full rounded-lg border border-line px-2.5 py-1.5 text-xs font-mono text-ink"
                  />
                </div>
                <div className="space-y-1">
                  <label htmlFor={`${fid}-pgit`} className="block text-[11px] font-medium text-ink">
                    Git 仓库地址（选填）
                  </label>
                  <input
                    id={`${fid}-pgit`}
                    type="text"
                    value={newGitUrl}
                    onChange={(e) => setNewGitUrl(e.target.value)}
                    placeholder="https://git.corp.local/hw/bsp.git"
                    className="w-full rounded-lg border border-line px-2.5 py-1.5 text-xs font-mono text-ink"
                  />
                </div>
                <button
                  type="submit"
                  disabled={creatingProj}
                  className="w-full py-2 rounded-xl bg-ink hover:bg-slate-800 disabled:opacity-50 text-white text-xs font-semibold"
                >
                  {creatingProj ? '创建中…' : '创建项目工作区'}
                </button>
              </form>
            )}
          </section>

          {/* 右侧：项目详情三子页 */}
          <section className="lg:col-span-8 rounded-2xl border border-line bg-white p-5 space-y-4 shadow-xs">
            {!selectedProject ? (
              <div className="py-12 text-center space-y-1.5">
                <p className="text-xs font-semibold text-ink">请先在左侧选择或创建一个项目工作区</p>
                <p className="text-[11px] text-muted">
                  创建后即可上传该项目的 CMSIS-SVD/YAML 寄存器字典、录入问题单、并配置真实 SSH / HTTP 南向设备连接。
                </p>
              </div>
            ) : (
              <>
                <div className="flex flex-wrap items-center justify-between gap-3 border-b border-line pb-3">
                  <div>
                    <h3 className="text-sm font-semibold text-ink">{selectedProject.name}</h3>
                    <p className="text-xs text-muted mt-0.5">
                      {selectedProject.description || `项目 ID: ${selectedProject.project_id}`}
                    </p>
                  </div>
                  <button
                    type="button"
                    onClick={() => onActivateProjectAndChat(selectedProject.project_id)}
                    className="px-3.5 py-1.5 rounded-xl bg-ink hover:bg-slate-800 text-white text-xs font-semibold"
                  >
                    进入该项目对话 →
                  </button>
                </div>

                <div className="flex flex-wrap gap-1.5 border-b border-line pb-2.5">
                  {(
                    [
                      { id: 'overview', label: '代码仓与知识库绑定' },
                      { id: 'registers', label: `寄存器字典 (${registers.length})` },
                      { id: 'ops', label: `问题单 (${tickets.length}) 与南向连接 (${connections.length})` },
                    ] as const
                  ).map((t) => (
                    <button
                      key={t.id}
                      type="button"
                      onClick={() => setDetailTab(t.id)}
                      className={`px-3 py-1.5 rounded-lg text-xs font-medium transition ${
                        detailTab === t.id
                          ? 'bg-slate-900 text-white'
                          : 'bg-slate-100 text-slate-700 hover:bg-slate-200'
                      }`}
                    >
                      {t.label}
                    </button>
                  ))}
                </div>

                {detailTab === 'overview' && (
                  <form onSubmit={(e) => void handleSaveBindings(e)} className="space-y-4">
                    <div className="grid grid-cols-1 md:grid-cols-2 gap-3">
                      <div className="space-y-1">
                        <label htmlFor={`${fid}-erepo`} className="block text-xs font-medium text-ink">
                          绑定的本地只读代码仓目录
                        </label>
                        <input
                          id={`${fid}-erepo`}
                          type="text"
                          value={editRepoPath}
                          onChange={(e) => setEditRepoPath(e.target.value)}
                          placeholder="留空则使用默认代码仓"
                          className="w-full rounded-lg border border-line px-3 py-1.5 text-xs font-mono text-ink"
                        />
                      </div>
                      <div className="space-y-1">
                        <label htmlFor={`${fid}-egit`} className="block text-xs font-medium text-ink">
                          远端 Git 仓库 URL（参考元信息）
                        </label>
                        <input
                          id={`${fid}-egit`}
                          type="text"
                          value={editGitUrl}
                          onChange={(e) => setEditGitUrl(e.target.value)}
                          placeholder="https://git.corp.local/team/repo.git"
                          className="w-full rounded-lg border border-line px-3 py-1.5 text-xs font-mono text-ink"
                        />
                      </div>
                    </div>

                    <div className="space-y-2">
                      <div className="text-xs font-medium text-ink">
                        关联知识库集合（限定本项目内 RAG 优先检索范围，留空表示检索租户全部授权集合）
                      </div>
                      {kbCols.length === 0 ? (
                        <p className="text-xs text-muted">
                          当前租户尚无自定义知识库集合，可前往「知识库」页签创建。
                        </p>
                      ) : (
                        <div className="flex flex-wrap gap-2">
                          {kbCols.map((c) => (
                            <label
                              key={c.collection_id}
                              className="inline-flex items-center gap-1.5 px-2.5 py-1.5 rounded-lg border border-line text-xs text-ink cursor-pointer hover:bg-slate-50"
                            >
                              <input
                                type="checkbox"
                                checked={editKbIds.includes(c.collection_id)}
                                onChange={() => toggleKbBinding(c.collection_id)}
                              />
                              <span>{c.name}</span>
                              <code className="text-[10px] text-muted">{c.slug}</code>
                            </label>
                          ))}
                        </div>
                      )}
                    </div>

                    {canWrite && (
                      <button
                        type="submit"
                        disabled={savingProj}
                        className="px-4 py-1.5 rounded-lg bg-ink hover:bg-slate-800 disabled:opacity-50 text-white text-xs font-semibold"
                      >
                        {savingProj ? '保存中…' : '保存项目绑定'}
                      </button>
                    )}
                  </form>
                )}

                {detailTab === 'registers' && (
                  <div className="space-y-4">
                    <div className="rounded-xl border border-dashed border-line bg-slate-50/70 p-4 flex flex-wrap items-center justify-between gap-3">
                      <div>
                        <p className="text-xs font-semibold text-ink">
                          上传标准 CMSIS-SVD (.svd / .xml) 或自定义 YAML (.yaml / .yml) 寄存器字典
                        </p>
                        <p className="text-[11px] text-muted mt-0.5">
                          自动防 XXE 解析位域掩码与只读 (RO) 属性，立即赋能本项目的位域解码与 C 驱动 Bring-up 审校。
                        </p>
                      </div>
                      <input
                        ref={regFileRef}
                        type="file"
                        accept=".svd,.xml,.yaml,.yml"
                        onChange={(e) => {
                          const f = e.target.files?.[0];
                          if (f) {
                            void handleUploadRegSpec(f);
                            e.target.value = '';
                          }
                        }}
                        className="hidden"
                      />
                      {canWrite && (
                        <button
                          type="button"
                          onClick={() => regFileRef.current?.click()}
                          className="px-3.5 py-1.5 rounded-xl bg-ink hover:bg-slate-800 text-white text-xs font-semibold"
                        >
                          上传 SVD / YAML 字典
                        </button>
                      )}
                    </div>

                    {registers.length === 0 ? (
                      <p className="text-xs text-muted py-4 text-center">
                        该项目尚未导入自定义寄存器定义（仍可使用系统内置公开芯片字典）。
                      </p>
                    ) : (
                      <div className="overflow-x-auto rounded-xl border border-line">
                        <table className="w-full text-left text-xs border-collapse">
                          <thead className="bg-slate-50 border-b border-line">
                            <tr>
                              <th className="px-3 py-2 font-semibold text-ink">Schema ID</th>
                              <th className="px-3 py-2 font-semibold text-ink">器件 / 寄存器</th>
                              <th className="px-3 py-2 font-semibold text-ink">地址 / 位宽</th>
                              <th className="px-3 py-2 font-semibold text-ink">位域 / 属性</th>
                              <th className="px-3 py-2 font-semibold text-ink">操作</th>
                            </tr>
                          </thead>
                          <tbody>
                            {registers.map((r) => (
                              <tr key={r.reg_def_id} className="border-b border-slate-100 last:border-0">
                                <td className="px-3 py-2 font-mono text-[11px] text-ink">{r.schema_id}</td>
                                <td className="px-3 py-2 text-slate-700">
                                  <div>{r.device_name}</div>
                                  <div className="text-[11px] text-muted">{r.register_name}</div>
                                </td>
                                <td className="px-3 py-2 font-mono text-[11px] text-slate-700">
                                  {r.address} · {r.bit_width}b
                                </td>
                                <td className="px-3 py-2 text-[11px]">
                                  <span>{r.fields.length} 位域</span>
                                  {r.read_only && (
                                    <span className="ml-1.5 px-1.5 py-0.5 rounded bg-amber-50 text-amber-800 border border-amber-200 font-medium">
                                      RO 只读
                                    </span>
                                  )}
                                </td>
                                <td className="px-3 py-2">
                                  {canWrite && (
                                    <button
                                      type="button"
                                      onClick={() => void handleDeleteReg(r.reg_def_id)}
                                      className="text-rose-700 hover:underline text-[11px]"
                                    >
                                      删除
                                    </button>
                                  )}
                                </td>
                              </tr>
                            ))}
                          </tbody>
                        </table>
                      </div>
                    )}
                  </div>
                )}

                {detailTab === 'ops' && (
                  <div className="space-y-6">
                    {/* 项目问题单 */}
                    <div className="space-y-3">
                      <h4 className="text-xs font-semibold text-ink">项目自定义问题单（BYOD Issue Tickets）</h4>
                      {canWrite && (
                        <form
                          onSubmit={(e) => void handleCreateTicket(e)}
                          className="grid grid-cols-1 md:grid-cols-12 gap-2.5 rounded-xl border border-line bg-slate-50/60 p-3"
                        >
                          <input
                            type="text"
                            required
                            value={tktTitle}
                            onChange={(e) => setTktTitle(e.target.value)}
                            placeholder="问题单标题（如：单板高温下 SPI 校验超时）"
                            className="md:col-span-5 rounded-lg border border-line bg-white px-2.5 py-1.5 text-xs"
                          />
                          <input
                            type="text"
                            value={tktModule}
                            onChange={(e) => setTktModule(e.target.value)}
                            placeholder="目标模块（如 FPGA-01）"
                            className="md:col-span-2 rounded-lg border border-line bg-white px-2.5 py-1.5 text-xs"
                          />
                          <input
                            type="text"
                            value={tktVersion}
                            onChange={(e) => setTktVersion(e.target.value)}
                            placeholder="版本（如 V1.2）"
                            className="md:col-span-2 rounded-lg border border-line bg-white px-2.5 py-1.5 text-xs"
                          />
                          <select
                            aria-label="严重级别"
                            value={tktSeverity}
                            onChange={(e) =>
                              setTktSeverity(e.target.value as 'low' | 'medium' | 'high' | 'critical')
                            }
                            className="md:col-span-1 rounded-lg border border-line bg-white px-2 py-1.5 text-xs"
                          >
                            <option value="low">低</option>
                            <option value="medium">中</option>
                            <option value="high">高</option>
                            <option value="critical">严重</option>
                          </select>
                          <button
                            type="submit"
                            className="md:col-span-2 rounded-lg bg-ink hover:bg-slate-800 text-white text-xs font-semibold py-1.5"
                          >
                            录入问题单
                          </button>
                          <input
                            type="text"
                            value={tktSymptom}
                            onChange={(e) => setTktSymptom(e.target.value)}
                            placeholder="现象描述、复现条件或日志关键字（选填）"
                            className="md:col-span-12 rounded-lg border border-line bg-white px-2.5 py-1.5 text-xs"
                          />
                        </form>
                      )}
                      {tickets.length === 0 ? (
                        <p className="text-xs text-muted">暂无项目自定义问题单。</p>
                      ) : (
                        <div className="space-y-2">
                          {tickets.map((t) => (
                            <div
                              key={t.ticket_id}
                              className="rounded-xl border border-line p-3 flex flex-wrap items-center justify-between gap-2 text-xs"
                            >
                              <div className="min-w-0 flex-1">
                                <div className="flex items-center gap-2">
                                  <code className="font-mono text-[11px] bg-slate-100 px-1.5 py-0.5 rounded">
                                    {t.ticket_id}
                                  </code>
                                  <span className="font-semibold text-ink truncate">{t.title}</span>
                                  <span className="px-1.5 py-0.5 rounded-full bg-slate-100 text-[10px] text-slate-700">
                                    {t.status} · {t.severity}
                                  </span>
                                </div>
                                {t.symptom && (
                                  <p className="text-[11px] text-muted mt-1">{t.symptom}</p>
                                )}
                              </div>
                              <div className="flex items-center gap-2 shrink-0">
                                <button
                                  type="button"
                                  onClick={() =>
                                    onActivateProjectAndChat(
                                      selectedProject.project_id,
                                      `请帮我定位问题单 ${t.ticket_id}（${t.title}）：${t.symptom || '请结合项目日志、代码仓与知识库给出根因分析。'}`,
                                    )
                                  }
                                  className="text-cobalt hover:underline font-medium"
                                >
                                  带入对话定位
                                </button>
                                {canWrite && (
                                  <button
                                    type="button"
                                    onClick={() => void handleCycleTicketStatus(t)}
                                    className="text-slate-600 hover:underline"
                                  >
                                    切换状态
                                  </button>
                                )}
                              </div>
                            </div>
                          ))}
                        </div>
                      )}
                    </div>

                    {/* 南向设备连接（SSH / HTTP Webhook / 可选沙箱） */}
                    <div className="space-y-3 border-t border-line pt-4">
                      <div>
                        <h4 className="text-xs font-semibold text-ink">
                          真实南向设备与服务器连接（SouthboundDriver SPI）
                        </h4>
                        <p className="text-[11px] text-muted mt-0.5">
                          支持真实 SSH 服务器/单板（白名单只读命令 + 并发租约池 + HITL 写审批）、企业网管 HTTP Webhook（DNS 钉扎防 SSRF）及可选沙箱演练驱动。
                        </p>
                      </div>

                      {canManageConn && (
                        <form
                          onSubmit={(e) => void handleCreateConnection(e)}
                          className="grid grid-cols-1 md:grid-cols-12 gap-2.5 rounded-xl border border-line bg-slate-50/60 p-3"
                        >
                          <input
                            type="text"
                            required
                            value={connName}
                            onChange={(e) => setConnName(e.target.value)}
                            placeholder="连接名称（如：成都机房跳板机）"
                            className="md:col-span-3 rounded-lg border border-line bg-white px-2.5 py-1.5 text-xs"
                          />
                          <select
                            aria-label="南向驱动类型"
                            value={connDriver}
                            onChange={(e) =>
                              setConnDriver(e.target.value as 'ssh' | 'http_webhook' | 'simulated_lab')
                            }
                            className="md:col-span-3 rounded-lg border border-line bg-white px-2 py-1.5 text-xs"
                          >
                            <option value="ssh">SSH 真实主机 / 单板</option>
                            <option value="http_webhook">HTTP Webhook 网管</option>
                            <option value="simulated_lab">可选仿真台架沙箱</option>
                          </select>
                          {connDriver !== 'simulated_lab' && (
                            <>
                              <input
                                type="text"
                                required
                                value={connHost}
                                onChange={(e) => setConnHost(e.target.value)}
                                placeholder={
                                  connDriver === 'ssh'
                                    ? '主机 IP / 域名'
                                    : 'https://nms.corp.local/api'
                                }
                                className="md:col-span-3 rounded-lg border border-line bg-white px-2.5 py-1.5 text-xs font-mono"
                              />
                              {connDriver === 'ssh' && (
                                <>
                                  <input
                                    type="number"
                                    min={1}
                                    max={65535}
                                    value={connPort}
                                    onChange={(e) => setConnPort(Number(e.target.value))}
                                    placeholder="端口"
                                    className="md:col-span-1 rounded-lg border border-line bg-white px-2 py-1.5 text-xs font-mono"
                                  />
                                  <input
                                    type="text"
                                    value={connUser}
                                    onChange={(e) => setConnUser(e.target.value)}
                                    placeholder="SSH 账号"
                                    className="md:col-span-2 rounded-lg border border-line bg-white px-2.5 py-1.5 text-xs font-mono"
                                  />
                                </>
                              )}
                              <input
                                type="password"
                                value={connSecret}
                                onChange={(e) => setConnSecret(e.target.value)}
                                placeholder={
                                  connDriver === 'ssh'
                                    ? 'SSH 私钥 PEM（AES-GCM 加密存库，可选）'
                                    : 'Bearer Token（AES-GCM 加密存库，可选）'
                                }
                                className="md:col-span-9 rounded-lg border border-line bg-white px-2.5 py-1.5 text-xs font-mono"
                              />
                            </>
                          )}
                          <button
                            type="submit"
                            className="md:col-span-3 rounded-lg bg-ink hover:bg-slate-800 text-white text-xs font-semibold py-1.5"
                          >
                            添加南向连接
                          </button>
                        </form>
                      )}

                      {connections.length === 0 ? (
                        <p className="text-xs text-muted">
                          当前项目未挂载南向连接（生产新建项目默认干净无仿真节点，按需添加真实 SSH / HTTP 或沙箱连接）。
                        </p>
                      ) : (
                        <div className="space-y-2">
                          {connections.map((c) => (
                            <div
                              key={c.connection_id}
                              className="rounded-xl border border-line p-3 flex flex-wrap items-center justify-between gap-2 text-xs"
                            >
                              <div className="min-w-0">
                                <div className="flex items-center gap-2">
                                  <span className="font-semibold text-ink">{c.name}</span>
                                  <span className="px-1.5 py-0.5 rounded bg-slate-100 font-mono text-[10px] text-slate-700">
                                    {c.driver_type}
                                  </span>
                                  {c.last_health_status && (
                                    <span
                                      className={`px-1.5 py-0.5 rounded-full text-[10px] font-medium ${
                                        c.last_health_status === 'ok'
                                          ? 'bg-emerald-50 text-emerald-700'
                                          : 'bg-rose-50 text-rose-700'
                                      }`}
                                    >
                                      {c.last_health_status}
                                      {c.last_health_latency_ms !== null
                                        ? ` · ${c.last_health_latency_ms.toFixed(0)}ms`
                                        : ''}
                                    </span>
                                  )}
                                </div>
                                <div className="text-[11px] font-mono text-muted mt-0.5">
                                  {c.driver_type === 'ssh'
                                    ? `${c.username}@${c.host}:${c.port}`
                                    : c.host || c.connection_id}
                                  {c.secret_masked ? ` · 凭据 ${c.secret_masked}` : ''}
                                </div>
                              </div>
                              {canManageConn && (
                                <div className="flex items-center gap-2 shrink-0">
                                  <button
                                    type="button"
                                    disabled={testingConnId === c.connection_id}
                                    onClick={() => void handleTestConnection(c.connection_id)}
                                    className="px-2.5 py-1 rounded-lg border border-line hover:bg-slate-50 text-[11px] font-medium text-ink"
                                  >
                                    {testingConnId === c.connection_id ? '探测中…' : '测试连通性'}
                                  </button>
                                  <button
                                    type="button"
                                    onClick={() => void handleDeleteConnection(c.connection_id)}
                                    className="text-rose-700 hover:underline text-[11px]"
                                  >
                                    删除
                                  </button>
                                </div>
                              )}
                            </div>
                          ))}
                        </div>
                      )}
                    </div>
                  </div>
                )}
              </>
            )}
          </section>
        </div>
      </div>

      {/* 原生模态 <dialog> 删除项目确认 */}
      <dialog
        ref={delDlgRef}
        onCancel={(e) => {
          e.preventDefault();
          setPendingDeleteProj(null);
        }}
        className="studio-dialog"
      >
        <div className="p-5 space-y-4">
          <h3 className="text-sm font-semibold text-ink">确认删除项目工作区？</h3>
          <p className="text-xs text-muted leading-relaxed">
            将删除项目「<strong>{pendingDeleteProj?.name}</strong>」及其下全部自定义寄存器字典、问题单与南向连接配置（不会删除你的本地源码目录或知识库集合）。
          </p>
          <div className="flex justify-end gap-2">
            <button
              type="button"
              onClick={() => setPendingDeleteProj(null)}
              className="px-3 py-1.5 rounded-lg border border-line text-xs text-ink"
            >
              取消
            </button>
            <button
              type="button"
              onClick={() => void handleConfirmDeleteProject()}
              className="px-3 py-1.5 rounded-lg bg-rose-600 hover:bg-rose-700 text-white text-xs font-semibold"
            >
              确认删除
            </button>
          </div>
        </div>
      </dialog>
    </div>
  );
}
