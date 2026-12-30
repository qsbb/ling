import { useEffect, useState } from 'react';
import { FilePicker } from '../FilePicker';
import { personaProfilesApi } from '../../api';
import { explainError } from '../../errors';
import { createUuid } from '../../format';
import { inheritanceApi, type ModelPreview } from '../../roleInheritanceApi';
import {
  profilePurposes, profileSections,
  type RoleAudience, type RoleDraft, type RoleDraftSummary, type RoleEntry,
  type RolePreview, type RoleProfile, type RolePurpose, type RoleVersion,
} from '../../personaProfiles';

const EMPTY: RoleProfile = { schema_version: 1, entries: [], inherit_interests: true };
const MISSING_PREFERENCE = '已填写适用情境，请补上角色想怎么相处。';
const SUPPORT: Record<string, string> = {
  explicit: '直接设定', inferred: '推断', reported: '转述',
  hypothetical: '假设情节', conflict: '有冲突', observation: '单次行为',
};

interface Props {
  personaId: string | null;
  label: string;
  revision: number | null;
  onBack: () => void;
  onChanged: (notice: string) => Promise<void>;
}

function newEntry(): RoleEntry {
  return {
    id: createUuid(), text: '', section: null, kind: 'narrative',
    condition: '', purposes: [], audience: 'shared', topic: null,
  };
}

function isRelationshipPreference(entry: RoleEntry) {
  return entry.section === 'relationships' && entry.kind === 'preference';
}

function EntryEditor({
  entry, onChange, onRemove, proof,
}: {
  entry: RoleEntry;
  onChange: (entry: RoleEntry) => void;
  onRemove: () => void;
  proof?: { line: number; quote: string }[];
}) {
  const relationship = isRelationshipPreference(entry);
  const condition = (
    <label className="field">
      <span className="field__label">适用情境</span>
      <input className="field__input" id={`role-condition-${entry.id}`} value={entry.condition} maxLength={500}
        placeholder={relationship ? '例如，和成年伴侣独处，彼此都很放松时' : '留空表示一般情况'}
        onChange={(event) => onChange({ ...entry, condition: event.target.value })} />
    </label>
  );
  return (
    <fieldset id={`role-entry-${entry.id}`} className="persona-profile__entry" tabIndex={-1}>
      <legend>{relationship ? '相处倾向' : entry.section ? profileSections[entry.section] : '角色叙事'}</legend>
      {relationship && condition}
      <label className="field">
        <span className="field__label">{relationship ? '角色想怎么相处' : '设定内容'}</span>
        <textarea
          className="field__input" rows={relationship ? 2 : 4} value={entry.text}
          placeholder={relationship ? '例如，我会主动邀请对方跳支舞，也喜欢先开个小玩笑。' : '可以写一段完整叙事，也可以只写一个习惯'}
          onChange={(event) => onChange({ ...entry, text: event.target.value })}
        />
      </label>
      {relationship && <p className="page__hint">
        一条写一种情境。累了、心里有事，或面对不同的人时，可以另写一条。
      </p>}
      <div className="persona-profile__columns">
        <label className="field">
          <span className="field__label">方向</span>
          <select className="field__input" value={entry.section ?? ''} onChange={(event) => {
            const section = (event.target.value || null) as RoleEntry['section'];
            onChange({ ...entry, section, topic: section === 'interests' ? entry.topic : null });
          }}>
            <option value="">角色叙事</option>
            {Object.entries(profileSections).map(([value, label]) => <option key={value} value={value}>{label}</option>)}
          </select>
        </label>
        <label className="field">
          <span className="field__label">可见范围</span>
          <select className="field__input" value={entry.audience} disabled={entry.source_private}
            onChange={(event) => onChange({ ...entry, audience: event.target.value as RoleEntry['audience'] })}>
            <option value="owner">仅作者</option>
            <option value="private">私聊可用</option>
            <option value="shared">适用场景可用</option>
          </select>
        </label>
      </div>
      {relationship && entry.audience === 'private' && <p className="page__hint">
        私聊范围包含所有联系人。只和某个人有关的背景，请写在「关系」里对方的「相处起点」。
      </p>}
      <details>
        <summary>{relationship ? '形式、用途与证据' : '情境、用途与证据'}</summary>
        {!relationship && condition}
        <label className="field">
          <span className="field__label">形式</span>
          <select className="field__input" value={entry.kind}
            onChange={(event) => onChange({ ...entry, kind: event.target.value as RoleEntry['kind'] })}>
            <option value="narrative">叙事</option><option value="preference">倾向</option><option value="example">行为或例句</option>
          </select>
        </label>
        <label className="field">
          <span className="field__label">替代旧提示词中的一段</span>
          <input className="field__input" value={entry.replaces ?? ''} maxLength={1500}
            placeholder="可选，填写旧提示中唯一匹配的原文"
            onChange={(event) => onChange({ ...entry, replaces: event.target.value })} />
        </label>
        <div className="panel__actions">
          {(Object.entries(profilePurposes) as [RolePurpose, string][]).map(([purpose, label]) => (
            <label key={purpose}>
              <input type="checkbox" checked={entry.purposes.includes(purpose)} onChange={(event) => {
                const purposes = event.target.checked
                  ? [...entry.purposes, purpose] : entry.purposes.filter((value) => value !== purpose);
                onChange({ ...entry, purposes });
              }} /> {label}
            </label>
          ))}
        </div>
        <p className="panel__hint">留空适用于所有场景</p>
        {proof?.map(({ line, quote }, index) => <blockquote key={index}>第 {line} 行「{quote}」</blockquote>)}
        {entry.source_private && <p className="panel__hint">来源仅允许作者使用</p>}
      </details>
      {entry.section === 'interests' && (
        <div className="persona-profile__columns">
          <label className="field">
            <span className="field__label">用于排序的主题</span>
            <input className="field__input" value={entry.topic?.name ?? ''} placeholder="例如旧地图"
              onChange={(event) => onChange({
                ...entry, topic: { name: event.target.value, aliases: entry.topic?.aliases ?? [],
                  preference: entry.topic?.preference ?? 'like' },
              })} />
          </label>
          {entry.topic && <label className="field">
            <span className="field__label">倾向</span>
            <select className="field__input" value={entry.topic.preference} onChange={(event) => {
              if (entry.topic) onChange({
                ...entry, topic: { ...entry.topic, preference: event.target.value as 'like' | 'neutral' | 'avoid' },
              });
            }}>
              <option value="like">喜欢</option><option value="neutral">一般</option><option value="avoid">偏少选择</option>
            </select>
          </label>}
          {entry.topic && <label className="field">
            <span className="field__label">主题别名</span>
            <input className="field__input" value={entry.topic.aliases.join('、')}
              onChange={(event) => {
                if (entry.topic) onChange({ ...entry, topic: { ...entry.topic, aliases: event.target.value.split(/[、，,]/u) } });
              }} />
          </label>}
        </div>
      )}
      <button className="button button--small" type="button" onClick={onRemove}>移除此项</button>
    </fieldset>
  );
}

export function PersonaProfileEditor({ personaId, label, revision, onBack, onChanged }: Props) {
  const [drafts, setDrafts] = useState<RoleDraftSummary[]>([]);
  const [versions, setVersions] = useState<RoleVersion[]>([]);
  const [draft, setDraft] = useState<RoleDraft | null>(null);
  const [name, setName] = useState(label);
  const [profile, updateProfile] = useState<RoleProfile>(EMPTY);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');
  const [source, setSource] = useState('');
  const [file, setFile] = useState<File | null>(null);
  const [focus, setFocus] = useState('');
  const [model, setModel] = useState<{ purpose: 'extract' | 'trial'; info: ModelPreview } | null>(null);
  const [consent, setConsent] = useState(false);
  const [purpose, setPurpose] = useState<RolePurpose>('dialogue');
  const [audience, setAudience] = useState<RoleAudience>('private');
  const [message, setMessage] = useState('');
  const [situation, setSituation] = useState('');
  const [candidateTopics, setCandidateTopics] = useState('');
  const [preview, setPreview] = useState<RolePreview | null>(null);
  const [restoreChoice, setRestoreChoice] = useState('');

  useEffect(() => {
    let alive = true;
    void Promise.all([
      personaProfilesApi.drafts(),
      personaId ? personaProfilesApi.versions(personaId) : Promise.resolve([]),
    ]).then(([items, history]) => {
      if (alive) {
        setDrafts(items.filter((item) => item.persona_id === personaId));
        setVersions(history);
      }
    }).catch((cause: unknown) => { if (alive) setError(explainError(cause).reason); });
    return () => { alive = false; };
  }, [personaId]);

  function setProfile(value: RoleProfile) {
    updateProfile(value);
    if (error === MISSING_PREFERENCE) setError('');
    setPreview(null);
  }

  function addRelationshipPreference() {
    const [first] = profile.entries;
    const empty = first && profile.entries.length === 1 && !first.text && !first.condition && !first.section
      && first.kind === 'narrative' && first.audience === 'shared' && !first.purposes.length
      && !first.source_id && !first.replaces && !first.source_private && !first.topic;
    const entry: RoleEntry = {
      ...newEntry(), section: 'relationships', kind: 'preference', audience: 'private', purposes: ['dialogue'],
    };
    setProfile({ ...profile, entries: empty ? [entry] : [...profile.entries, entry] });
    requestAnimationFrame(() => document.getElementById(`role-condition-${entry.id}`)?.focus());
  }

  function load(item: RoleDraft) {
    setDraft(item);
    setName(item.display_name);
    setProfile(item.profile.entries.length ? item.profile : { ...item.profile, entries: [newEntry()] });
    setFocus(item.import_state.focus ?? '');
    setPreview(null);
  }

  async function run(action: () => Promise<void>) {
    if (busy) return;
    setBusy(true);
    setError('');
    setNotice('');
    try {
      await action();
    } catch (cause) {
      setError(explainError(cause).reason);
    } finally {
      setBusy(false);
    }
  }

  async function save(): Promise<RoleDraft> {
    const current = draft ?? await personaProfilesApi.create(personaId, name);
    if (!draft) {
      load(current);
      return current;
    }
    const unfinished = profile.entries.find((entry) =>
      isRelationshipPreference(entry) && entry.condition.trim() && !entry.text.trim());
    if (unfinished) {
      requestAnimationFrame(() => document.getElementById(`role-entry-${unfinished.id}`)?.querySelector('textarea')?.focus());
      throw { code: 'invalid_request', message: MISSING_PREFERENCE };
    }
    const entries = profile.entries.flatMap((entry) => {
      const name = entry.topic?.name.trim();
      const topic = entry.topic && name
        ? { ...entry.topic, name, aliases: entry.topic.aliases.map((alias) => alias.trim()).filter(Boolean) } : null;
      const text = entry.text.trim() || topic?.name;
      return text ? [{ ...entry, text, topic }] : [];
    });
    if (JSON.stringify(entries) === JSON.stringify(draft.profile.entries)
        && profile.inherit_interests === draft.profile.inherit_interests && name === draft.display_name) return draft;
    const saved = await personaProfilesApi.save(current.id, current.revision, name, { ...profile, entries });
    load(saved);
    return saved;
  }

  async function checkModel(kind: 'extract' | 'trial') {
    const info = await inheritanceApi.model(kind);
    setModel({ purpose: kind, info });
    setConsent(false);
  }

  async function importSource() {
    const existing = model?.purpose === 'extract' ? model.info : null;
    const info = existing ?? await inheritanceApi.model('extract');
    if (!existing) {
      setModel({ purpose: 'extract', info });
      setConsent(false);
      if (info.transfer_requires_confirmation) return;
    }
    const current = await save();
    const form = new FormData();
    form.set('expected_revision', String(current.revision));
    form.set('focus', focus);
    form.set('model_ref', info.model_ref);
    form.set('allow_model_transfer', String(!!existing && consent));
    if (file) form.set('file', file);
    else form.set('text', source);
    const filled = await personaProfilesApi.import(current.id, form);
    load(filled);
    setNotice(filled.import_state.needs_focus ? '还没有写入条目，请核对目标人物' : '已分析资料，可以逐项核对草稿和可见范围');
  }

  const dialogueTrial = purpose === 'dialogue' && (audience === 'private' || audience === 'group');

  function resetTrial() {
    setSituation('');
    setMessage('');
    setPreview(null);
  }

  async function previewDraft(trial: boolean) {
    if (trial && model?.purpose !== 'trial') return checkModel('trial');
    const current = await save();
    const value = await personaProfilesApi.preview(current.id, {
      expected_revision: current.revision, purpose, audience,
      message: trial ? message : '', model_ref: model?.info.model_ref,
      situation: trial && dialogueTrial && situation.trim() ? situation.trim() : undefined,
      allow_model_transfer: consent,
      candidate_topics: purpose === 'media' ? candidateTopics.split('\n').map((line) => line.trim()).filter(Boolean) : [],
    });
    setPreview(value);
  }

  const suggestions = Object.values(draft?.import_state.candidates ?? {}).filter(
    (item) => !profile.entries.some((entry) => item.entry.id === entry.id),
  );
  const state = draft?.import_state;
  const incomplete = Object.values((state?.needs_focus ? state.focus_parts : state?.parts) ?? {})
    .filter((item) => item.status !== 'ok');
  const needsConsent = !!model?.info.transfer_requires_confirmation && !consent;
  const selectedVersion = versions.find((version) => String(version.revision) === restoreChoice);
  const sourceDraftId = selectedVersion?.source_draft_id;

  return (
    <section className="domain-body persona-profile" aria-label="人设档案">
      <div className="persona-list__bar">
        <h2 className="page__title">人设档案</h2>
        <button type="button" className="button" disabled={busy} onClick={onBack}>返回人设</button>
      </div>
      {error && <p className="banner banner--error" role="alert">{error}</p>}
      {notice && <p className="banner banner--ok" role="status">{notice}</p>}
      {!draft && <div className="panel__actions">
        <button type="button" className="button button--primary" disabled={busy}
          onClick={() => void run(async () => load(await personaProfilesApi.create(personaId, name)))}>新建档案草稿</button>
        {drafts.map((item) => (
          <button type="button" className="button" disabled={busy} key={item.id}
            onClick={() => void run(async () => load(await personaProfilesApi.draft(item.id)))}>
            继续编辑 {item.display_name || '未命名'}
          </button>
        ))}
      </div>}
      {draft && <fieldset className="persona-profile__form" disabled={busy}>
        <label className="field">
          <span className="field__label">显示名</span>
          <input className="field__input" value={name} maxLength={64}
            onChange={(event) => setName(event.target.value)} />
        </label>
        {profile.entries.map((entry) => (
          <EntryEditor key={entry.id} entry={entry} proof={draft.import_state.candidates?.[entry.id]?.evidence}
            onChange={(edited) => setProfile({ ...profile, entries: profile.entries.map((item) => item.id === edited.id ? edited : item) })}
            onRemove={() => setProfile({ ...profile, entries: profile.entries.filter((item) => item.id !== entry.id) })} />
        ))}
        <div className="panel__actions">
          <button type="button" className="button" onClick={() => setProfile({ ...profile, entries: [...profile.entries, newEntry()] })}
            disabled={profile.entries.length >= 96}>添加叙事或偏好</button>
          <button type="button" className="button" onClick={addRelationshipPreference}
            disabled={profile.entries.length >= 96}>添加相处倾向</button>
          <label><input type="checkbox" checked={profile.inherit_interests}
            onChange={(event) => setProfile({ ...profile, inherit_interests: event.target.checked })} /> 采用未覆盖的旧兴趣</label>
        </div>
        <details>
          <summary>从文档一键填写</summary>
          <div className="panel__actions persona-profile__source">
            <FilePicker label={file ? '更换文档' : '选择文档'} accept=".txt,.md,.docx"
              aria-describedby="profile-source" onPick={setFile} />
            <span id="profile-source">{file ? file.name : '支持 TXT、Markdown 或 DOCX'}</span>
            {file && <button type="button" className="button button--ghost" onClick={() => setFile(null)}>移除文档</button>}
          </div>
          {!file && <label className="field"><span className="field__label">粘贴资料</span>
            <textarea className="field__input" value={source} rows={5} maxLength={96000}
              onChange={(event) => setSource(event.target.value)} />
          </label>}
          <label className="field"><span className="field__label">目标人物</span>
            <input className="field__input" value={focus} maxLength={96} placeholder="留空时辨认唯一明确人物"
              onChange={(event) => setFocus(event.target.value)} />
          </label>
          {state?.needs_focus && <div className="panel__actions">
            {state.focus_options?.map((candidate) => (
              <button type="button" key={candidate} className="button button--small"
                aria-pressed={candidate === focus} onClick={() => setFocus(candidate)}>{candidate}</button>
            ))}
            {!incomplete.length && <span>选择或填写人物后，再填写草稿。</span>}
          </div>}
          {model?.purpose === 'extract' && <ModelConfirmation model={model.info} consent={consent} onConsent={setConsent} />}
          <button type="button" className="button" disabled={(!file && !source.trim())
              || (state?.needs_focus && !incomplete.length && !focus.trim()) || (model?.purpose === 'extract' && needsConsent)}
            onClick={() => void run(importSource)}>
            {incomplete.length ? '用同一文档继续分析' : '填写草稿'}
          </button>
          {incomplete.map((part, index) => <p key={index}>第 {part.first_line}–{part.last_line} 行待处理</p>)}
          {suggestions.length > 0 && <h3>待核对的建议</h3>}
          {suggestions.map((item) => (
            <div key={item.entry.id} className="persona-profile__suggestion">
              <p>{item.rewritten ? (item.support === 'conflict' ? '模型改写，有冲突' : '模型改写') : (SUPPORT[item.support] ?? '待核对')} · {item.entry.text}</p>
              {item.entry.condition && <p>适用情境　{item.entry.condition}</p>}
              {item.evidence.map(({ line, quote }, index) => <blockquote key={index}>第 {line} 行「{quote}」</blockquote>)}
              <button type="button" className="button button--small" disabled={profile.entries.length >= 96}
                onClick={() => setProfile({ ...profile, entries: [...profile.entries, item.entry] })}>采用此项</button>
            </div>
          ))}
        </details>
        <details className="persona-profile__trial">
          <summary>场景预览</summary>
          <div className="persona-profile__columns">
            <label className="field"><span className="field__label">用途</span>
              <select className="field__input" value={purpose} onChange={(event) => { setPurpose(event.target.value as RolePurpose); resetTrial(); }}>
                {Object.entries(profilePurposes).map(([value, title]) => <option value={value} key={value}>{title}</option>)}
              </select>
            </label>
            <label className="field"><span className="field__label">受众</span>
              <select className="field__input" value={audience} onChange={(event) => { setAudience(event.target.value as RoleAudience); resetTrial(); }}>
                <option value="private">私聊</option><option value="group">群聊</option>
                <option value="background">角色后台</option><option value="author">作者试用</option>
              </select>
            </label>
          </div>
          {purpose === 'media' && <label className="field">
            <span className="field__label">候选主题，每行一条</span>
            <textarea className="field__input" rows={3} value={candidateTopics}
              placeholder="例如旧地图、城市建筑"
              onChange={(event) => { setCandidateTopics(event.target.value); setPreview(null); }} />
          </label>}
          <button type="button" className="button button--small" onClick={() => void run(() => previewDraft(false))}>查看可用设定</button>
          {(purpose === 'dialogue' || purpose === 'proactive') && <>
            {dialogueTrial && <p className="page__hint">
              试用不读取真实关系和聊天记录。用虚构人物描述当时的情况，保留同一句来信就能换情境再试。
            </p>}
            <div className="persona-profile__columns">
              {dialogueTrial && <label className="field"><span className="field__label">试用情境（可选）</span>
                <textarea className="field__input" rows={2} value={situation} maxLength={2000}
                  placeholder={audience === 'private' ? '两人是成年伴侣。她今天刚忙完一场演出，想早点休息。' : '剧团在群里讨论下一场戏的走位。'}
                  onChange={(event) => { setSituation(event.target.value); setPreview(null); }} />
              </label>}
              <label className="field"><span className="field__label">{dialogueTrial ? '对方来信' : '试用情境'}</span>
                <textarea className="field__input" rows={2} value={message} maxLength={2000}
                  placeholder={dialogueTrial ? '今晚还想再跳一支舞吗？' : undefined}
                  onChange={(event) => { setMessage(event.target.value); setPreview(null); }} />
              </label>
            </div>
            {model?.purpose === 'trial' && <ModelConfirmation model={model.info} consent={consent} onConsent={setConsent} />}
            <button type="button" className="button button--small"
              disabled={!message.trim() || (model?.purpose === 'trial' && needsConsent)}
              onClick={() => void run(() => previewDraft(true))}>
              {model?.purpose === 'trial' ? '隔离试用' : '核对试用模型'}
            </button>
          </>}
          {preview && <div aria-live="polite">
            <div className="persona-profile__columns">
              {preview.decision_text && Object.keys(preview.decision_text).length > 0 && <section>
                <h3>决定是否接话</h3>
                {preview.decision_text.private !== undefined
                  ? <p className="persona-profile__preview">{preview.decision_text.private || '暂无适用的设定'}</p>
                  : <>
                    <p className="persona-profile__preview">{preview.decision_text.group_unaddressed || '暂无适用的设定'}</p>
                    {preview.decision_text.group_mentioned !== preview.decision_text.group_unaddressed &&
                      <details><summary>被点名时</summary>
                        <p className="persona-profile__preview">{preview.decision_text.group_mentioned || '暂无适用的设定'}</p>
                      </details>}
                  </>}
              </section>}
              <section>
                {purpose === 'dialogue' && <h3>{audience === 'author' ? '作者可见的设定' : '写回复'}</h3>}
                <p className="persona-profile__preview">{preview.profile_text || '此场景暂无适用的档案设定'}</p>
              </section>
            </div>
            {preview.counts && <div>
              {preview.counts.filtered > 0 && <p>{preview.counts.filtered} 条因用途或受众不同未展示</p>}
              {preview.counts.expression_only > 0 && <p>{preview.counts.expression_only} 条仅供表达参考</p>}
              {preview.counts.omitted > 0 && <p>{preview.counts.omitted} 条超出篇幅，已整条略过</p>}
              {preview.omitted_entry_ids?.map((id) => {
                const index = profile.entries.findIndex((entry) => entry.id === id);
                const omitted = profile.entries[index];
                return !omitted ? null : (
                  <button type="button" key={id} className="button button--small"
                    onClick={() => document.getElementById('role-entry-' + id)?.focus()}>
                    查看略过的第 {index + 1} 条{omitted.replaces ? '替换内容' : ''}
                  </button>
                );
              })}
              {preview.counts.unmatched > 0 && <p role="alert">{preview.counts.unmatched} 处替换无法唯一匹配，请核对旧提示词原文</p>}
            </div>}
            {preview.entries.length > 0 && <div className="panel__actions">
              {preview.entries.map((entry) => <button type="button" className="button button--small" key={entry.id}
                onClick={() => document.getElementById(`role-entry-${entry.id}`)?.focus()}>
                {entry.text.slice(0, 24)}{entry.text.length > 24 ? '…' : ''}
              </button>)}
            </div>}
            {preview.topics.length > 0 && <ul>{preview.topics.map((topic, i) => (
              <li key={i}>{topic.name} · {{ like: '喜欢', neutral: '一般', avoid: '偏少选择' }[topic.preference]}</li>
            ))}</ul>}
            {preview.ranking.length > 0 && <ol>{preview.ranking.map((item) => (
              <li key={item.candidate.video_id}>{item.candidate.title}</li>
            ))}</ol>}
            {preview.waiting && <p role="status">这次选择暂不开口</p>}
            {preview.reply && <blockquote>{preview.reply}</blockquote>}
          </div>}
        </details>
        <div className="panel__actions">
          <button type="button" className="button" onClick={() => void run(async () => {
            await save();
            setNotice('草稿已保存');
          })}>保存草稿</button>
          <button type="button" className="button button--primary" disabled={!name.trim()} onClick={() => void run(async () => {
            const current = await save();
            const result = await personaProfilesApi.publish(current.id, current.revision);
            await onChanged(`已发布「${current.display_name}」修订 ${result.revision}`);
          })}>发布修订</button>
        </div>
      </fieldset>}
      {personaId && revision !== null && versions.length > 0 && <details>
        <summary>历史修订</summary>
        <label className="field"><span className="field__label">恢复到</span>
          <select className="field__input" value={restoreChoice} onChange={(event) => setRestoreChoice(event.target.value)}>
            <option value="">选择修订</option>
            {versions.map((version) => <option value={version.revision} key={version.revision}>修订 {version.revision} · {version.display_name}</option>)}
          </select>
        </label>
        <div className="panel__actions">
          <button type="button" className="button" disabled={busy || !selectedVersion} onClick={() => void run(async () => {
            if (!selectedVersion) return;
            const restored = await personaProfilesApi.restore(personaId, selectedVersion.revision, revision);
            await onChanged(`已恢复「${selectedVersion.display_name}」，修订 ${restored.revision}`);
          })}>恢复为新修订</button>
          {sourceDraftId && <button type="button" className="button" disabled={busy}
            onClick={() => void run(async () => {
              if (!window.confirm('撤回该文档来源？来自它的设定会停止生效。')) return;
              await personaProfilesApi.withdraw(sourceDraftId);
              await onChanged('已撤回来源，依赖它的人设条目已停止使用');
            })}>撤回导入来源</button>}
        </div>
      </details>}
    </section>
  );
}

function ModelConfirmation({
  model, consent, onConsent,
}: { model: ModelPreview; consent: boolean; onConsent: (value: boolean) => void }) {
  return (
    <div>
      <p>{model.model_id} · {model.destination}</p>
      {model.transfer_requires_confirmation && <label>
        <input type="checkbox" checked={consent} onChange={(event) => onConsent(event.target.checked)} /> 允许将本次所选内容交给该模型
      </label>}
    </div>
  );
}
