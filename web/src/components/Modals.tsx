import { useEffect, useId, useRef, useState } from 'react';

interface LoginDialogProps {
  open: boolean;
  onClose: () => void;
  onSubmit: (username: string, password: string) => Promise<void>;
}

/**
 * 原生模态 <dialog> 登录弹窗：遵循 Modern Web Guidance，使用 showModal() 与 <form method="dialog">，
 * 不额外添加冗余 role="dialog"/aria-modal 或手写 focus trap。
 */
export function LoginDialog({ open, onClose, onSubmit }: LoginDialogProps) {
  const dialogRef = useRef<HTMLDialogElement | null>(null);
  const titleId = useId();
  const userId = useId();
  const passId = useId();

  const [username, setUsername] = useState('oncall_lead');
  const [password, setPassword] = useState('');
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    const dlg = dialogRef.current;
    if (!dlg) {
      return;
    }
    if (open && !dlg.open) {
      setError(null);
      dlg.showModal();
    } else if (!open && dlg.open) {
      dlg.close();
    }
  }, [open]);

  const handleNativeClose = () => {
    const dlg = dialogRef.current;
    if (dlg) {
      dlg.returnValue = '';
    }
    onClose();
  };

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!username.trim() || !password) {
      setError('请输入用户名和密码。');
      return;
    }
    setSubmitting(true);
    setError(null);
    try {
      await onSubmit(username.trim(), password);
      setPassword('');
      dialogRef.current?.close('submitted');
    } catch (err) {
      setError(err instanceof Error ? err.message : '登录失败，请检查账号或密码。');
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <dialog
      ref={dialogRef}
      className="studio-dialog"
      aria-labelledby={titleId}
      onClose={handleNativeClose}
    >
      <div className="p-6 space-y-4">
        <div className="flex items-start justify-between gap-3">
          <div>
            <h1 id={titleId} className="text-base font-semibold text-ink">
              账号密码登录（JWT + HttpOnly Cookie）
            </h1>
            <p className="mt-1 text-xs text-muted">
              进入管理员权限必须走密码验签，禁止免密切 admin。
            </p>
          </div>
          <form method="dialog">
            <button
              type="submit"
              value="cancel"
              aria-label="关闭登录弹窗"
              className="min-w-[28px] min-h-[28px] rounded-lg text-muted hover:text-ink hover:bg-slate-100 inline-flex items-center justify-center transition"
            >
              ✕
            </button>
          </form>
        </div>

        <form onSubmit={handleSubmit} className="space-y-3">
          <div>
            <label htmlFor={userId} className="block text-xs font-medium text-ink mb-1">
              用户名
            </label>
            <input
              id={userId}
              type="text"
              autoComplete="username"
              autoFocus
              required
              value={username}
              onChange={(e) => setUsername(e.target.value)}
              className="w-full px-3 py-2 rounded-lg border border-line text-sm text-ink bg-white"
            />
          </div>

          <div>
            <label htmlFor={passId} className="block text-xs font-medium text-ink mb-1">
              密码
            </label>
            <input
              id={passId}
              type="password"
              autoComplete="current-password"
              required
              value={password}
              onChange={(e) => setPassword(e.target.value)}
              className="w-full px-3 py-2 rounded-lg border border-line text-sm text-ink bg-white"
            />
          </div>

          {error && (
            <p role="alert" className="text-xs text-rose-700 bg-rose-50 border border-rose-200 rounded-lg px-3 py-2">
              {error}
            </p>
          )}

          <div className="flex items-center justify-end gap-2 pt-2">
            <button
              type="button"
              onClick={() => dialogRef.current?.close('cancel')}
              className="px-3.5 py-2 rounded-lg border border-line bg-white hover:bg-slate-50 text-xs font-medium text-slate-700"
            >
              取消
            </button>
            <button
              type="submit"
              disabled={submitting}
              className="px-4 py-2 rounded-lg bg-ink hover:bg-slate-800 disabled:opacity-50 text-white text-xs font-semibold"
            >
              {submitting ? '验签中…' : '登录并签发会话'}
            </button>
          </div>
        </form>
      </div>
    </dialog>
  );
}

interface RenameSessionDialogProps {
  open: boolean;
  initialTitle: string;
  onClose: () => void;
  onConfirm: (nextTitle: string) => Promise<void>;
}

export function RenameSessionDialog({
  open,
  initialTitle,
  onClose,
  onConfirm,
}: RenameSessionDialogProps) {
  const dialogRef = useRef<HTMLDialogElement | null>(null);
  const titleId = useId();
  const inputId = useId();
  const [title, setTitle] = useState(initialTitle);
  const [saving, setSaving] = useState(false);

  useEffect(() => {
    setTitle(initialTitle);
  }, [initialTitle, open]);

  useEffect(() => {
    const dlg = dialogRef.current;
    if (!dlg) {
      return;
    }
    if (open && !dlg.open) {
      dlg.showModal();
    } else if (!open && dlg.open) {
      dlg.close();
    }
  }, [open]);

  const handleNativeClose = () => {
    if (dialogRef.current) {
      dialogRef.current.returnValue = '';
    }
    onClose();
  };

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    const clean = title.trim();
    if (!clean) {
      return;
    }
    setSaving(true);
    try {
      await onConfirm(clean);
      dialogRef.current?.close('saved');
    } finally {
      setSaving(false);
    }
  };

  return (
    <dialog
      ref={dialogRef}
      className="studio-dialog"
      aria-labelledby={titleId}
      onClose={handleNativeClose}
    >
      <form onSubmit={handleSubmit} className="p-6 space-y-4">
        <h1 id={titleId} className="text-base font-semibold text-ink">
          重命名会话
        </h1>
        <div>
          <label htmlFor={inputId} className="block text-xs font-medium text-ink mb-1">
            会话标题
          </label>
          <input
            id={inputId}
            type="text"
            autoFocus
            required
            maxLength={128}
            value={title}
            onChange={(e) => setTitle(e.target.value)}
            className="w-full px-3 py-2 rounded-lg border border-line text-sm text-ink bg-white"
          />
        </div>
        <div className="flex items-center justify-end gap-2">
          <button
            type="button"
            onClick={() => dialogRef.current?.close('cancel')}
            className="px-3.5 py-2 rounded-lg border border-line bg-white hover:bg-slate-50 text-xs font-medium text-slate-700"
          >
            取消
          </button>
          <button
            type="submit"
            disabled={saving || !title.trim()}
            className="px-4 py-2 rounded-lg bg-cobalt hover:bg-blue-700 disabled:opacity-50 text-white text-xs font-semibold"
          >
            {saving ? '保存中…' : '保存'}
          </button>
        </div>
      </form>
    </dialog>
  );
}
