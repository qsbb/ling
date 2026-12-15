import { useEffect, useState } from 'react';
import { api } from '../api';
import { explainError } from '../errors';
import type { NaturalPersonProfile, NaturalPersonUpdate, OrganizedPersonFields, SharedPersonField } from '../person-profile';

const SHARING: Array<[SharedPersonField, string]> = [
  ['birthday', '生日'], ['gender', '性别'], ['aliases', '别名'],
];

const optional = (text: string): string | null => text.trim() || null;

function organizedRows(fields: OrganizedPersonFields | undefined, canSeePerspective: boolean) {
  if (!fields) return [];
  const rows: Array<[string, string | number | undefined]> = [
    ['姓名', fields.name], ['生日', fields.birthday], ['性别', fields.gender], ['别名', fields.aliases?.join('、')],
  ];
  if (canSeePerspective) rows.push(['关系', fields.relationship], ['印象', fields.impression], ['好感', fields.affinity]);
  return rows.filter(([, value]) => value != null && value !== '');
}

export function PersonProfile({ subjectId, own, owner }: {
  subjectId: string; own: boolean; owner: boolean;
}) {
  const [version, setVersion] = useState<NaturalPersonProfile | null>(null);
  const [birthday, setBirthday] = useState('');
  const [gender, setGender] = useState('');
  const [aliases, setAliases] = useState('');
  const [relationship, setRelationship] = useState('');
  const [impression, setImpression] = useState('');
  const [affinity, setAffinity] = useState('');
  const [share, setShare] = useState<SharedPersonField[]>([]);
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');
  const [saving, setSaving] = useState(false);
  const [refreshCount, refresh] = useState(0);
  const [factsDirty, setFactsDirty] = useState(false);
  const [viewDirty, setViewDirty] = useState(false);
  const [autoOrganize, setAutoOrganize] = useState(false);
  const canOrganize = own && version?.auto_organize !== undefined;
  const organizeDirty = canOrganize && autoOrganize !== version?.auto_organize;
  const organized = own && version?.auto_organize ? organizedRows(version.organized, owner) : [];

  function apply(profile: NaturalPersonProfile) {
    setVersion(profile);
    setBirthday(profile.facts.birthday ?? '');
    setGender(profile.facts.gender ?? '');
    setAliases(profile.facts.aliases.join('\n'));
    setShare(profile.facts.use_in_private_chat);
    setRelationship(profile.actor_view?.relationship ?? '');
    setImpression(profile.actor_view?.impression ?? '');
    setAffinity(profile.actor_view?.affinity?.toString() ?? '');
    setAutoOrganize(profile.auto_organize === true);
    setFactsDirty(false);
    setViewDirty(false);
  }

  useEffect(() => {
    const pending = new AbortController();
    setVersion(null); setError(''); setNotice('');
    void api.naturalPersonProfile(subjectId, pending.signal).then((profile) => {
      if (!pending.signal.aborted) apply(profile);
    }).catch((cause: unknown) => {
      if (!pending.signal.aborted) setError(explainError(cause).reason);
    });
    return () => pending.abort();
  }, [subjectId, refreshCount]);

  async function save() {
    if (!version || saving || (!factsDirty && !viewDirty && !organizeDirty)) return;
    const changes: NaturalPersonUpdate = { revision: version.revision, generation: version.generation };
    if (factsDirty && version.facts_editable) {
      const aliasesList = aliases.split('\n').map((item) => item.trim()).filter(Boolean);
      if (aliasesList.length > 8 || aliasesList.some((item) => [...item].length > 48)) {
        setError('别名最多 8 个，每个不超过 48 字。'); return;
      }
      if (birthday.trim() && !/^(?:[0-9]{4}-)?[0-9]{2}-[0-9]{2}$/.test(birthday.trim())) {
        setError('请填写 YYYY-MM-DD 或 MM-DD；不清楚可以留空。'); return;
      }
      changes.facts = { birthday: optional(birthday), gender: optional(gender), aliases: aliasesList,
        use_in_private_chat: own ? share : [] };
    }
    if (owner && viewDirty) {
      const number = affinity.trim() ? Number(affinity) : null;
      if (number !== null && (!Number.isInteger(number) || number < -100 || number > 100)) {
        setError('好感填写 -100 到 100 的整数，不知道可以留空。'); return;
      }
      changes.actor_view = { relationship: optional(relationship), impression: optional(impression), affinity: number };
    }
    if (organizeDirty) changes.auto_organize = autoOrganize;
    setSaving(true); setError(''); setNotice('');
    try {
      apply(await api.updateNaturalPersonProfile(subjectId, changes));
      setNotice('档案已保存。');
    } catch (cause) {
      setError(explainError(cause).reason);
    } finally { setSaving(false); }
  }

  return (
    <section className="identity-detail__section" aria-label="个人档案">
      <header className="identity-detail__section-head"><h3>个人档案</h3></header>
      {error && <p role="alert">{error} <button type="button" className="btn btn--ghost"
        onClick={() => refresh((n) => n + 1)}>重新载入</button></p>}
      {notice && <p role="status">{notice}</p>}
      {!version && !error && <p role="status">正在读档案…</p>}
      {version && <form onSubmit={(event) => { event.preventDefault(); void save(); }}>
        <p>姓名：{version.display_name}。姓名沿用联系人页，别名不会用于绑定账号。</p>
        {version.facts_editable ? <fieldset className="person-profile-fields" disabled={saving}>
          <legend>本人资料与备注</legend>
          <p>{version.facts_source === 'self' ? '来源：本人填写。' :
            version.facts_source === 'owner_note' ? '来源：所有者备注，尚非本人确认。' :
              own ? '只填写你愿意记录的资料。' : '记录为所有者备注，不替本人提供证明。'}</p>
          <label>生日 <input className="field__input" value={birthday} maxLength={10} placeholder="例如 02-29，不写年份也可以"
            onChange={(e) => { setBirthday(e.target.value); setFactsDirty(true); }} /></label>
          <label>性别 <input className="field__input" value={gender} maxLength={48} placeholder="按本人用语填写，亦可留空"
            onChange={(e) => { setGender(e.target.value); setFactsDirty(true); }} /></label>
          <label>别名（每行一个） <textarea className="field__input field__textarea" value={aliases} rows={3} maxLength={392}
            onChange={(e) => { setAliases(e.target.value); setFactsDirty(true); }} /></label>
          {own && <div>
            <p>默认仅存档。勾选后仅在本人的非密封私聊明确聊到本人相应资料时提供给回复模型；不进群、不自动发祝福。</p>
            {SHARING.map(([key, title]) => <label className="person-profile-check" key={key}>
              <input type="checkbox" checked={share.includes(key)} onChange={(e) => {
                setShare((old) => e.target.checked ? [...old, key] : old.filter((item) => item !== key));
                setFactsDirty(true);
              }} />允许在我的私聊参考{title}
            </label>)}
          </div>}
        </fieldset> : <p>本人管理这份私密资料。你可以编辑 Ling 的关系备注，不会看到本人的资料或更改授权。</p>}
        {owner && <fieldset className="person-profile-fields" disabled={saving}>
          <legend>Ling 对这个人的看法 · 手填设定</legend>
          <p>手填内容仅作私有设定，不参与授权或外发。相处中形成的感受和历次修订可在「Ling 的看法」查看。</p>
          <label>关系 <input className="field__input" value={relationship} maxLength={48} placeholder="例如熟人、一起玩游戏的朋友"
            onChange={(e) => { setRelationship(e.target.value); setViewDirty(true); }} /></label>
          <label>印象 <textarea className="field__input field__textarea" value={impression} maxLength={280} rows={3}
            onChange={(e) => { setImpression(e.target.value); setViewDirty(true); }} /></label>
          <label>好感 <input className="field__input" value={affinity} type="number" min={-100} max={100} step={1} placeholder="留空表示未知"
            onChange={(e) => { setAffinity(e.target.value); setViewDirty(true); }} /></label>
          {version.observed && <p>由互动产生的熟悉度、信任仍按互动变化，不受这里的好感影响。</p>}
        </fieldset>}
        {canOrganize && <fieldset className="person-profile-fields" disabled={saving}>
          <legend>Ling 自动整理</legend>
          <label className="person-profile-check">
            <input type="checkbox" checked={autoOrganize} onChange={(e) => setAutoOrganize(e.target.checked)} />
            允许 Ling 根据我的私聊整理档案
          </label>
          <p>只用开启后的非密封私聊。Ling 有依据才填写，结果单独显示，不覆盖手填档案，也不代表允许在聊天里使用。关闭并保存会清除自动整理的内容。</p>
          {version.auto_organize && (organized.length > 0 ? <dl style={{ overflowWrap: 'anywhere' }}>
            {organized.map(([label, value]) => <div key={label}><dt>{label}</dt><dd>{value}</dd></div>)}
          </dl> : <p>还没有可整理的内容。之后聊到相关事情时，Ling 可以自己补上。</p>)}
        </fieldset>}
        <button type="submit" className="btn btn--primary" disabled={saving || (!factsDirty && !viewDirty && !organizeDirty)}>
          {saving ? '保存中…' : '保存个人档案'}
        </button>
      </form>}
    </section>
  );
}
