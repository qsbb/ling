import { useId, useRef, useState } from 'react';
import { AttachIcon, ChevronIcon } from './Icons';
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
  type Shelf,
  type ShelfItem,
  type ArchiveReview,
} from '../roleInheritanceApi';
import '../role-inheritance.css';

const LABEL: Record<RoleSource, string> = {
  mixed: '自动辨认 · 混合资料', wechat: '微信聊天', qq: 'QQ 聊天', game: '游戏剧情或设定', novel: '小说',
};
const KIND: Record<ArchiveClaim['kind'], string> = {
  style: '说话风格', value: '性格与取舍', boundary: '边界',
  relationship: '旧关系', experience: '旧经历', world: '世界设定', contact: '虚构人物档案', worldbook: '世界书条目', plot: '模拟剧情（未发生）',
};
const SHELF: Record<ArchiveClaim['kind'], Shelf> = {
  style: 'persona', value: 'persona', boundary: 'persona', experience: 'persona',
  relationship: 'contacts', contact: 'contacts', world: 'world', worldbook: 'worldbook', plot: 'plot',
};
const SHELF_NAME: Record<Shelf, string> = {
  persona: '继承角色', contacts: '虚构人物与关系', world: '世界事实', worldbook: '世界书', plot: '模拟剧情',
};
const SHELVES = Object.keys(SHELF_NAME) as Shelf[];
type ReviewDelta = Pick<ArchiveReview['claims'][number], 'as_plot' | 'reverse' | 'private_to_author' | 'keys'>;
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
          <small>{item.document ? item.document + ' · ' : ''}第 {item.document_line ?? item.line} 行 · {item.span_id}</small>
          <p>{item.quote}</p>
        </blockquote>
      ))}
    </details>
  );
}

export function RoleInheritancePanel({ bases, defaultBase, onCommitted }: Props) {
  const sourceId = useId();
  const fileInput = useRef<HTMLInputElement>(null);
  const [open, setOpen] = useState(false);
  const openRef = useRef(false);
  openRef.current = open;
  const [kind, setKind] = useState<RoleSource>('mixed');
  const [format, setFormat] = useState<'text' | 'jsonl'>('text');
  const [base, setBase] = useState('');
  const [focus, setFocus] = useState('');
  const [name, setName] = useState('');
  const [documents, setDocuments] = useState<{ first_line: number; label: string }[]>([]);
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
  const [merges, setMerges] = useState<Record<string, string>>({});
  const [edits, setEdits] = useState<Record<string, ReviewDelta>>({});
  const [published, setPublished] = useState<ArchiveSummary | null>(null);
  const [partialOK, setPartialOK] = useState(false);
  const [shelf, setShelf] = useState<Shelf>('persona');
  const [search, setSearch] = useState('');
  const [found, setFound] = useState<ShelfItem[] | null>(null);
  const [withdrawShelf, setWithdrawShelf] = useState(false);
  const [perspective, setPerspective] = useState('');
  const [plotMode, setPlotMode] = useState(false);
  const mixed = kind === 'mixed';
  const problems = batch?.draft?.parts?.filter((p) => p.status !== 'ok') ?? [];
  function editClaim(id: string, delta: ReviewDelta) {
    setEdits((old) => ({ ...old, [id]: { ...old[id], ...delta } }));
    setDirty(true);
  }
  const selectedBase = base || defaultBase || bases[0]?.id || '';
  const reviewed = batch?.state === 'review_ready';
  const committed = batch?.state === 'committed';

  function apply(value: ArchiveBatch) {
    setBatch(value); setPublished(value.published ?? null);
    setMerges({}); setEdits({}); setPartialOK(false); setFound(null); setWithdrawShelf(false);
    setPlotMode(false); setPerspective(''); setTrialTransfer(false);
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

  async function toggleOpen() {
    if (open) {
      setOpen(false);
      return;
    }
    setOpen(true);
    if (working) return;
    await run(async () => {
      const res = await inheritanceApi.list();
      if (openRef.current) setItems(res.items);
    });
  }

  async function readFiles(files: File[]) {
    const limit = mixed ? 96_000 : 24_000;
    if (!files.length || files.length > (mixed ? 24 : 1)) {
      throw new Error(mixed ? '每批最多 24 个文本文件' : '请一次选择一个文本文件');
    }
    if (files.reduce((sum, f) => sum + f.size, 0) > limit * 4) throw new Error('文件超过预算，请分批导入');
    const docs = [];
    const texts: string[] = [];
    let line = 1;
    for (const f of files) {
      const bytes = await f.arrayBuffer().catch(() => {
        throw new Error(`无法读取「${f.name}」，请重新选择文件。`);
      });
      let decoded: string;
      try {
        decoded = new TextDecoder('utf-8', { fatal: true }).decode(bytes)
          .replace(/\r\n|[\r\v\f\x1c-\x1e\x85\u2028\u2029]/g, '\n');
      } catch {
        throw new Error(`「${f.name}」无法按 UTF-8 解码，请转为 UTF-8 文本后重试。`);
      }
      if (!decoded.trim()) throw new Error('空文件：' + f.name);
      docs.push({ label: f.name.slice(0, 96), first_line: line });
      line += decoded.split('\n').length;
      texts.push(decoded);
    }
    const joined = texts.join('\n');
    if ([...joined].length > limit) throw new Error('资料超过本次字符预算，请分批导入');
    setSource(joined); setDocuments(docs);
    setFormat(!mixed && /\.jsonl$/i.test(files[0]!.name) ? 'jsonl' : 'text');
    setTransfer(false);
  }

  async function preview(remap: boolean) {
    if (!model || (remap && !reviewed)) return;
    if ((!mixed && (!focus.trim() || !name.trim())) || !source.trim() || !selectedBase) {
      throw new Error('请填写继承对象、新人格名称，选择基准人设和资料');
    }
    const result = await inheritanceApi.analyze({
      source_kind: kind, source_text: source, source_format: format,
      ...(mixed && documents.length ? { documents } : {}),
      focus: focus.trim() || '从资料判断', display_name: name.trim() || '混合资料册', base_persona_id: selectedBase,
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
      people: people.map(({ id, label, role }) => ({ id, label, role, ...(merges[id] ? { merge_into: merges[id] } : {}) })),
      claims: claims.map(({ id, text, accepted }) => ({ id, text, accepted, ...edits[id] })),
      additions: addition.trim() ? [addition.trim()] : [],
    });
    apply(value);
    setMessage('已保存这版审核，还没有导入。');
  }

  async function commit(only?: Shelf) {
    if (!batch?.review_ref || dirty) return;
    const value = await inheritanceApi.commit(batch.id, {
      revision: batch.revision, review_ref: batch.review_ref, ...(only ? { shelf: only } : {}), ...(problems.length ? { accept_partial: partialOK } : {}),
    });
    apply(value);
    if (value.published) {
      setMessage('此分类已单独保存。未提交的候选仍留在原预览，已保存的分类可单独试用。');
      onCommitted(); await refreshBatches(); return;
    }
    setSource(''); setDocuments([]);
    setMessage(value.persona_id ? '已创建未激活的人格。可以在下面试聊；正式启用需回人设列表手动切换。' : '已私下保存选中的资料，未创建或启用人格。');
    onCommitted();
    await refreshBatches();
  }

  async function trial() {
    if (!committed || !batch || !trialModel) return;
    const result = await inheritanceApi.trial(batch.id, {
      revision: batch.revision, message: question.trim(), ...(plotMode ? { mode: 'plot' as const } : {}),
      model_ref: trialModel.model_ref, allow_model_transfer: trialTransfer,
      ...(!plotMode && perspective ? { perspective } : {}),
    });
    setReply(result.reply);
    setTrialTransfer(false);
  }

  async function revoke() {
    if (!batch) return;
    const value = await inheritanceApi.revoke(batch.id, batch.revision);
    apply(value);
    setSource(''); setDocuments([]);
    setMessage('已撤下这一批材料，不会再用于试聊。其他人格设置不变。');
    await refreshBatches();
  }

  function selectJob(id: string) {
    void run(async () => {
      apply(await inheritanceApi.detail(id));
      setSource(''); setDocuments([]);
      setFormat('text');
      setTransfer(false);
      setTrialTransfer(false);
    });
  }

  return (
    <section className="inheritance-panel">
      <button type="button" className="button button--small" onClick={() => void toggleOpen()}
        aria-expanded={open}>
        角色蒸馏与继承 <ChevronIcon size={14} />
      </button>
      {open && (
        <div className="inheritance-body">
          {error && <p className="banner banner--error" role="alert">{error}</p>}
          {message && <p className="banner banner--ok" role="status">{message}</p>}
          {published && <button type="button" className="button button--small" disabled={working}
            onClick={() => selectJob(published.id)}>打开刚确认的分类</button>}
          {working && <p role="status">正在处理，请稍候…</p>}
          <fieldset disabled={working} className="panel inheritance-fields">
            <p>从资料中提取角色设定，不训练模型，也不写入聊天记录。名称会显示在人设列表，请勿填写未经授权的真实姓名。</p>
            {items.length > 0 && (
              <label>最近批次
                <select className="field__input" value={items.some((item) => item.id === batch?.id) ? batch?.id : ''}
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
            <div className="inheritance-columns">
              <label>素材类型
                <select className="field__input" value={kind} disabled={reviewed} onChange={(event) => {
                  setKind(event.target.value as RoleSource); setDocuments([]);
                  setFormat('text');
                  setTransfer(false);
                }}>
                  {Object.entries(LABEL).map(([key, title]) =>
                    <option key={key} value={key}>{title}</option>)}
                </select>
              </label>
              <label>基准人设
                <select className="field__input" value={selectedBase} disabled={reviewed}
                  onChange={(event) => setBase(event.target.value)}>
                  {bases.length === 0 && <option value="">请先创建基准人设</option>}
                  {bases.map(({ id, label }) => <option key={id} value={id}>{label}</option>)}
                </select>
              </label>
              <label>{mixed ? '继承对象' : '要继承哪位角色（可写别名或章节）'}
                <input className="field__input" maxLength={96} value={focus}
                  placeholder={mixed ? '留空由模型判断' : undefined}
                  onChange={(event) => { setFocus(event.target.value); setTransfer(false); }} />
              </label>
              <label>{mixed ? '资料册名称' : '新人格名称'}
                <input className="field__input" maxLength={64} value={name}
                  placeholder={mixed ? '可选' : undefined} onChange={(event) => {
                    setName(event.target.value);
                    if (reviewed) setDirty(true);
                  }} />
              </label>
            </div>
            <div className="inheritance-source">
              <div className="panel__actions">
                <label htmlFor={sourceId}>资料内容</label>
                <span id={sourceId + '-hint'}>请先脱敏，文件仅支持 UTF-8 文本</span>
                <button type="button" className="button button--small"
                  aria-describedby={sourceId + '-hint'} onClick={() => fileInput.current?.click()}>
                  <AttachIcon size={15} />选择文件
                </button>
              </div>
              <input type="file" hidden ref={fileInput} multiple={mixed} accept=".txt,.md,.json,.jsonl" onChange={(event) => {
                const files = Array.from(event.target.files ?? []);
                if (files.length) void run(() => readFiles(files));
                event.target.value = '';
              }} />
              {documents.length > 0 && <p role="status">已读取 {documents.map((d) => d.label).join('、')}
                {mixed && '。编辑后将按一份粘贴资料定位。'}</p>}
              <textarea id={sourceId} className="field__input field__textarea" rows={5}
                placeholder={mixed ? '粘贴聊天、小说、角色设定或世界书 JSON' : '粘贴原文，或选择文件读入'}
                maxLength={mixed ? 96000 : 24000} value={source}
                aria-describedby={sourceId + '-hint'} onChange={(event) => {
                  setSource(event.target.value); setDocuments([]);
                  setTransfer(false);
                }} />
              <details>
                <summary>格式与分析限制</summary>
                {mixed && <p>混合资料最多可提交 24 个文件，共 96,000 字符。每次最多分析 12 段，连续长文也少于 72,000 字符。短行、多文件或超时会进一步减少分析量，预览会标出未读或无法核验的原文范围。</p>}
                {!mixed && <p>每次可选择一个文件，最多 24,000 字符。</p>}
                <p>游戏和小说用 TXT 或 Markdown。微信和 QQ 聊天用纯文本或逐行 JSON（speaker、text，可附 time）。</p>
                <p>重新分析已保存的批次时，请提供相同的原文和格式。</p>
              </details>
            </div>
            {(kind === 'qq' || kind === 'wechat') && (
              <label>聊天格式<select className="field__input" value={format} onChange={(event) => {
                setFormat(event.target.value as 'text' | 'jsonl');
                setTransfer(false);
              }}>
                <option value="text">纯文本</option><option value="jsonl">JSONL</option>
              </select></label>
            )}
            <button type="button" className={model ? 'button button--small' : 'button button--primary'} onClick={() =>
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
            <fieldset disabled={working} className="panel inheritance-fields">
              <legend>{reviewed ? '审核人物与材料' : '已确认材料'}</legend>
              {reviewed && <p>当前分析对象：{batch.focus}。要换角色，先用同一份原文重新分析。</p>}
              {mixed && batch.draft.parts && <details open={problems.length > 0}>
                <summary>处理范围：{batch.draft.parts.length - problems.length}/{batch.draft.parts.length} 段完成</summary>
                {problems.length > 0 && <p>只可确认成功段。请从原文件按下列位置取出失败或未处理段另开一批；不会自动续跑。</p>}
                {batch.draft.parts.map((part) => <p key={part.first}>{part.document ?? '合并原文'} · {part.start_line != null
                    ? '第 ' + part.start_line + ' 行第 ' + part.start_column + ' 字 至 第 ' + part.end_line + ' 行第 ' + part.end_column + ' 字'
                    : part.first + ' 至 ' + part.last}：
                  {({ ok: '已分析', budget: '未处理：调用预算', timeout: '超时', invalid: '输出无法核验',
                    unavailable: '模型不可用', truncated: '输出达到长度限制，未采用' } as Record<string,string>)[part.status] ?? part.status}</p>)}
              </details>}
              {mixed && reviewed && <div className="panel__actions"><p>所有条目默认不选。可逐条核对证据、编辑内容，或按分类选择。</p>
                {SHELVES.filter((k) => claims.some((c) => SHELF[c.kind] === k)).map((k) =>
                  <button key={k} type="button" className="button button--small" onClick={() => {
                    const enable = !claims.filter((c) => SHELF[c.kind] === k).every((c) => c.accepted);
                    setClaims((old) => old.map((c) => SHELF[c.kind] === k ? { ...c, accepted: enable } : c));
                    setDirty(true);
                  }}>{SHELF_NAME[k]}：选择／取消</button>)}
              </div>}
              {people.map((person) => (
                <div className="inheritance-entry" key={person.id}>
                  <label>人物映射
                    <input className="field__input" aria-label={'人物映射 ' + person.label} value={person.label} maxLength={96}
                      readOnly={committed} onChange={(event) => {
                        setPeople((old) => old.map((p) => p.id === person.id
                          ? { ...p, label: event.target.value } : p));
                        setDirty(true);
                      }} />
                  </label>
                  <label>来源角色
                    <select className="field__input" value={person.role} disabled={committed || person.role === 'focus'}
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
                  {mixed && <p>本册引用 {person.id}{person.aliases?.length ? ' · 别名：' + person.aliases.join('、') : ''}</p>}
                  {mixed && reviewed && people.some((p) => p.id !== person.id && p.role === person.role) && (
                    <label>人工确认此别名指向<select className="field__input" value={merges[person.id] ?? ''} onChange={(e) => {
                      setMerges((old) => ({ ...old, [person.id]: e.target.value })); setDirty(true);
                    }}><option value="">保留为不同人物</option>
                      {people.filter((p) => p.id !== person.id && p.role === person.role).map((p) =>
                        <option key={p.id} value={p.id}>{p.label} · {p.id}</option>)}</select></label>)}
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
                  <textarea className="field__input" aria-label={KIND[claim.kind]} rows={2} maxLength={400}
                    value={claim.text} readOnly={committed} onChange={(event) => {
                      setClaims((old) => old.map((c) => c.id === claim.id
                        ? { ...c, text: event.target.value } : c));
                      setDirty(true);
                    }} />
                  {claim.people.length > 0 && <p>涉及：{claim.people.map((id) =>
                    people.find((p) => p.id === id)?.label ?? '未匹配').join(' → ')}</p>}
                  {mixed && <p>有证据知情：{claim.known_by?.map((id) =>
                    people.find((p) => p.id === id)?.label ?? '未匹配').join('、') || '未指明'}</p>}
                  {mixed && reviewed && <>
                    {claim.kind !== 'plot' && <label className="inheritance-check"><input type="checkbox" checked={!!edits[claim.id]?.as_plot}
                      onChange={(e) => editClaim(claim.id, { as_plot: e.target.checked })} />仅作为模拟剧情</label>}
                    {claim.kind === 'relationship' && <label className="inheritance-check"><input type="checkbox" checked={!!edits[claim.id]?.reverse}
                      onChange={(e) => editClaim(claim.id, { reverse: e.target.checked })} />交换关系方向</label>}
                    <label className="inheritance-check"><input type="checkbox" checked={!!edits[claim.id]?.private_to_author}
                      onChange={(e) => editClaim(claim.id, { private_to_author: e.target.checked })} />仅作者可知</label>
                    {claim.kind === 'worldbook' && <label>检索词（逗号分隔）
                      <input className="field__input" value={(edits[claim.id]?.keys ?? claim.keys ?? []).join(',')}
                        onChange={(e) => editClaim(claim.id, { keys: e.target.value.split(/[,，]/).slice(0, 6) })} /></label>}
                  </>}
                  <EvidenceList items={claim.evidence} />
                </div>
              ))}
              {reviewed && (
                <>
                  <label>补一条自己的设定（不是源证据）
                    <textarea className="field__input" rows={2} maxLength={400} value={addition}
                      onChange={(event) => { setAddition(event.target.value); setDirty(true); }} />
                  </label>
                  <button type="button" className="button button--small" disabled={!dirty}
                    onClick={() => void run(save)}>保存审核改动</button>
                  {mixed && SHELVES.filter((k) => claims.some((c) => c.accepted && SHELF[c.kind] === k)).map((k) =>
                    <button key={k} type="button" className="button button--small" disabled={dirty || (problems.length > 0 && !partialOK) || focus.trim() !== batch.focus}
                      onClick={() => void run(() => commit(k))}>仅确认{SHELF_NAME[k]}，保留其余预览</button>)}
                  {problems.length > 0 && <label className="inheritance-check"><input type="checkbox" checked={partialOK}
                    onChange={(e) => setPartialOK(e.target.checked)} />仅导入成功分段，失败或未处理部分不在本批内</label>}
                  <button type="button" className="button button--primary button--small"
                    disabled={(!partialOK && problems.length > 0) || dirty || !claims.some((claim) => claim.accepted) || focus.trim() !== batch.focus}
                    onClick={() => void run(commit)}>{mixed ? '确认导入所选分类（不激活）' : '确认导入为未激活人格'}</button>
                </>
              )}
              {confirmWithdrawal ? (
                <div className="panel__actions">
                  <p>撤下后这批材料不可再试聊，不会撤销人格的手动编辑。</p>
                  <button type="button" className="button button--danger button--small" onClick={() => void run(revoke)}>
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
            <fieldset disabled={working} className="panel inheritance-fields">
              <legend>隔离试聊</legend>
              {mixed && batch && <>
                <label>资料分类<select className="field__input" value={shelf}
                  onChange={(e) => { setShelf(e.target.value as Shelf); setFound(null); setWithdrawShelf(false); }}>
                  {SHELVES.map((k) => <option key={k} value={k}>{SHELF_NAME[k]}</option>)}
                </select></label>
                <label>作者检索（不代表角色知道）<input className="field__input" value={search} maxLength={256}
                  onChange={(e) => { setSearch(e.target.value); setFound(null); }} /></label>
                <button type="button" className="button button--small" onClick={() => void run(async () => {
                  setFound((await inheritanceApi.lookup(batch.id, shelf, search)).items);
                })}>查本世界线资料</button>
                {found && <div>{found.length ? found.map((r) => <p key={r.id}>
                  {r.hypothetical ? '假设 · ' : ''}{r.text} · {r.sources.join('、')}</p>) : '没有匹配条目'}</div>}
                {claims.some((c) => SHELF[c.kind] === shelf) && <button type="button" className="button button--small button--danger" onClick={() =>
                  withdrawShelf ? void run(async () => {
                    apply(await inheritanceApi.withdrawShelf(batch.id, batch.revision, shelf)); await refreshBatches();
                  }) : setWithdrawShelf(true)}>{withdrawShelf ? '确认撤下此分类' : '只撤下此分类'}</button>}
                <label>隔离试聊视角<select className="field__input" value={perspective} disabled={plotMode} onChange={(e) => {
                  setPerspective(e.target.value); setReply(''); setTrialTransfer(false);
                }}><option value="">使用唯一继承对象（不清楚则不带入资料）</option>
                  {people.filter((p) => p.role === 'focus' || p.role === 'counterpart').map((p) =>
                    <option key={p.id} value={p.id}>{p.label} · {p.id}</option>)}</select></label>
                {claims.some((c) => c.kind === 'plot') && <label className="inheritance-check"><input type="checkbox" checked={plotMode}
                  onChange={(e) => { setPlotMode(e.target.checked); setReply(''); setTrialTransfer(false); }} />
                  作者模拟剧情：假设分支，不写历史或日历</label>}
              </>}
              <p>单轮试聊不写历史、不启用人格，不发送到 QQ 或微信。</p>
              <label>给一个原作之外的新场景
                <textarea className="field__input" rows={2} maxLength={1500} value={question}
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
