import { useCallback, useEffect, useId, useRef, useState } from 'react';
import { boardopsApi } from '../api/client';
import type { ApiKeyRecord, Principal } from '../types/api';

interface AccountSettingsDialogProps {
  open: boolean;
  principal: Principal | null;
  onClose: () => void;
  onAuthRefreshed?: () => void;
}

const SCOPE_OPTIONS = [
  { id: 'rag', label: 'rag（知识库与 Dify 检索）' },
  { id: 'chat', label: 'chat（对话流式交互）' },
  { id: 'tools:read', label: 'tools:read（只读工具与日志）' },
  { id: 'tools:write', label: 'tools:write（文档上传与审批）' },
];

export function AccountSettingsDialog({
  open,
  principal,
  onClose,
  onAuthRefreshed,
}: AccountSettingsDialogProps) {
  const dlgRef = useRef<HTMLDialogElement | null>(null);
  const fid = useId();

  const [tab, setTab] = useState<'password' | 'keys'>('keys');
  const [curPw, setCurPw] = useState('');
  const [newPw, setNewPw] = useState('');
  const [confirmPw, setConfirmPw] = useState('');
  const [pwBusy, setPwBusy] = useState(false);

  const [keys, setKeys] = useState<ApiKeyRecord[]>([]);
  const [keysLoading, setKeysLoading] = useState(false);
  const [newKeyName, setNewKeyName] = useState('');
  const [selectedScopes, setSelectedScopes] = useState<string[]>(['rag', 'tools:read']);
  const [createdPlaintext, setCreatedPlaintext] = useState<string | null>(null);

  const [notice, setNotice] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  const loadKeys = useCallback(async () => {
    if (!principal || principal.role === 'guest') {
      return;
    }
    setKeysLoading(true);
    try {
      const list = await boardopsApi.listMyApiKeys();
      setKeys(list);
    } catch (err) {
      setError(err instanceof Error ? err.message : '加载 API Key 列表失败。');
    } finally {
      setKeysLoading(false);
    }
  }, [principal]);

  useEffect(() => {
    const dlg = dlgRef.current;
    if (!dlg) {
      return;
    }
    if (open) {
      if (!dlg.open) {
        dlg.showModal();
      }
      setNotice(null);
      setError(null);
      setCreatedPlaintext(null);
      void loadKeys();
    } else if (dlg.open) {
      dlg.close();
    }
  }, [open, loadKeys]);

  const handlePasswordSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    setError(null);
    setNotice(null);
    if (newPw.length < 12) {
      setError('新密码长度不得少于 12 位。');
      return;
    }
    if (newPw !== confirmPw) {
      setError('两次输入的新密码不一致。');
      return;
    }
    setPwBusy(true);
    try {
      await boardopsApi.changePassword(curPw, newPw);
      setCurPw('');
      setNewPw('');
      setConfirmPw('');
      setNotice('密码已修改并自动轮换会话令牌。');
      onAuthRefreshed?.();
    } catch (err) {
      setError(err instanceof Error ? err.message : '修改密码失败。');
    } finally {
      setPwBusy(false);
    }
  };

  const handleCreateKey = async (e: React.FormEvent) => {
    e.preventDefault();
    setError(null);
    setNotice(null);
    if (!newKeyName.trim()) {
      return;
    }
    try {
      const rec = await boardopsApi.createMyApiKey(newKeyName.trim(), selectedScopes);
      setCreatedPlaintext(rec.plaintext_key || null);
      setNewKeyName('');
      setNotice('已签发 Scoped API Key，明文仅本次显示，请立即妥善保存。');
      await loadKeys();
    } catch (err) {
      setError(err instanceof Error ? err.message : '签发 API Key 失败。');
    }
  };

  const handleRevokeKey = async (keyId: string) => {
    setError(null);
    try {
      await boardopsApi.revokeMyApiKey(keyId);
      setNotice(`已吊销密钥 ${keyId}。`);
      await loadKeys();
    } catch (err) {
      setError(err instanceof Error ? err.message : '吊销 API Key 失败。');
    }
  };

  const toggleScope = (sc: string) => {
    setSelectedScopes((prev) =>
      prev.includes(sc) ? prev.filter((x) => x !== sc) : [...prev, sc],
    );
  };

  return (
    <dialog
      ref={dlgRef}
      onCancel={(e) => {
        e.preventDefault();
        onClose();
      }}
      className="rounded-2xl border border-line p-0 max-w-xl w-full shadow-2xl backdrop:bg-slate-900/40"
    >
      <div className="p-6 space-y-4">
        <div className="flex items-center justify-between gap-3 border-b border-line pb-3">
          <div>
            <h2 className="text-sm font-semibold text-ink">个人账号与 API 凭据</h2>
            {principal && (
              <p className="text-[11px] font-mono text-muted mt-0.5">
                {principal.username} · {principal.role} · L{principal.security_clearance} ·{' '}
                {principal.dept}
              </p>
            )}
          </div>
          <button
            type="button"
            onClick={onClose}
            className="px-2.5 py-1 rounded-lg border border-line text-xs text-muted hover:text-ink"
          >
            关闭
          </button>
        </div>

        <div className="inline-flex rounded-xl bg-slate-100 p-0.5 text-xs">
          <button
            type="button"
            onClick={() => setTab('keys')}
            className={`px-3 py-1 rounded-lg font-medium ${
              tab === 'keys' ? 'bg-white text-ink shadow-xs' : 'text-slate-600'
            }`}
          >
            Scoped API Key
          </button>
          <button
            type="button"
            onClick={() => setTab('password')}
            className={`px-3 py-1 rounded-lg font-medium ${
              tab === 'password' ? 'bg-white text-ink shadow-xs' : 'text-slate-600'
            }`}
          >
            修改登录密码
          </button>
        </div>

        {notice && (
          <div
            role="status"
            className="rounded-xl border border-emerald-200 bg-emerald-50 px-3 py-2 text-xs text-emerald-800"
          >
            {notice}
          </div>
        )}
        {error && (
          <div
            role="alert"
            className="rounded-xl border border-rose-200 bg-rose-50 px-3 py-2 text-xs text-rose-700"
          >
            {error}
          </div>
        )}

        {tab === 'keys' ? (
          <div className="space-y-4">
            {createdPlaintext && (
              <div className="rounded-xl border border-amber-300 bg-amber-50 p-3 space-y-1.5">
                <p className="text-xs font-semibold text-amber-900">
                  新签发明文 API Key（关闭后无法再次查看）：
                </p>
                <div className="flex items-center gap-2">
                  <code className="flex-1 bg-white border border-amber-200 rounded px-2 py-1 text-xs font-mono text-ink break-all">
                    {createdPlaintext}
                  </code>
                  <button
                    type="button"
                    onClick={() => void navigator.clipboard?.writeText(createdPlaintext)}
                    className="px-2.5 py-1 rounded-lg bg-amber-700 text-white text-xs font-medium shrink-0"
                  >
                    复制
                  </button>
                </div>
              </div>
            )}

            <form onSubmit={(e) => void handleCreateKey(e)} className="space-y-3 rounded-xl border border-line p-3.5 bg-slate-50/60">
              <div className="space-y-1">
                <label htmlFor={`${fid}-kname`} className="block text-xs font-medium text-ink">
                  签发新 Scoped API Key（供 Dify / CLI / 自动化脚本调用）
                </label>
                <input
                  id={`${fid}-kname`}
                  type="text"
                  required
                  value={newKeyName}
                  onChange={(e) => setNewKeyName(e.target.value)}
                  placeholder="例如：dify-external-kb-readonly"
                  className="w-full rounded-lg border border-line bg-white px-3 py-1.5 text-xs text-ink"
                />
              </div>
              <div className="flex flex-wrap gap-2">
                {SCOPE_OPTIONS.map((sc) => (
                  <label
                    key={sc.id}
                    className="inline-flex items-center gap-1.5 text-[11px] text-ink bg-white px-2 py-1 rounded border border-line cursor-pointer"
                  >
                    <input
                      type="checkbox"
                      checked={selectedScopes.includes(sc.id)}
                      onChange={() => toggleScope(sc.id)}
                    />
                    {sc.label}
                  </label>
                ))}
              </div>
              <button
                type="submit"
                disabled={selectedScopes.length === 0}
                className="px-4 py-1.5 rounded-lg bg-ink hover:bg-slate-800 disabled:opacity-40 text-white text-xs font-semibold"
              >
                签发密钥
              </button>
            </form>

            <div className="space-y-2 max-h-56 overflow-y-auto">
              {keysLoading ? (
                <p className="text-xs text-muted">加载中…</p>
              ) : keys.length === 0 ? (
                <p className="text-xs text-muted">当前尚未签发个人 API Key。</p>
              ) : (
                keys.map((k) => (
                  <div
                    key={k.key_id}
                    className="rounded-xl border border-line px-3 py-2 flex items-center justify-between gap-2 text-xs"
                  >
                    <div className="min-w-0">
                      <div className="font-medium text-ink truncate">
                        {k.name}{' '}
                        <code className="text-[11px] text-muted ml-1">{k.key_prefix}…</code>
                      </div>
                      <div className="text-[11px] font-mono text-muted">
                        scopes: {k.scopes.join(', ')}
                        {k.revoked_at ? ' · 已吊销' : ''}
                      </div>
                    </div>
                    {!k.revoked_at && (
                      <button
                        type="button"
                        onClick={() => void handleRevokeKey(k.key_id)}
                        className="px-2.5 py-1 rounded-lg border border-rose-200 text-rose-700 hover:bg-rose-50 text-[11px] shrink-0"
                      >
                        吊销
                      </button>
                    )}
                  </div>
                ))
              )}
            </div>
          </div>
        ) : (
          <form onSubmit={(e) => void handlePasswordSubmit(e)} className="space-y-3">
            <div className="space-y-1">
              <label htmlFor={`${fid}-cur`} className="block text-xs font-medium text-ink">
                当前密码
              </label>
              <input
                id={`${fid}-cur`}
                type="password"
                required
                autoComplete="current-password"
                value={curPw}
                onChange={(e) => setCurPw(e.target.value)}
                className="w-full rounded-lg border border-line px-3 py-1.5 text-xs text-ink"
              />
            </div>
            <div className="space-y-1">
              <label htmlFor={`${fid}-new`} className="block text-xs font-medium text-ink">
                新密码（≥12 位，至少两种字符组合）
              </label>
              <input
                id={`${fid}-new`}
                type="password"
                required
                minLength={12}
                autoComplete="new-password"
                value={newPw}
                onChange={(e) => setNewPw(e.target.value)}
                className="w-full rounded-lg border border-line px-3 py-1.5 text-xs text-ink"
              />
            </div>
            <div className="space-y-1">
              <label htmlFor={`${fid}-cf`} className="block text-xs font-medium text-ink">
                确认新密码
              </label>
              <input
                id={`${fid}-cf`}
                type="password"
                required
                minLength={12}
                autoComplete="new-password"
                value={confirmPw}
                onChange={(e) => setConfirmPw(e.target.value)}
                className="w-full rounded-lg border border-line px-3 py-1.5 text-xs text-ink"
              />
            </div>
            <div className="flex justify-end pt-1">
              <button
                type="submit"
                disabled={pwBusy}
                className="px-4 py-1.5 rounded-lg bg-ink hover:bg-slate-800 disabled:opacity-50 text-white text-xs font-semibold"
              >
                {pwBusy ? '提交中…' : '更新密码'}
              </button>
            </div>
          </form>
        )}
      </div>
    </dialog>
  );
}
