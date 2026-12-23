import { useEffect, useState } from 'react';
import { api } from '../api';
import { explainError } from '../errors';
import type { NaturalPersonProfile, NaturalPersonUpdate, SharedPersonField } from '../person-profile';

const SHARING: Array<[SharedPersonField, string]> = [
  ['birthday', '生日'], ['gender', '性别'], ['aliases', '别名'],
];

const optional = (text: string): string | null => text.trim() || null;

export function PersonProfile({ subjectId, own }: {
  subjectId: string; own: boolean;
}) {
  const [version, setVersion] = useState<NaturalPersonProfile | null>(null);
  const [birthday, setBirthday] = useState('');
  const [gender, setGender] = useState('');
  const [aliases, setAliases] = useState('');
  const [share, setShare] = useState<SharedPersonField[]>([]);
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');
  const [saving, setSaving] = useState(false);
  const [refreshCount, refresh] = useState(0);
  const [factsDirty, setFactsDirty] = useState(false);
  function apply(profile: NaturalPersonProfile) {
    setVersion(profile);
    setBirthday(profile.facts.birthday ?? '');
    setGender(profile.facts.gender ?? '');
    setAliases(profile.facts.aliases.join('\n'));
    setShare(profile.facts.use_in_private_chat);
    setFactsDirty(false);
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
    if (!version || saving || !factsDirty) return;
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
      {error && <p role="alert">{error} <button type="button" className="btn btn--ghost"
        onClick={() => refresh((n) => n + 1)}>重新载入</button></p>}
      {notice && <p role="status">{notice}</p>}
      {!version && !error && <p role="status">正在读档案…</p>}
      {version && <form onSubmit={(event) => { event.preventDefault(); void save(); }}>
        {version.facts_editable ? <div className="person-profile-facts">
          {!own && <small className="page__hint">所有者备注</small>}
          <label>生日 <input className="field__input" value={birthday} maxLength={10} placeholder="例如 02-29，不写年份也可以"
            onChange={(e) => { setBirthday(e.target.value); setFactsDirty(true); }} /></label>
          <label>性别 <input className="field__input" value={gender} maxLength={48} placeholder="按本人用语填写，亦可留空"
            onChange={(e) => { setGender(e.target.value); setFactsDirty(true); }} /></label>
          <label>别名（每行一个） <textarea className="field__input field__textarea" value={aliases} rows={3} maxLength={392}
            onChange={(e) => { setAliases(e.target.value); setFactsDirty(true); }} /></label>
          {own && <details className="profile-sharing"><summary>私聊资料授权</summary>
            {SHARING.map(([key, title]) => <label className="person-profile-check" key={key}>
              <input type="checkbox" checked={share.includes(key)} onChange={(e) => {
                setShare((old) => e.target.checked ? [...old, key] : old.filter((item) => item !== key));
                setFactsDirty(true);
              }} />允许在我的私聊参考{title}
            </label>)}
          </details>}
        </div> : <p>这份档案由本人管理。</p>}
        {version.facts_editable && <button type="submit" className="btn btn--primary" disabled={saving || !factsDirty}>
          {saving ? '保存中…' : '保存个人档案'}
        </button>}
      </form>}
    </section>
  );
}
