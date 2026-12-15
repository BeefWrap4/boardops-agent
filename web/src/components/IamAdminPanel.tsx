import { useCallback, useEffect, useId, useRef, useState } from 'react';
import { ApiError, boardopsApi } from '../api/client';
import type { IamAuditRecord, IamUserRecord, PendingCheckpoint, RoleName } from '../types/api';

export function IamAdminPanel() {
  const fid = useId();
  const confirmDlgRef = useRef<HTMLDialogElement | null>(null);

  const [users, setUsers] = useState<IamUserRecord[]>([]);
  const [checkpoints, setCheckpoints] = useState<PendingCheckpoint[]>([]);
  const [auditLogs, setAuditLogs] = useState<IamAuditRecord[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  const [username, setUsername] = useState('');
  const [displayName, setDisplayName] = useState('');
  const [password, setPassword] = useState('');
  const [role, setRole] = useState<RoleName>('engineer');
  const [dept, setDept] = useState('general');
  const [clearance, setClearance] = useState(1);
  const [creating, setCreating] = useState(false);

  const [quotaRpm, setQuotaRpm] = useState(120);
  const [quotaDailyTokens, setQuotaDailyTokens] = useState(50_000_000);

  const [pendingToggleUser, setPendingToggleUser] = useState<IamUserRecord | null>(null);

  const loadGovernance = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const [ckptsRes, usersRes, auditRes] = await Promise.allSettled([
        boardopsApi.listOpsToolCheckpoints(40),
        boardopsApi.listIamUsers(),
        boardopsApi.listIamAuditLogs(40),
      ]);
      if (ckptsRes.status === 'fulfilled') {
        setCheckpoints(ckptsRes.value);
      } else if (ckptsRes.reason instanceof ApiError && ckptsRes.reason.status === 403) {
        setError('治理审计视图仅对管理员角色（oncall_admin / platform_admin）开放。');
      }
      if (usersRes.status === 'fulfilled') {
        setUsers(usersRes.value);
      }
      if (auditRes.status === 'fulfilled') {
        setAuditLogs(auditRes.value);
      }
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void loadGovernance();
  }, [loadGovernance]);

  useEffect(() => {
    const dlg = confirmDlgRef.current;
    if (!dlg) {
      return;
    }
    if (pendingToggleUser && !dlg.open) {
      dlg.showModal();
    } else if (!pendingToggleUser && dlg.open) {
      dlg.close();
    }
  }, [pendingToggleUser]);

  const handleCreateUser = async (e: React.FormEvent) => {
    e.preventDefault();
    setCreating(true);
    setError(null);
    setNotice(null);
    try {
      const created = await boardopsApi.createIamUser({
        username: username.trim(),
        display_name: displayName.trim() || username.trim(),
        password,
        role,
        dept: dept.trim() || 'general',
        security_clearance: clearance,
      });
      setUsername('');
      setDisplayName('');
      setPassword('');
      setNotice(`已创建用户「${created.username}」（角色：${created.role}）。`);
      await loadGovernance();
    } catch (err) {
      setError(err instanceof Error ? err.message : '创建用户失败。');
    } finally {
      setCreating(false);
    }
  };

  const confirmToggleUser = async () => {
    if (!pendingToggleUser) {
      return;
    }
    setError(null);
    try {
      await boardopsApi.updateIamUser(pendingToggleUser.user_id, {
        is_active: !pendingToggleUser.is_active,
      });
      setNotice(
        `已${pendingToggleUser.is_active ? '停用' : '启用'}账号「${pendingToggleUser.username}」。`,
      );
      setPendingToggleUser(null);
      await loadGovernance();
    } catch (err) {
      setError(err instanceof Error ? err.message : '更新账号状态失败。');
      setPendingToggleUser(null);
    }
  };

  const handleSaveQuota = async (e: React.FormEvent) => {
    e.preventDefault();
    setError(null);
    setNotice(null);
    try {
      await boardopsApi.updateTenantQuota(quotaRpm, quotaDailyTokens);
      setNotice(`已更新当前租户限流配额（${quotaRpm} RPM / ${quotaDailyTokens.toLocaleString()} tok/日）。`);
      await loadGovernance();
    } catch (err) {
      setError(err instanceof Error ? err.message : '更新租户配额失败。');
    }
  };

  return (
    <div className="h-full overflow-y-auto p-6">
      <div className="max-w-6xl mx-auto space-y-6">
        <div>
          <h2 className="text-base font-semibold text-ink">企业 IAM 治理与高危操作只读审计</h2>
          <p className="text-xs text-muted mt-0.5">
            严格分离「治理后台」与「会话内审批执行」：本页提供用户/密级/租户配额管理与高危写工具只读审计账本，绝不提供后台代审批按钮，确保审批必须由值班工程师在对话上下文中核验完成。
          </p>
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

        {loading ? (
          <div className="rounded-2xl border border-line bg-white p-6 text-xs text-muted">
            加载 IAM 与审计数据中…
          </div>
        ) : (
          <>
            <div className="grid grid-cols-1 lg:grid-cols-12 gap-5 items-start">
              <section className="lg:col-span-7 rounded-2xl border border-line bg-white p-4 space-y-3 shadow-xs">
                <h3 className="text-xs font-semibold text-ink">租户成员清单（{users.length}）</h3>
                {users.length === 0 ? (
                  <p className="text-xs text-muted">仅 platform_admin 可查看和管理租户成员清单。</p>
                ) : (
                  <div className="overflow-x-auto">
                    <table className="w-full text-left text-xs">
                      <thead>
                        <tr className="border-b border-line text-[11px] text-muted">
                          <th className="py-2 pr-3 font-medium">用户</th>
                          <th className="py-2 pr-3 font-medium">角色 / 密级</th>
                          <th className="py-2 pr-3 font-medium">状态</th>
                          <th className="py-2 font-medium text-right">治理操作</th>
                        </tr>
                      </thead>
                      <tbody>
                        {users.map((u) => (
                          <tr key={u.user_id} className="border-b border-slate-100 last:border-0">
                            <td className="py-2 pr-3">
                              <div className="font-medium text-ink">{u.username}</div>
                              <div className="text-[11px] text-muted">
                                {u.display_name} · {u.dept}
                              </div>
                            </td>
                            <td className="py-2 pr-3 font-mono text-[11px]">
                              {u.role} · L{u.security_clearance}
                            </td>
                            <td className="py-2 pr-3">
                              <span
                                className={`px-2 py-0.5 rounded-full text-[11px] ${
                                  u.is_active
                                    ? 'bg-emerald-50 text-emerald-700'
                                    : 'bg-slate-100 text-slate-500'
                                }`}
                              >
                                {u.is_active ? '启用' : '已停用'}
                              </span>
                            </td>
                            <td className="py-2 text-right">
                              <button
                                type="button"
                                onClick={() => setPendingToggleUser(u)}
                                className="px-2.5 py-1 rounded border border-line hover:bg-slate-50 text-[11px] text-ink"
                              >
                                {u.is_active ? '停用' : '启用'}
                              </button>
                            </td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                )}
              </section>

              <section className="lg:col-span-5 space-y-4">
                <form
                  onSubmit={(e) => void handleCreateUser(e)}
                  className="rounded-2xl border border-line bg-white p-4 space-y-3 shadow-xs"
                >
                  <h3 className="text-xs font-semibold text-ink">新建租户成员</h3>
                  <div className="grid grid-cols-2 gap-2.5">
                    <div className="space-y-1">
                      <label htmlFor={`${fid}-u`} className="block text-[11px] text-ink">
                        用户名
                      </label>
                      <input
                        id={`${fid}-u`}
                        type="text"
                        required
                        value={username}
                        onChange={(e) => setUsername(e.target.value)}
                        className="w-full rounded-lg border border-line px-2.5 py-1.5 text-xs"
                      />
                    </div>
                    <div className="space-y-1">
                      <label htmlFor={`${fid}-dn`} className="block text-[11px] text-ink">
                        显示名
                      </label>
                      <input
                        id={`${fid}-dn`}
                        type="text"
                        value={displayName}
                        onChange={(e) => setDisplayName(e.target.value)}
                        className="w-full rounded-lg border border-line px-2.5 py-1.5 text-xs"
                      />
                    </div>
                  </div>
                  <div className="space-y-1">
                    <label htmlFor={`${fid}-pw`} className="block text-[11px] text-ink">
                      初始密码（≥8 位）
                    </label>
                    <input
                      id={`${fid}-pw`}
                      type="password"
                      required
                      minLength={8}
                      value={password}
                      onChange={(e) => setPassword(e.target.value)}
                      className="w-full rounded-lg border border-line px-2.5 py-1.5 text-xs"
                    />
                  </div>
                  <div className="grid grid-cols-3 gap-2">
                    <div className="space-y-1">
                      <label htmlFor={`${fid}-role`} className="block text-[11px] text-ink">
                        角色
                      </label>
                      <select
                        id={`${fid}-role`}
                        value={role}
                        onChange={(e) => setRole(e.target.value as RoleName)}
                        className="w-full rounded-lg border border-line px-2 py-1.5 text-xs bg-white"
                      >
                        <option value="viewer">viewer</option>
                        <option value="engineer">engineer</option>
                        <option value="oncall_admin">oncall_admin</option>
                        <option value="platform_admin">platform_admin</option>
                      </select>
                    </div>
                    <div className="space-y-1">
                      <label htmlFor={`${fid}-dept`} className="block text-[11px] text-ink">
                        部门
                      </label>
                      <input
                        id={`${fid}-dept`}
                        type="text"
                        value={dept}
                        onChange={(e) => setDept(e.target.value)}
                        className="w-full rounded-lg border border-line px-2 py-1.5 text-xs font-mono"
                      />
                    </div>
                    <div className="space-y-1">
                      <label htmlFor={`${fid}-clr`} className="block text-[11px] text-ink">
                        密级
                      </label>
                      <select
                        id={`${fid}-clr`}
                        value={clearance}
                        onChange={(e) => setClearance(Number(e.target.value))}
                        className="w-full rounded-lg border border-line px-2 py-1.5 text-xs bg-white"
                      >
                        <option value={0}>L0</option>
                        <option value={1}>L1</option>
                        <option value={2}>L2</option>
                      </select>
                    </div>
                  </div>
                  <button
                    type="submit"
                    disabled={creating}
                    className="w-full py-1.5 rounded-lg bg-ink hover:bg-slate-800 text-white text-xs font-semibold"
                  >
                    {creating ? '创建中…' : '创建成员'}
                  </button>
                </form>

                <form
                  onSubmit={(e) => void handleSaveQuota(e)}
                  className="rounded-2xl border border-line bg-white p-4 space-y-3 shadow-xs"
                >
                  <h3 className="text-xs font-semibold text-ink">租户 FinOps 配额治理</h3>
                  <div className="grid grid-cols-2 gap-2.5">
                    <div className="space-y-1">
                      <label htmlFor={`${fid}-rpm`} className="block text-[11px] text-ink">
                        每分钟请求上限 (RPM)
                      </label>
                      <input
                        id={`${fid}-rpm`}
                        type="number"
                        min={0}
                        value={quotaRpm}
                        onChange={(e) => setQuotaRpm(Number(e.target.value))}
                        className="w-full rounded-lg border border-line px-2.5 py-1.5 text-xs font-mono"
                      />
                    </div>
                    <div className="space-y-1">
                      <label htmlFor={`${fid}-tok`} className="block text-[11px] text-ink">
                        每日 Token 配额
                      </label>
                      <input
                        id={`${fid}-tok`}
                        type="number"
                        min={0}
                        value={quotaDailyTokens}
                        onChange={(e) => setQuotaDailyTokens(Number(e.target.value))}
                        className="w-full rounded-lg border border-line px-2.5 py-1.5 text-xs font-mono"
                      />
                    </div>
                  </div>
                  <button
                    type="submit"
                    className="w-full py-1.5 rounded-lg border border-line hover:bg-slate-50 text-xs font-semibold text-ink"
                  >
                    更新租户配额
                  </button>
                </form>
              </section>
            </div>

            {/* 只读高危审批审计账本（零代审批按钮） */}
            <section className="rounded-2xl border border-line bg-white p-4 space-y-3 shadow-xs">
              <div className="flex items-center justify-between">
                <h3 className="text-xs font-semibold text-ink">
                  高危工具 HITL 审批只读审计账本（{checkpoints.length}）
                </h3>
                <span className="text-[11px] text-muted">严格只读 · 审批须在对话上下文内完成</span>
              </div>
              {checkpoints.length === 0 ? (
                <p className="text-xs text-muted">暂无高危写操作审批记录。</p>
              ) : (
                <div className="overflow-x-auto">
                  <table className="w-full text-left text-xs">
                    <thead>
                      <tr className="border-b border-line text-[11px] text-muted">
                        <th className="py-1.5 pr-3">Checkpoint</th>
                        <th className="py-1.5 pr-3">工具</th>
                        <th className="py-1.5 pr-3">风险</th>
                        <th className="py-1.5">状态</th>
                      </tr>
                    </thead>
                    <tbody>
                      {checkpoints.map((cp) => (
                        <tr key={cp.checkpoint_id} className="border-b border-slate-100 last:border-0">
                          <td className="py-2 pr-3 font-mono text-[11px]">{cp.checkpoint_id}</td>
                          <td className="py-2 pr-3 font-mono text-[11px]">
                            {cp.plugin} / {cp.tool_name}
                          </td>
                          <td className="py-2 pr-3">{cp.risk_level}</td>
                          <td className="py-2 font-mono text-[11px]">{cp.status || 'pending'}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              )}
            </section>

            {/* IAM 不可变审计日志 */}
            <section className="rounded-2xl border border-line bg-white p-4 space-y-3 shadow-xs">
              <h3 className="text-xs font-semibold text-ink">
                IAM 不可变审计日志（最近 {auditLogs.length} 条）
              </h3>
              {auditLogs.length === 0 ? (
                <p className="text-xs text-muted">暂无 IAM 审计记录。</p>
              ) : (
                <div className="overflow-x-auto max-h-64 overflow-y-auto">
                  <table className="w-full text-left text-xs">
                    <thead>
                      <tr className="border-b border-line text-[11px] text-muted">
                        <th className="py-1.5 pr-3">时间</th>
                        <th className="py-1.5 pr-3">动作</th>
                        <th className="py-1.5 pr-3">操作人</th>
                        <th className="py-1.5">目标 / 详情</th>
                      </tr>
                    </thead>
                    <tbody>
                      {auditLogs.map((log) => (
                        <tr key={log.audit_id} className="border-b border-slate-100 last:border-0">
                          <td className="py-1.5 pr-3 font-mono text-[11px] text-muted whitespace-nowrap">
                            {log.created_at}
                          </td>
                          <td className="py-1.5 pr-3 font-mono text-[11px] text-ink">{log.action}</td>
                          <td className="py-1.5 pr-3 font-mono text-[11px]">{log.actor_user_id}</td>
                          <td className="py-1.5 font-mono text-[11px] text-muted truncate max-w-md">
                            {log.target_id} {JSON.stringify(log.detail)}
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              )}
            </section>
          </>
        )}
      </div>

      <dialog
        ref={confirmDlgRef}
        onCancel={(e) => {
          e.preventDefault();
          setPendingToggleUser(null);
        }}
        className="rounded-2xl border border-line p-6 max-w-sm w-full shadow-xl backdrop:bg-slate-900/35"
      >
        <h3 className="text-sm font-semibold text-ink">确认变更账号状态？</h3>
        <p className="text-xs text-muted mt-2 leading-relaxed">
          确认要{pendingToggleUser?.is_active ? '停用' : '启用'}用户「{pendingToggleUser?.username}」吗？此操作将写入不可变 IAM 审计日志。
        </p>
        <div className="mt-5 flex justify-end gap-2">
          <button
            type="button"
            onClick={() => setPendingToggleUser(null)}
            className="px-3.5 py-1.5 rounded-lg border border-line text-xs text-ink"
          >
            取消
          </button>
          <button
            type="button"
            onClick={() => void confirmToggleUser()}
            className="px-3.5 py-1.5 rounded-lg bg-ink hover:bg-slate-800 text-white text-xs font-semibold"
          >
            确认执行
          </button>
        </div>
      </dialog>
    </div>
  );
}
