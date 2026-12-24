import React, { useCallback, useEffect, useRef, useState } from 'react';
import { api } from '../api';
import { explainError, type ExplainedError } from '../errors';
import type {
  KnowledgeCreateRequest,
  KnowledgeImportRequest,
  KnowledgeImportResponse,
  KnowledgeItemRecord,
  KnowledgeListResponse,
  KnowledgeUpdateRequest,
} from '../types';
import '../knowledge.css';

const TTL_CHOICES: Array<{ label: string; value: string; hours: number | null }> = [
  { label: '永久有效（世界书 / 长期资料）', value: 'permanent', hours: null },
  { label: '30 天', value: '720', hours: 720 },
  { label: '7 天', value: '168', hours: 168 },
  { label: '24 小时', value: '24', hours: 24 },
];

const SOURCE_LABELS: Record<string, string> = {
  user_statement: '用户资料',
  verified_source: '已核验来源',
  external_observation: '外部观察',
};

function formatDate(iso: string | null | undefined): string {
  if (!iso) return '永久有效';
  const parsed = new Date(iso);
  if (Number.isNaN(parsed.getTime())) return iso;
  return parsed.toLocaleDateString('zh-CN');
}

export interface KnowledgeWorkspaceProps {
  onList?: (opts: { q?: string; includeExpired?: boolean; signal?: AbortSignal }) => Promise<KnowledgeListResponse>;
  onCreate?: (body: KnowledgeCreateRequest) => Promise<KnowledgeItemRecord>;
  onImport?: (body: KnowledgeImportRequest) => Promise<KnowledgeImportResponse>;
  onUpdate?: (itemId: string, body: KnowledgeUpdateRequest) => Promise<KnowledgeItemRecord>;
  onDelete?: (itemId: string, expectedUpdatedAt?: string) => Promise<{ item_id: string; deleted: boolean }>;
}

const scopeLabels = { subject_private: '仅私聊', public: '私聊和我的持续事项' };

function scopeOf(item: KnowledgeItemRecord): keyof typeof scopeLabels {
  return item.visibility === 'public' && item.allow_work === true ? 'public' : 'subject_private';
}

function ScopeOptions() {
  return <>{Object.entries(scopeLabels).map(([key, text]) =>
    <option key={key} value={key}>{text}</option>
  )}</>;
}

export function KnowledgeWorkspace({
  onList = api.listKnowledge,
  onCreate = api.createKnowledge,
  onImport = api.importKnowledge,
  onUpdate = api.updateKnowledge,
  onDelete = api.deleteKnowledge,
}: KnowledgeWorkspaceProps = {}): React.ReactElement {
  const [items, setItems] = useState<KnowledgeItemRecord[]>([]);
  const [loading, setLoading] = useState(true);
  const [search, setSearch] = useState('');
  const [includeExpired, setIncludeExpired] = useState(false);
  const [error, setError] = useState<ExplainedError | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  const [showCreate, setShowCreate] = useState(false);
  const [topic, setTopic] = useState('');
  const [claim, setClaim] = useState('');
  const [ttlKey, setTtlKey] = useState('permanent');
  const [visibility, setVisibility] = useState<'subject_private' | 'public'>('subject_private');
  const [submitting, setSubmitting] = useState(false);
  const [editing, setEditing] = useState<KnowledgeItemRecord | null>(null);
  const [deleting, setDeleting] = useState<KnowledgeItemRecord | null>(null);
  const [importFile, setImportFile] = useState<File | null>(null);
  const fileInputRef = useRef<HTMLInputElement | null>(null);

  const load = useCallback(
    async (signal?: AbortSignal) => {
      setLoading(true);
      setError(null);
      try {
        const res = await onList({ q: search, includeExpired, signal });
        if (!signal?.aborted) setItems(res.items);
      } catch (err) {
        if (!signal?.aborted) { setError(explainError(err)); setItems([]); }
      } finally {
        if (!signal?.aborted) setLoading(false);
      }
    },
    [onList, search, includeExpired],
  );

  useEffect(() => {
    const controller = new AbortController();
    void load(controller.signal);
    return () => controller.abort();
  }, [load]);

  function resetEditor() {
    setEditing(null);
    setDeleting(null);
    setShowCreate(false);
    setImportFile(null);
    setError(null);
    setNotice(null);
    setTtlKey('permanent');
    setVisibility('subject_private');
  }

  async function handleUpdate(event: React.FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!editing?.updated_at) return;
    const form = new FormData(event.currentTarget);
    const title = String(form.get('topic')).trim();
    const body = String(form.get('claim')).trim();
    if (!title || !body) {
      setError(explainError({ code: 'invalid_request', message: '主题和内容不能为空', retriable: false }));
      return;
    }
    setSubmitting(true);
    setError(null);
    try {
      await onUpdate(editing.item_id, {
        ...(title !== editing.topic ? { topic: title } : {}),
        claim: body,
        visibility: form.get('visibility') === 'public' ? 'public' : 'subject_private',
        allow_work: form.get('visibility') === 'public',
        expected_updated_at: editing.updated_at,
      });
      resetEditor();
      setNotice('已更新资料。');
      await load();
    } catch (err) {
      const info = explainError(err);
      setError(info.code === 'conflict' ? {
        ...info, reason: '条目已有更新', hint: '取消编辑可重新读取最新内容。',
      } : info);
    } finally {
      setSubmitting(false);
    }
  }

  async function handleCreate(event: React.FormEvent): Promise<void> {
    event.preventDefault();
    if (!topic.trim() || !claim.trim()) return;
    setSubmitting(true);
    setError(null);
    setNotice(null);
    try {
      const ttl = TTL_CHOICES.find((c) => c.value === ttlKey)?.hours ?? null;
      await onCreate({
        topic: topic.trim(),
        claim: claim.trim(),
        source_kind: 'user_statement',
        ttl_hours: ttl,
        visibility,
        allow_work: visibility === 'public',
      });
      setTopic('');
      setClaim('');
      resetEditor();
      setNotice('已添加到知识与资料库。');
      await load();
    } catch (err) {
      setError(explainError(err));
    } finally {
      setSubmitting(false);
    }
  }

  async function handleImport(event: React.FormEvent): Promise<void> {
    event.preventDefault();
    const file = importFile;
    if (!file) return;
    setSubmitting(true);
    setError(null);
    setNotice(null);
    try {
      const text = await file.text();
      const ttl = TTL_CHOICES.find((c) => c.value === ttlKey)?.hours ?? null;
      const res = await onImport({
        filename: file.name,
        content: text,
        ttl_hours: ttl,
        visibility,
        allow_work: visibility === 'public',
      });
      resetEditor();
      setNotice(`已从「${file.name}」切片导入 ${res.imported} 条资料。`);
      await load();
    } catch (err) {
      setError(explainError(err));
    } finally {
      setSubmitting(false);
    }
  }

  async function handleDelete(item: KnowledgeItemRecord): Promise<void> {
    setSubmitting(true);
    setError(null);
    setNotice(null);
    try {
      await onDelete(item.item_id, item.updated_at ?? undefined);
      setItems(prev => prev.filter(x => x.item_id !== item.item_id));
      setNotice(`已删除「${item.topic}」。`);
    } catch (err) {
      const info = explainError(err);
      if (info.code === 'conflict') {
        await load();
        setNotice('条目已有更新，未删除。');
      } else {
        setError(info);
      }
    } finally {
      setDeleting(null);
      setSubmitting(false);
    }
  }

  const busy = submitting || !!editing || !!deleting;

  return (
    <div className="kb" data-testid="knowledge-workspace">
      <section className="panel mem-section kb__panel">
        <div className="kb__toolbar">
          <input
            type="search"
            className="kb__search"
            value={search}
            disabled={busy}
            placeholder="搜索主题、关键词或正文…"
            aria-label="搜索知识与资料"
            data-testid="kb-search"
            onChange={(e) => setSearch(e.target.value)}
          />
          <label className="kb__check">
            <input
              type="checkbox"
              checked={includeExpired}
              disabled={busy}
              data-testid="kb-include-expired"
              onChange={(e) => setIncludeExpired(e.target.checked)}
            />
            <span>含已过期</span>
          </label>
          <div className="kb__actions">
            <button
              type="button"
              className="btn btn--primary mem-action"
              data-testid="kb-toggle-create"
              disabled={loading || busy || !!importFile}
              onClick={() => { resetEditor(); setShowCreate(!showCreate); }}
            >
              {showCreate ? '收起表单' : '新建条目'}
            </button>
            <button
              type="button"
              className="btn mem-action"
              disabled={loading || busy || showCreate || !!importFile}
              data-testid="kb-import-btn"
              onClick={() => fileInputRef.current?.click()}
            >
              导入 .md / .txt
            </button>
            <input
              ref={fileInputRef}
              type="file"
              accept=".md,.markdown,.txt,text/plain,text/markdown"
              hidden
              data-testid="kb-file-input"
              onChange={event => {
                const file = event.target.files?.[0];
                event.target.value = '';
                if (file) { resetEditor(); setImportFile(file); }
              }}
            />
          </div>
        </div>

        {showCreate || importFile ? (
          <form className="kb__form" onSubmit={importFile ? handleImport : handleCreate} data-testid="kb-create-form">
            <div className="kb__form-grid">
              {importFile ? <strong>{importFile.name}</strong> : <label className="mem-field">
                <span>主题 / 触发标题</span>
                <input
                  type="text"
                  value={topic}
                  maxLength={160}
                  placeholder="例如：世界观 · 咖啡馆设定 / 项目部署规范"
                  data-testid="kb-input-topic"
                  onChange={(e) => setTopic(e.target.value)}
                />
              </label>}
              <label className="mem-field">
                <span>有效期</span>
                <select value={ttlKey} onChange={(e) => setTtlKey(e.target.value)}>
                  {TTL_CHOICES.map((c) => (
                    <option key={c.value} value={c.value}>{c.label}</option>
                  ))}
                </select>
              </label>
              <label className="mem-field">
                <span>可见范围</span>
                <select
                  value={visibility}
                  onChange={(e) => setVisibility(e.target.value as 'subject_private' | 'public')}
                >
                  <ScopeOptions />
                </select>
              </label>
              {!importFile && <label className="mem-field mem-field--wide">
                <span>内容</span>
                <textarea
                  value={claim}
                  maxLength={4000}
                  rows={4}
                  placeholder="填写背景设定、参考资料或操作规范；对话聊到相关主题时按需引入。"
                  data-testid="kb-input-claim"
                  onChange={(e) => setClaim(e.target.value)}
                />
              </label>}
            </div>
            <div className="mem-form-actions">
              <button
                type="submit"
                className="btn btn--primary mem-action"
                disabled={submitting || (!importFile && (!topic.trim() || !claim.trim()))}
                data-testid="kb-submit-create"
              >
                {submitting ? '保存中…' : importFile ? '确认导入' : '保存条目'}
              </button>
              {importFile && <button type="button" className="btn mem-action" disabled={submitting} onClick={resetEditor}>取消导入</button>}
            </div>
          </form>
        ) : null}

        {notice ? (
          <div className="kb__notice" role="status" data-testid="kb-notice">
            {notice}
          </div>
        ) : null}

        {error ? (
          <div className="kb__error" role="alert" data-testid="kb-error">
            <strong>{error.reason}</strong>
            {error.hint ? <p>{error.hint}</p> : null}
          </div>
        ) : null}

        {!loading && !error && items.length === 0 ? (
          <div className="kb__empty" data-testid="kb-empty">
            还没有知识或世界书条目。可以手动新建，或直接导入 Markdown / TXT 文档切片。
          </div>
        ) : null}

        <ul className="kb__list">
          {items.map((item) => (
            <li key={item.item_id} className="kb__card" data-testid={`kb-item-${item.item_id}`}>
              {editing?.item_id === item.item_id ? (
                <form className="kb__editor" onSubmit={handleUpdate}>
                  <label className="mem-field"><span>主题</span>
                    <input name="topic" maxLength={160} required defaultValue={editing.topic} />
                  </label>
                  <label className="mem-field"><span>内容</span>
                    <textarea name="claim" rows={4} maxLength={4000} required defaultValue={editing.claim} />
                  </label>
                  <label className="mem-field"><span>可见范围</span>
                    <select name="visibility" defaultValue={scopeOf(editing)}><ScopeOptions /></select>
                  </label>
                  <div className="kb__actions">
                    <button type="submit" className="btn btn--primary mem-action" disabled={submitting}>保存修改</button>
                    <button type="button" className="btn mem-action" disabled={submitting}
                      onClick={() => { resetEditor(); void load(); }}>取消编辑</button>
                  </div>
                </form>
              ) : (
                <>
                  <div className="kb__card-head">
                    <strong className="kb__card-topic">{item.topic}</strong>
                    <div className="kb__card-badges">
                      {item.editable === false ? <span className="kb__pill">共享资料</span> :
                        item.visibility && <span className="kb__pill">{scopeLabels[scopeOf(item)]}</span>}
                      <span className="kb__pill">{SOURCE_LABELS[item.source_kind] ?? item.source_kind}</span>
                      <span className={`kb__pill${item.expired ? ' kb__pill--expired' : ''}`}>
                        {item.expired ? '已过期' : formatDate(item.valid_until)}
                      </span>
                    </div>
                  </div>
                  <p className="kb__card-claim">{item.claim}</p>
                  <div className="kb__card-foot">
                    <span className="kb__card-meta">记录于 {formatDate(item.observed_at)}</span>
                    {item.editable !== false && (
                      <div className="kb__actions">
                        {deleting?.item_id === item.item_id ? (
                          <>
                            <button type="button" className="btn btn--danger-soft mem-action mem-action--danger"
                              disabled={submitting} onClick={() => void handleDelete(deleting)}>确认删除</button>
                            <button type="button" className="btn mem-action"
                              disabled={submitting} onClick={() => setDeleting(null)}>取消删除</button>
                          </>
                        ) : (
                          <>
                            {item.editable && item.updated_at && (
                              <button type="button" className="btn mem-action"
                                disabled={loading || busy || showCreate || !!importFile}
                                onClick={() => { resetEditor(); setEditing(item); }}>编辑</button>
                            )}
                            <button type="button" className="btn btn--danger-soft mem-action mem-action--danger"
                              disabled={loading || busy || showCreate || !!importFile}
                              data-testid={`kb-delete-${item.item_id}`}
                              onClick={() => { resetEditor(); setDeleting(item); }}>删除</button>
                          </>
                        )}
                      </div>
                    )}
                  </div>
                </>
              )}
            </li>
          ))}
        </ul>
      </section>
    </div>
  );
}
