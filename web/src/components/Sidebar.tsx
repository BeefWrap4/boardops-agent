import { useId, useMemo, useState } from 'react';
import type { AuthPayload, ChatSession } from '../types/api';

interface SidebarProps {
  auth: AuthPayload | null;
  sessions: ChatSession[];
  activeSessionId: string | null;
  onSelectSession: (sessionId: string) => void;
  onNewSession: () => void;
  onTogglePin: (session: ChatSession) => void;
  onRequestRename: (session: ChatSession) => void;
  onForkSession: (session: ChatSession) => void;
  onDeleteSession: (session: ChatSession) => void;
  onOpenLogin: () => void;
  onOpenAccountSettings: () => void;
  onSwitchDemo: (username: string) => void;
  onLogout: () => void;
}

export function Sidebar({
  auth,
  sessions,
  activeSessionId,
  onSelectSession,
  onNewSession,
  onTogglePin,
  onRequestRename,
  onForkSession,
  onDeleteSession,
  onOpenLogin,
  onOpenAccountSettings,
  onSwitchDemo,
  onLogout,
}: SidebarProps) {
  const searchId = useId();
  const demoSelectId = useId();
  const [query, setQuery] = useState('');
  const [collapsed, setCollapsed] = useState(false);

  const filtered = useMemo(() => {
    const q = query.trim().toLowerCase();
    if (!q) {
      return sessions;
    }
    return sessions.filter(
      (s) =>
        s.title.toLowerCase().includes(q) || s.session_id.toLowerCase().includes(q),
    );
  }, [sessions, query]);

  const principal = auth?.principal;

  if (collapsed) {
    return (
      <aside className="w-14 shrink-0 bg-sidebar border-r border-line flex flex-col items-center py-3 gap-3 min-h-0">
        <button
          type="button"
          onClick={() => setCollapsed(false)}
          title="展开侧栏"
          aria-label="展开侧栏"
          className="w-8 h-8 rounded-lg border border-line bg-white hover:bg-slate-50 text-xs font-mono text-ink"
        >
          →
        </button>
        <button
          type="button"
          onClick={onNewSession}
          title="新建对话"
          aria-label="新建对话"
          className="w-8 h-8 rounded-lg bg-ink text-white text-sm font-semibold"
        >
          +
        </button>
        {principal && principal.role !== 'guest' && (
          <button
            type="button"
            onClick={onOpenAccountSettings}
            title="账号与 API Key"
            aria-label="账号与 API Key"
            className="mt-auto w-8 h-8 rounded-lg border border-line bg-white text-[11px] font-mono text-ink"
          >
            {principal.username.slice(0, 2).toUpperCase()}
          </button>
        )}
      </aside>
    );
  }

  return (
    <aside className="w-[260px] shrink-0 bg-sidebar border-r border-line flex flex-col min-h-0">
      <div className="p-3.5 border-b border-line/70 space-y-2.5 shrink-0">
        <div className="flex items-center justify-between gap-2">
          <div className="flex items-center gap-2 min-w-0">
            <span
              className="w-6 h-6 rounded-md bg-ink text-white inline-flex items-center justify-center text-[11px] font-mono font-bold shrink-0"
              aria-hidden="true"
            >
              BO
            </span>
            <span className="font-semibold text-sm tracking-tight text-ink truncate">
              BoardOps
            </span>
          </div>
          <button
            type="button"
            onClick={() => setCollapsed(true)}
            title="折叠侧栏"
            aria-label="折叠侧栏"
            className="px-1.5 py-0.5 text-[11px] font-mono text-muted hover:text-ink border border-line bg-white rounded"
          >
            ←
          </button>
        </div>

        <button
          type="button"
          onClick={onNewSession}
          className="w-full py-2 px-3 rounded-xl bg-white hover:bg-slate-50 border border-line text-ink text-xs font-medium shadow-xs transition"
        >
          + 新建会话
        </button>

        <div>
          <label htmlFor={searchId} className="sr-only">
            筛选历史会话
          </label>
          <input
            id={searchId}
            type="search"
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            placeholder="筛选会话标题或 ID…"
            className="w-full px-2.5 py-1.5 rounded-lg bg-white border border-line text-xs text-ink placeholder:text-slate-400"
          />
        </div>
      </div>

      <div className="flex-1 overflow-y-auto scroll-thin p-2 space-y-1 min-h-0">
        <div className="px-2 py-1 flex items-center justify-between text-[11px] text-muted">
          <span>历史会话</span>
          <span className="font-mono">{filtered.length}</span>
        </div>

        {filtered.length === 0 ? (
          <p className="px-2 py-6 text-center text-xs text-muted">
            暂无匹配会话，点击上方新建开始排障。
          </p>
        ) : (
          <ul className="space-y-1">
            {filtered.map((sess) => {
              const active = sess.session_id === activeSessionId;
              const pending = Number(sess.pending_approval_count || 0);
              return (
                <li
                  key={sess.session_id}
                  className={`rounded-lg border transition ${
                    active
                      ? 'bg-white border-slate-300 shadow-xs'
                      : 'border-transparent hover:bg-slate-200/50'
                  }`}
                >
                  <button
                    type="button"
                    onClick={() => onSelectSession(sess.session_id)}
                    className="w-full px-2.5 py-2 text-left flex items-center justify-between gap-2 min-h-[34px]"
                  >
                    <span className="truncate text-xs font-medium text-ink">
                      {sess.pinned ? '📌 ' : ''}
                      {sess.title}
                    </span>
                    {pending > 0 && (
                      <span className="px-1.5 py-0.5 rounded-full bg-amber-100 text-amber-800 text-[10px] font-mono shrink-0">
                        待审 {pending}
                      </span>
                    )}
                  </button>
                  {active && (
                    <div className="px-2 pb-1.5 flex items-center gap-1 border-t border-slate-100 pt-1">
                      <button
                        type="button"
                        onClick={() => onTogglePin(sess)}
                        className="px-1.5 py-0.5 text-[10px] rounded text-muted hover:text-ink hover:bg-slate-100"
                      >
                        {sess.pinned ? '取消置顶' : '置顶'}
                      </button>
                      <button
                        type="button"
                        onClick={() => onRequestRename(sess)}
                        className="px-1.5 py-0.5 text-[10px] rounded text-muted hover:text-ink hover:bg-slate-100"
                      >
                        重命名
                      </button>
                      <button
                        type="button"
                        onClick={() => onForkSession(sess)}
                        className="px-1.5 py-0.5 text-[10px] rounded text-muted hover:text-cobalt hover:bg-blue-50"
                      >
                        分叉
                      </button>
                      <button
                        type="button"
                        onClick={() => onDeleteSession(sess)}
                        className="ml-auto px-1.5 py-0.5 text-[10px] rounded text-muted hover:text-rose-700 hover:bg-rose-50"
                      >
                        删除
                      </button>
                    </div>
                  )}
                </li>
              );
            })}
          </ul>
        )}
      </div>

      <div className="p-3 border-t border-line bg-white/80 space-y-2 shrink-0">
        {principal ? (
          <>
            <div className="flex items-center justify-between gap-2">
              <div className="min-w-0">
                <p className="text-xs font-semibold text-ink truncate">
                  {principal.display_name || principal.username}
                </p>
                <p className="text-[11px] font-mono text-muted truncate">
                  {principal.role} · L{principal.security_clearance} · {principal.dept}
                </p>
              </div>
              <button
                type="button"
                onClick={onLogout}
                className="px-2 py-1 rounded-md border border-line text-[11px] text-muted hover:text-rose-700 hover:border-rose-200"
              >
                登出
              </button>
            </div>

            {auth?.demo_accounts && auth.demo_accounts.length > 0 && (
              <div>
                <label htmlFor={demoSelectId} className="block text-[10px] text-muted mb-1">
                  演示身份快速切换（严禁免密切 admin）
                </label>
                <select
                  id={demoSelectId}
                  value={
                    auth.demo_accounts.some((d) => d.username === principal.username)
                      ? principal.username
                      : ''
                  }
                  onChange={(e) => {
                    if (e.target.value) {
                      onSwitchDemo(e.target.value);
                    }
                  }}
                  className="w-full px-2 py-1.5 rounded-lg border border-line bg-white text-xs text-ink"
                >
                  {!auth.demo_accounts.some((d) => d.username === principal.username) && (
                    <option value="">当前：{principal.username} (已密码登录)</option>
                  )}
                  {auth.demo_accounts.map((acc) => (
                    <option key={acc.username} value={acc.username}>
                      {acc.label}
                    </option>
                  ))}
                </select>
              </div>
            )}

            <div className="grid grid-cols-2 gap-1.5">
              {principal.role !== 'guest' && (
                <button
                  type="button"
                  onClick={onOpenAccountSettings}
                  className="py-1.5 px-2 rounded-lg border border-line bg-slate-50 hover:bg-slate-100 text-[11px] font-medium text-ink"
                >
                  账号与密钥
                </button>
              )}
              <button
                type="button"
                onClick={onOpenLogin}
                className={`py-1.5 px-2 rounded-lg border border-line bg-slate-50 hover:bg-slate-100 text-[11px] font-medium text-ink ${
                  principal.role === 'guest' ? 'col-span-2' : ''
                }`}
              >
                切换账号
              </button>
            </div>
          </>
        ) : (
          <button
            type="button"
            onClick={onOpenLogin}
            className="w-full py-2 px-3 rounded-lg bg-ink hover:bg-slate-800 text-white text-xs font-semibold"
          >
            登录 BoardOps 账号
          </button>
        )}
      </div>
    </aside>
  );
}
