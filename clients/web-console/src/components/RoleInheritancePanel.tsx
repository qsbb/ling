import { useState } from 'react';
import { explainError } from '../errors';
import {
  inheritanceApi,
  type ArchiveBatch,
  type ArchiveClaim,
  type ArchiveEvidence,
  type ArchivePerson,
  type ArchiveSummary,
  type ModelPreview,
  type RoleSource,
} from '../roleInheritanceApi';
import '../role-inheritance.css';

const LABEL: Record<RoleSource, string> = {
  wechat: '微信聊天', qq: 'QQ 聊天', game: '游戏剧情或设定', novel: '小说',
};
const KIND: Record<ArchiveClaim['kind'], string> = {
  style: '说话风格', value: '性格与取舍', boundary: '边界',
  relationship: '旧关系', experience: '旧经历', world: '世界设定',
};
const KNOWS: Record<ArchiveClaim['awareness'], string> = {
  witnessed: '亲历', told: '听说/转述', narrator_only: '旁白专属，不带入试聊', unknown: '知情未知',
};
const BASIS: Record<ArchiveClaim['strength'], string> = {
  explicit: '原文线索', inferred: '模型推断', conflict: '线索冲突',
};

interface Props {
  bases: { id: string; label: string }[];
  defaultBase: string | null;
  onCommitted: () => void;
}

function EvidenceList({ items }: { items: ArchiveEvidence[] }) {
  if (!items.length) return <p>没有原文证据（由你新增的设定）</p>;
  return (
    <details className="inheritance-evidence">
      <summary>原文证据（{items.length}）</summary>
      {items.map((item, index) => (
        <blockquote key={item.span_id + ':' + index}>
          <small>第 {item.line} 行</small>
          <p>{item.quote}</p>
        </blockquote>
      ))}
    </details>
  );
}

export function RoleInheritancePanel({ bases, defaultBase, onCommitted }: Props) {
  const [open, setOpen] = useState(false);
  const [kind, setKind] = useState<RoleSource>('qq');
  const [format, setFormat] = useState<'text' | 'jsonl'>('text');
  const [base, setBase] = useState('');
  const [focus, setFocus] = useState('');
  const [name, setName] = useState('');
  const [source, setSource] = useState('');
  const [model, setModel] = useState<ModelPreview | null>(null);
  const [trialModel, setTrialModel] = useState<ModelPreview | null>(null);
  const [transfer, setTransfer] = useState(false);
  const [trialTransfer, setTrialTransfer] = useState(false);
  const [items, setItems] = useState<ArchiveSummary[]>([]);
  const [batch, setBatch] = useState<ArchiveBatch | null>(null);
  const [people, setPeople] = useState<ArchivePerson[]>([]);
  const [claims, setClaims] = useState<ArchiveClaim[]>([]);
  const [addition, setAddition] = useState('');
  const [dirty, setDirty] = useState(false);
  const [working, setWorking] = useState(false);
  const [error, setError] = useState('');
  const [message, setMessage] = useState('');
  const [question, setQuestion] = useState('');
  const [reply, setReply] = useState('');
  const [confirmWithdrawal, setConfirmWithdrawal] = useState(false);
  const selectedBase = base || defaultBase || bases[0]?.id || '';
  const reviewed = batch?.state === 'review_ready';
  const committed = batch?.state === 'committed';

  function apply(value: ArchiveBatch) {
    setBatch(value);
    setPeople(value.draft?.people ?? []);
    setClaims(value.draft?.claims ?? []);
    setFocus(value.focus);
    setName(value.display_name);
    setKind(value.source_kind);
    setBase(value.base_persona_id);
    setAddition('');
    setConfirmWithdrawal(false);
    setReply('');
    setDirty(false);
  }

  async function run(fn: () => Promise<void>) {
    setWorking(true);
    setError('');
    setMessage('');
    try {
      await fn();
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : explainError(cause).reason);
    } finally {
      setWorking(false);
    }
  }

  async function refreshBatches() {
    setItems((await inheritanceApi.list()).items);
  }

  async function show() {
    if (open) {
      setOpen(false);
      return;
    }
    setOpen(true);
    await run(refreshBatches);
  }

  async function readFile(file: File) {
    if (file.size > 96_000) throw new Error('文件太大，请截取要继承的段落（最多 24,000 字符）');
    const decoded = new TextDecoder('utf-8', { fatal: true }).decode(await file.arrayBuffer());
    if ([...decoded].length > 24_000) throw new Error('资料超过 24,000 字符，请拆分');
    setSource(decoded);
    setFormat(/\.jsonl$/i.test(file.name) ? 'jsonl' : 'text');
    setTransfer(false);
  }

  async function preview(remap: boolean) {
    if (!model || (remap && !reviewed)) return;
    if (!focus.trim() || !name.trim() || !source.trim() || !selectedBase) {
      throw new Error('请填写继承对象、新人格名称，选择基准人设和资料');
    }
    const result = await inheritanceApi.analyze({
      source_kind: kind, source_text: source, source_format: format,
      focus: focus.trim(), display_name: name.trim(), base_persona_id: selectedBase,
      model_ref: model.model_ref, allow_model_transfer: transfer,
      ...(remap && batch ? { remap_job_id: batch.id, expected_revision: batch.revision } : {}),
    });
    apply(result);
    setTransfer(false);
    await refreshBatches();
    setMessage('已生成预览。尚未创建或启用人格。');
  }

  async function save() {
    if (!batch || !reviewed) return;
    const value = await inheritanceApi.review(batch.id, {
      revision: batch.revision, display_name: name.trim(),
      people: people.map(({ id, label, role }) => ({ id, label, role })),
      claims: claims.map(({ id, text, accepted }) => ({ id, text, accepted })),
      additions: addition.trim() ? [addition.trim()] : [],
    });
    apply(value);
    setMessage('已保存这版审核，还没有导入。');
  }

  async function commit() {
    if (!batch?.review_ref || dirty) return;
    const value = await inheritanceApi.commit(batch.id, {
      revision: batch.revision, review_ref: batch.review_ref,
    });
    apply(value);
    setSource('');
    setMessage('已创建未激活的人格。可以在下面试聊；正式启用需回人设列表手动切换。');
    onCommitted();
    await refreshBatches();
  }

  async function trial() {
    if (!committed || !batch || !trialModel) return;
    const result = await inheritanceApi.trial(batch.id, {
      revision: batch.revision, message: question.trim(),
      model_ref: trialModel.model_ref, allow_model_transfer: trialTransfer,
    });
    setReply(result.reply);
    setTrialTransfer(false);
  }

  async function revoke() {
    if (!batch) return;
    const value = await inheritanceApi.revoke(batch.id, batch.revision);
    apply(value);
    setSource('');
    setMessage('已撤下这一批材料，不会再用于试聊。其他人格设置不变。');
    await refreshBatches();
  }

  function selectJob(id: string) {
    void run(async () => {
      apply(await inheritanceApi.detail(id));
      setSource('');
      setFormat('text');
      setTransfer(false);
      setTrialTransfer(false);
    });
  }

  return (
    <section className="inheritance-panel">
      <button type="button" className="button button--small" onClick={() => void show()}
        disabled={working} aria-expanded={open}>
        角色蒸馏与继承
      </button>
      {open && (
        <div className="inheritance-body">
          <p>从旧材料提取角色，不训练模型，也不把旧内容写进现实聊天记录。名称会显示在人设列表，请勿填写未经授权的真实姓名。</p>
          {error && <p className="banner banner--error" role="alert">{error}</p>}
          {message && <p className="banner banner--ok" role="status">{message}</p>}
          {working && <p role="status">正在处理，请稍候…</p>}
          <fieldset disabled={working} className="inheritance-fields">
            {items.length > 0 && (
              <label>最近批次
                <select value={items.some((item) => item.id === batch?.id) ? batch?.id : ''}
                  onChange={(event) => {
                    if (event.target.value) selectJob(event.target.value);
                  }}>
                  <option value="">查看已有预览或继承</option>
                  {items.map((item) => <option key={item.id} value={item.id}>
                    {item.display_name} · {item.state === 'committed' ? '已导入' : '待审核'}
                  </option>)}
                </select>
              </label>
            )}
            <label>素材类型
              <select value={kind} disabled={reviewed} onChange={(event) => {
                setKind(event.target.value as RoleSource);
                setFormat('text');
                setTransfer(false);
              }}>
                {Object.entries(LABEL).map(([key, title]) =>
                  <option key={key} value={key}>{title}</option>)}
              </select>
            </label>
            <label>基准人设
              <select value={selectedBase} disabled={reviewed}
                onChange={(event) => setBase(event.target.value)}>
                {bases.length === 0 && <option value="">请先创建基准人设</option>}
                {bases.map(({ id, label }) => <option key={id} value={id}>{label}</option>)}
              </select>
            </label>
            <label>要继承哪位角色（可写别名或章节）
              <input maxLength={96} value={focus} onChange={(event) => { setFocus(event.target.value); setTransfer(false); }} />
            </label>
            <label>新人格名称
              <input maxLength={64} value={name} onChange={(event) => {
                setName(event.target.value);
                if (reviewed) setDirty(true);
              }} />
            </label>
            <label>资料文件（先脱敏，仅 UTF-8 文本）
              <input type="file" accept=".txt,.md,.jsonl" onChange={(event) => {
                const file = event.target.files?.[0];
                if (file) void run(() => readFile(file));
                event.target.value = '';
              }} />
            </label>
            <label>资料内容
              <textarea rows={4} maxLength={24000} value={source}
                aria-describedby="inheritance-source-rule" onChange={(event) => {
                  setSource(event.target.value);
                  setTransfer(false);
                }} />
            </label>
            <p id="inheritance-source-rule">
              游戏和小说用 TXT/Markdown。微信/QQ 用纯文本或逐行 JSON（speaker、text，可附 time）。
              重新分析已保存的批次须重新提供同一份原文和格式。
            </p>
            {(kind === 'qq' || kind === 'wechat') && (
              <label>聊天格式<select value={format} onChange={(event) => {
                setFormat(event.target.value as 'text' | 'jsonl');
                setTransfer(false);
              }}>
                <option value="text">纯文本</option><option value="jsonl">JSONL</option>
              </select></label>
            )}
            <button type="button" className="button button--small" onClick={() =>
              void run(async () => { setTransfer(false); setModel(await inheritanceApi.model('extract')); })}>
              核对用于分析的模型
            </button>
            {model && (
              <>
                <p>由 {model.provider_id} / {model.model_id}（{model.destination}）分析所选素材。</p>
                {model.transfer_requires_confirmation && (
                  <label className="inheritance-check">
                    <input type="checkbox" checked={transfer}
                      onChange={(event) => setTransfer(event.target.checked)} />
                    同意将本次已脱敏资料与继承对象发送给这个模型
                  </label>
                )}
                <button type="button" className="button button--primary button--small"
                  disabled={!selectedBase || (model.transfer_requires_confirmation && !transfer)}
                  onClick={() => void run(() => preview(Boolean(reviewed)))}>
                  {reviewed ? '重新分析继承对象' : '分析并生成预览'}
                </button>
              </>
            )}
          </fieldset>
          {(reviewed || committed) && batch?.draft && (
            <fieldset disabled={working} className="inheritance-fields">
              <legend>{reviewed ? '审核人物与材料' : '已确认材料'}</legend>
              {reviewed && <p>当前分析对象：{batch.focus}。要换角色，先用同一份原文重新分析。</p>}
              {people.map((person) => (
                <div className="inheritance-entry" key={person.id}>
                  <label>人物映射
                    <input aria-label={'人物映射 ' + person.label} value={person.label} maxLength={96}
                      readOnly={committed} onChange={(event) => {
                        setPeople((old) => old.map((p) => p.id === person.id
                          ? { ...p, label: event.target.value } : p));
                        setDirty(true);
                      }} />
                  </label>
                  <label>来源角色
                    <select value={person.role} disabled={committed || person.role === 'focus'}
                      onChange={(event) => {
                        setPeople((old) => old.map((p) => p.id === person.id
                          ? { ...p, role: event.target.value as ArchivePerson['role'] } : p));
                        setDirty(true);
                      }}>
                      {person.role === 'focus' && <option value="focus">继承对象</option>}
                      <option value="counterpart">对手方</option>
                      <option value="narrator">旁白</option>
                      <option value="uncertain">未确认</option>
                    </select>
                  </label>
                  <EvidenceList items={person.evidence} />
                </div>
              ))}
              {claims.map((claim) => (
                <div className="inheritance-entry" key={claim.id}>
                  <label className="inheritance-check">
                    <input type="checkbox" checked={claim.accepted} disabled={committed}
                      onChange={(event) => {
                        setClaims((old) => old.map((c) => c.id === claim.id
                          ? { ...c, accepted: event.target.checked } : c));
                        setDirty(true);
                      }} />
                    {KIND[claim.kind]} · {claim.review === 'owner_added' ? '用户新增' : BASIS[claim.strength]}
                    {' · '}{KNOWS[claim.awareness]}
                  </label>
                  <textarea aria-label={KIND[claim.kind]} rows={2} maxLength={400}
                    value={claim.text} readOnly={committed} onChange={(event) => {
                      setClaims((old) => old.map((c) => c.id === claim.id
                        ? { ...c, text: event.target.value } : c));
                      setDirty(true);
                    }} />
                  {claim.people.length > 0 && <p>涉及：{claim.people.map((id) =>
                    people.find((p) => p.id === id)?.label ?? '未匹配').join(' → ')}</p>}
                  <EvidenceList items={claim.evidence} />
                </div>
              ))}
              {reviewed && (
                <>
                  <label>补一条自己的设定（不是源证据）
                    <textarea rows={2} maxLength={400} value={addition}
                      onChange={(event) => { setAddition(event.target.value); setDirty(true); }} />
                  </label>
                  <button type="button" className="button button--small" disabled={!dirty}
                    onClick={() => void run(save)}>保存审核改动</button>
                  <button type="button" className="button button--primary button--small"
                    disabled={dirty || !claims.some((claim) => claim.accepted) || focus.trim() !== batch.focus}
                    onClick={() => void run(commit)}>确认导入为未激活人格</button>
                </>
              )}
              {confirmWithdrawal ? (
                <div>
                  <p>撤下后这批材料不可再试聊，不会撤销人格的手动编辑。</p>
                  <button type="button" className="button button--small" onClick={() => void run(revoke)}>
                    确认撤下材料
                  </button>
                  <button type="button" className="button button--small"
                    onClick={() => setConfirmWithdrawal(false)}>不撤下</button>
                </div>
              ) : (
                <button type="button" className="button button--small"
                  onClick={() => setConfirmWithdrawal(true)}>{reviewed ? '丢弃预览' : '撤下这一批材料'}</button>
              )}
            </fieldset>
          )}
          {committed && (
            <fieldset disabled={working} className="inheritance-fields">
              <legend>隔离试聊</legend>
              <p>单轮试聊不写历史、不启用人格，不发送到 QQ 或微信。</p>
              <label>给一个原作之外的新场景
                <textarea rows={2} maxLength={1500} value={question}
                  onChange={(event) => { setQuestion(event.target.value); setTrialTransfer(false); }} />
              </label>
              <button type="button" className="button button--small" onClick={() => void run(async () => {
                setTrialTransfer(false);
                setTrialModel(await inheritanceApi.model('trial'));
              })}>核对用于试聊的模型</button>
              {trialModel && (
                <>
                  <p>试聊模型：{trialModel.provider_id} / {trialModel.model_id}（{trialModel.destination}）。</p>
                  {trialModel.transfer_requires_confirmation && (
                    <label className="inheritance-check">
                      <input type="checkbox" checked={trialTransfer}
                        onChange={(event) => setTrialTransfer(event.target.checked)} />
                      同意发送当前问题、人设和已确认的必要摘要（不含原文）
                    </label>
                  )}
                  <button type="button" className="button button--primary button--small"
                    disabled={!question.trim() || (trialModel.transfer_requires_confirmation && !trialTransfer)}
                    onClick={() => void run(trial)}>试聊一次</button>
                </>
              )}
              {reply && <p className="inheritance-trial-reply" aria-label="试聊回复">{reply}</p>}
            </fieldset>
          )}
        </div>
      )}
    </section>
  );
}
