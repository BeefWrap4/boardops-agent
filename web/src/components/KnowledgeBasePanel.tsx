import { useCallback, useEffect, useId, useRef, useState } from 'react';
import { boardopsApi } from '../api/client';
import type { KbCollectionRecord, KbDocumentRecord } from '../types/api';

function formatBytes(bytes: number): string {
  if (bytes < 1024) {
    return `${bytes} B`;
  }
  if (bytes < 1024 * 1024) {
    return `${(bytes / 1024).toFixed(1)} KB`;
  }
  return `${(bytes / (1024 * 1024)).toFixed(2)} MB`;
}

export function KnowledgeBasePanel() {
  const fid = useId();
  const fileInputRef = useRef<HTMLInputElement | null>(null);
  const delDlgRef = useRef<HTMLDialogElement | null>(null);

  const [collections, setCollections] = useState<KbCollectionRecord[]>([]);
  const [selectedColId, setSelectedColId] = useState<string>('');
  const [documents, setDocuments] = useState<KbDocumentRecord[]>([]);
  const [canWrite, setCanWrite] = useState(false);
  const [loading, setLoading] = useState(true);

  const [colName, setColName] = useState('');
  const [colDesc, setColDesc] = useState('');
  const [colSecLevel, setColSecLevel] = useState(0);
  const [colDepts, setColDepts] = useState('public');
  const [creatingCol, setCreatingCol] = useState(false);

  const [uploadSecLevel, setUploadSecLevel] = useState(0);
  const [uploadDepts, setUploadDepts] = useState('public');
  const [uploading, setUploading] = useState(false);
  const [dragActive, setDragActive] = useState(false);

  const [notice, setNotice] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [pendingDeleteCol, setPendingDeleteCol] = useState<KbCollectionRecord | null>(null);

  const loadData = useCallback(
    async (colIdOverride?: string) => {
      setLoading(true);
      setError(null);
      try {
        const colPayload = await boardopsApi.listKbCollections();
        setCollections(colPayload.collections);
        setCanWrite(colPayload.can_write);
        const effCol =
          colIdOverride !== undefined
            ? colIdOverride
            : selectedColId && colPayload.collections.some((c) => c.collection_id === selectedColId)
              ? selectedColId
              : (colPayload.collections[0]?.collection_id ?? '');
        setSelectedColId(effCol);
        const docList = await boardopsApi.listKbDocuments(effCol || undefined);
        setDocuments(docList);
      } catch (err) {
        setError(err instanceof Error ? err.message : '加载知识库数据失败。');
      } finally {
        setLoading(false);
      }
    },
    [selectedColId],
  );

  useEffect(() => {
    void loadData();
  }, [loadData]);

  useEffect(() => {
    const dlg = delDlgRef.current;
    if (!dlg) {
      return;
    }
    if (pendingDeleteCol && !dlg.open) {
      dlg.showModal();
    } else if (!pendingDeleteCol && dlg.open) {
      dlg.close();
    }
  }, [pendingDeleteCol]);

  const handleSelectCollection = async (cid: string) => {
    setSelectedColId(cid);
    try {
      const docs = await boardopsApi.listKbDocuments(cid || undefined);
      setDocuments(docs);
    } catch (err) {
      setError(err instanceof Error ? err.message : '切换集合失败。');
    }
  };

  const handleCreateCollection = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!colName.trim()) {
      return;
    }
    setCreatingCol(true);
    setError(null);
    setNotice(null);
    try {
      const created = await boardopsApi.createKbCollection({
        name: colName.trim(),
        description: colDesc.trim(),
        default_security_level: colSecLevel,
        allowed_depts: colDepts
          .split(',')
          .map((d) => d.trim())
          .filter(Boolean),
      });
      setColName('');
      setColDesc('');
      setNotice(`已创建知识库集合「${created.name}」（Dify knowledge_id: ${created.slug}）。`);
      await loadData(created.collection_id);
    } catch (err) {
      setError(err instanceof Error ? err.message : '创建集合失败。');
    } finally {
      setCreatingCol(false);
    }
  };

  const handleUploadFiles = async (fileList: FileList | File[]) => {
    const files = Array.from(fileList);
    if (!files.length) {
      return;
    }
    setUploading(true);
    setError(null);
    setNotice(null);
    let okCount = 0;
    let totalChunks = 0;
    let targetColId = selectedColId;

    for (const f of files) {
      try {
        const res = await boardopsApi.uploadKbDocument({
          file: f,
          collectionId: targetColId || undefined,
          securityLevel: uploadSecLevel,
          allowedDepts: uploadDepts,
        });
        targetColId = res.collection.collection_id;
        okCount += 1;
        totalChunks += res.document.chunk_count || 0;
      } catch (err) {
        setError(`${f.name} 上传失败：${err instanceof Error ? err.message : '未知错误'}`);
      }
    }
    setUploading(false);
    if (okCount > 0) {
      setNotice(`已完成 ${okCount} 份文档入库与索引（共生成 ${totalChunks} 个受 ACL 保护切片）。`);
      await loadData(targetColId);
    }
  };

  const handleReindex = async (doc: KbDocumentRecord) => {
    setError(null);
    setNotice(null);
    try {
      const res = await boardopsApi.reindexKbDocument(doc.doc_id);
      setNotice(`已重建「${doc.filename}」索引（${res.document.chunk_count} 切片）。`);
      await loadData(selectedColId);
    } catch (err) {
      setError(err instanceof Error ? err.message : '重建索引失败。');
    }
  };

  const handleDeleteDoc = async (doc: KbDocumentRecord) => {
    setError(null);
    setNotice(null);
    try {
      await boardopsApi.deleteKbDocument(doc.doc_id);
      setNotice(`已删除文档「${doc.filename}」并清理对应索引切片。`);
      await loadData(selectedColId);
    } catch (err) {
      setError(err instanceof Error ? err.message : '删除文档失败。');
    }
  };

  const confirmDeleteCollection = async () => {
    if (!pendingDeleteCol) {
      return;
    }
    try {
      await boardopsApi.deleteKbCollection(pendingDeleteCol.collection_id);
      setNotice(`已删除集合「${pendingDeleteCol.name}」及其所有文档切片。`);
      setPendingDeleteCol(null);
      await loadData('');
    } catch (err) {
      setError(err instanceof Error ? err.message : '删除集合失败。');
      setPendingDeleteCol(null);
    }
  };

  return (
    <div className="h-full overflow-y-auto p-6">
      <div className="max-w-6xl mx-auto space-y-5">
        <div>
          <h2 className="text-base font-semibold text-ink">企业知识库管理（BYOD 文档入库与 ACL 集合）</h2>
          <p className="text-xs text-muted mt-0.5">
            自由创建项目/团队知识库集合并拖拽上传 PDF、Markdown、Word、Excel、CSV、YAML、RST 或 TXT；每个集合自动同步为 Dify 外部知识库 ID，严格执行密级与部门 ACL 过滤。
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

        <div className="grid grid-cols-1 lg:grid-cols-12 gap-5 items-start">
          {/* 左侧集合列表与创建表单 */}
          <section className="lg:col-span-4 space-y-4">
            <div className="rounded-2xl border border-line bg-white p-4 space-y-2.5 shadow-xs">
              <div className="flex items-center justify-between">
                <h3 className="text-xs font-semibold text-ink">知识库集合（{collections.length}）</h3>
                <button
                  type="button"
                  onClick={() => void handleSelectCollection('')}
                  className={`text-[11px] px-2 py-0.5 rounded ${
                    selectedColId === '' ? 'bg-slate-900 text-white' : 'text-muted hover:text-ink'
                  }`}
                >
                  全部文档
                </button>
              </div>

              {loading && collections.length === 0 ? (
                <p className="text-xs text-muted py-3">加载集合中…</p>
              ) : collections.length === 0 ? (
                <p className="text-xs text-muted py-3">
                  暂无自定义集合。你可以直接上传文档（自动创建默认集合）或在下方新建项目集合。
                </p>
              ) : (
                <ul className="space-y-1.5">
                  {collections.map((col) => {
                    const active = selectedColId === col.collection_id;
                    return (
                      <li
                        key={col.collection_id}
                        className={`rounded-xl border p-2.5 transition ${
                          active
                            ? 'border-slate-400 bg-slate-50'
                            : 'border-line bg-white hover:bg-slate-50/70'
                        }`}
                      >
                        <div className="flex items-start justify-between gap-2">
                          <button
                            type="button"
                            onClick={() => void handleSelectCollection(col.collection_id)}
                            className="text-left min-w-0 flex-1"
                          >
                            <div className="text-xs font-semibold text-ink truncate">
                              {col.name}
                            </div>
                            <div className="text-[11px] font-mono text-muted truncate mt-0.5">
                              id: {col.slug} · L{col.default_security_level}
                            </div>
                            <div className="text-[11px] text-muted mt-0.5">
                              {col.document_count ?? 0} 文档 · {col.total_chunks ?? 0} 切片
                            </div>
                          </button>
                          {canWrite && (
                            <button
                              type="button"
                              onClick={() => setPendingDeleteCol(col)}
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
                onSubmit={(e) => void handleCreateCollection(e)}
                className="rounded-2xl border border-line bg-white p-4 space-y-3 shadow-xs"
              >
                <h3 className="text-xs font-semibold text-ink">新建自定义知识库集合</h3>
                <div className="space-y-1">
                  <label htmlFor={`${fid}-cname`} className="block text-[11px] font-medium text-ink">
                    集合名称
                  </label>
                  <input
                    id={`${fid}-cname`}
                    type="text"
                    required
                    value={colName}
                    onChange={(e) => setColName(e.target.value)}
                    placeholder="例如：自研板卡 SOP 与勘误"
                    className="w-full rounded-lg border border-line px-2.5 py-1.5 text-xs text-ink"
                  />
                </div>
                <div className="space-y-1">
                  <label htmlFor={`${fid}-cdesc`} className="block text-[11px] font-medium text-ink">
                    用途说明
                  </label>
                  <input
                    id={`${fid}-cdesc`}
                    type="text"
                    value={colDesc}
                    onChange={(e) => setColDesc(e.target.value)}
                    placeholder="选填：面向研发/值班团队的检索范围说明"
                    className="w-full rounded-lg border border-line px-2.5 py-1.5 text-xs text-ink"
                  />
                </div>
                <div className="grid grid-cols-2 gap-2">
                  <div className="space-y-1">
                    <label htmlFor={`${fid}-csec`} className="block text-[11px] font-medium text-ink">
                      默认密级
                    </label>
                    <select
                      id={`${fid}-csec`}
                      value={colSecLevel}
                      onChange={(e) => setColSecLevel(Number(e.target.value))}
                      className="w-full rounded-lg border border-line px-2 py-1.5 text-xs bg-white text-ink"
                    >
                      <option value={0}>L0 公开</option>
                      <option value={1}>L1 内部</option>
                      <option value={2}>L2 机密</option>
                    </select>
                  </div>
                  <div className="space-y-1">
                    <label htmlFor={`${fid}-cdept`} className="block text-[11px] font-medium text-ink">
                      可见部门
                    </label>
                    <input
                      id={`${fid}-cdept`}
                      type="text"
                      value={colDepts}
                      onChange={(e) => setColDepts(e.target.value)}
                      placeholder="public 或 rf_hw"
                      className="w-full rounded-lg border border-line px-2.5 py-1.5 text-xs font-mono text-ink"
                    />
                  </div>
                </div>
                <button
                  type="submit"
                  disabled={creatingCol}
                  className="w-full py-1.5 rounded-lg bg-ink hover:bg-slate-800 disabled:opacity-50 text-white text-xs font-semibold"
                >
                  {creatingCol ? '创建中…' : '创建集合'}
                </button>
              </form>
            )}
          </section>

          {/* 右侧拖拽上传区与文档列表 */}
          <section className="lg:col-span-8 space-y-4">
            {canWrite && (
              <div
                onDragOver={(e) => {
                  e.preventDefault();
                  setDragActive(true);
                }}
                onDragLeave={() => setDragActive(false)}
                onDrop={(e) => {
                  e.preventDefault();
                  setDragActive(false);
                  if (e.dataTransfer.files?.length) {
                    void handleUploadFiles(e.dataTransfer.files);
                  }
                }}
                className={`rounded-2xl border-2 border-dashed p-5 transition space-y-3 ${
                  dragActive
                    ? 'border-cobalt bg-blue-50/50'
                    : 'border-line bg-white hover:border-slate-300'
                }`}
              >
                <div className="flex flex-wrap items-center justify-between gap-3">
                  <div>
                    <p className="text-xs font-semibold text-ink">
                      拖拽技术文档到此处，或点击选择文件即时入库
                    </p>
                    <p className="text-[11px] text-muted mt-0.5">
                      支持 .pdf / .md / .txt / .docx / .xlsx / .csv / .yaml / .json / .rst / .pptx（单文件 ≤20 MiB）
                    </p>
                  </div>
                  <input
                    ref={fileInputRef}
                    type="file"
                    multiple
                    accept=".pdf,.md,.markdown,.txt,.log,.docx,.xlsx,.csv,.yaml,.yml,.json,.rst,.pptx"
                    onChange={(e) => {
                      if (e.target.files?.length) {
                        void handleUploadFiles(e.target.files);
                        e.target.value = '';
                      }
                    }}
                    className="hidden"
                  />
                  <button
                    type="button"
                    disabled={uploading}
                    onClick={() => fileInputRef.current?.click()}
                    className="px-4 py-2 rounded-xl bg-ink hover:bg-slate-800 disabled:opacity-50 text-white text-xs font-semibold shrink-0"
                  >
                    {uploading ? '切片索引中…' : '选择文档上传'}
                  </button>
                </div>

                <div className="flex flex-wrap items-center gap-3 pt-1 text-xs">
                  <label className="inline-flex items-center gap-1.5 text-muted">
                    <span>上传密级</span>
                    <select
                      value={uploadSecLevel}
                      onChange={(e) => setUploadSecLevel(Number(e.target.value))}
                      className="rounded-lg border border-line bg-slate-50 px-2 py-1 text-xs text-ink"
                    >
                      <option value={0}>L0 公开</option>
                      <option value={1}>L1 内部</option>
                      <option value={2}>L2 机密</option>
                    </select>
                  </label>
                  <label className="inline-flex items-center gap-1.5 text-muted">
                    <span>授权部门</span>
                    <input
                      type="text"
                      value={uploadDepts}
                      onChange={(e) => setUploadDepts(e.target.value)}
                      className="rounded-lg border border-line bg-slate-50 px-2 py-1 text-xs font-mono text-ink w-36"
                    />
                  </label>
                </div>
              </div>
            )}

            <div className="rounded-2xl border border-line bg-white p-4 space-y-3 shadow-xs">
              <div className="flex items-center justify-between">
                <h3 className="text-xs font-semibold text-ink">
                  已入库文档清单（{documents.length}）
                </h3>
              </div>

              {documents.length === 0 ? (
                <p className="text-xs text-muted py-6 text-center">
                  当前集合暂无已上传文档。拖拽一份自己的 Markdown 或 PDF 即可立即可搜。
                </p>
              ) : (
                <div className="overflow-x-auto">
                  <table className="w-full text-left text-xs">
                    <thead>
                      <tr className="border-b border-line text-[11px] text-muted">
                        <th className="py-2 pr-3 font-medium">文件名</th>
                        <th className="py-2 pr-3 font-medium">状态 / 模式</th>
                        <th className="py-2 pr-3 font-medium">切片 / 体积</th>
                        <th className="py-2 pr-3 font-medium">ACL</th>
                        {canWrite && <th className="py-2 font-medium text-right">操作</th>}
                      </tr>
                    </thead>
                    <tbody>
                      {documents.map((doc) => (
                        <tr key={doc.doc_id} className="border-b border-slate-100 last:border-0">
                          <td className="py-2.5 pr-3">
                            <div className="font-medium text-ink">{doc.filename}</div>
                            <div className="text-[11px] font-mono text-muted">
                              {doc.logical_source_file}
                            </div>
                          </td>
                          <td className="py-2.5 pr-3">
                            <span
                              className={`inline-flex px-2 py-0.5 rounded-full text-[11px] font-medium ${
                                doc.status === 'indexed'
                                  ? 'bg-emerald-50 text-emerald-700'
                                  : 'bg-rose-50 text-rose-700'
                              }`}
                            >
                              {doc.status}
                            </span>
                            {doc.index_mode && (
                              <div className="text-[10px] font-mono text-muted mt-0.5">
                                {doc.index_mode}
                              </div>
                            )}
                          </td>
                          <td className="py-2.5 pr-3 font-mono text-[11px]">
                            <div>{doc.chunk_count} chunks</div>
                            <div className="text-muted">{formatBytes(doc.byte_size)}</div>
                          </td>
                          <td className="py-2.5 pr-3 font-mono text-[11px]">
                            L{doc.security_level} · {doc.allowed_depts.join(',')}
                          </td>
                          {canWrite && (
                            <td className="py-2.5 text-right whitespace-nowrap space-x-1.5">
                              <button
                                type="button"
                                onClick={() => void handleReindex(doc)}
                                className="px-2 py-1 rounded border border-line hover:bg-slate-50 text-[11px] text-ink"
                              >
                                重建索引
                              </button>
                              <button
                                type="button"
                                onClick={() => void handleDeleteDoc(doc)}
                                className="px-2 py-1 rounded border border-rose-200 hover:bg-rose-50 text-[11px] text-rose-700"
                              >
                                删除
                              </button>
                            </td>
                          )}
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              )}
            </div>
          </section>
        </div>
      </div>

      <dialog
        ref={delDlgRef}
        onCancel={(e) => {
          e.preventDefault();
          setPendingDeleteCol(null);
        }}
        className="rounded-2xl border border-line p-6 max-w-sm w-full shadow-xl backdrop:bg-slate-900/35"
      >
        <h3 className="text-sm font-semibold text-ink">确认删除知识库集合？</h3>
        <p className="text-xs text-muted mt-2 leading-relaxed">
          将同时移除集合「{pendingDeleteCol?.name}」下的全部文档文件与索引切片，此操作不可恢复。
        </p>
        <div className="mt-5 flex justify-end gap-2">
          <button
            type="button"
            onClick={() => setPendingDeleteCol(null)}
            className="px-3.5 py-1.5 rounded-lg border border-line text-xs text-ink"
          >
            取消
          </button>
          <button
            type="button"
            onClick={() => void confirmDeleteCollection()}
            className="px-3.5 py-1.5 rounded-lg bg-rose-600 hover:bg-rose-700 text-white text-xs font-semibold"
          >
            确认删除
          </button>
        </div>
      </dialog>
    </div>
  );
}
