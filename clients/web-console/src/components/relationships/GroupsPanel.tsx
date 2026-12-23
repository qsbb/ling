import { useEffect, useState } from 'react';
import { api, type RelationshipGroup } from '../../api';
import { explainError } from '../../errors';
import { NotesEditor } from './RelationshipSettings';

interface Props {
  active: boolean;
  open: boolean;
  expand: (open: boolean) => void;
  initialId: string | null;
  onSelect: (id: string | null) => void;
}

export function GroupsPanel({ active, open, expand, initialId, onSelect }: Props) {
  const [groups, setGroups] = useState<RelationshipGroup[] | null>(null);
  const [selected, select] = useState(initialId);
  const [query, type] = useState('');
  const [term, apply] = useState('');
  const [error, setError] = useState('');
  const [attempt, reload] = useState(0);
  useEffect(() => {
    if (!active) return;
    const controller = new AbortController();
    const { signal } = controller;
    setError('');
    setGroups(null);
    void api.relationshipGroups(signal).then(rows => {
      if (signal.aborted) return;
      setGroups(rows.sort((a, b) => a.name.localeCompare(b.name, 'zh-CN')));
      if (initialId) select(initialId);
    }).catch(cause => { if (!signal.aborted) setError(explainError(cause).reason); });
    return () => controller.abort();
  }, [active, initialId, attempt]);

  const matches = (groups ?? []).filter(g =>
    [g.name, g.number, g.channel, g.account, g.instance].join(' ').toLowerCase().includes(term.toLowerCase()));
  const current = selected ? matches.find(g => g.id === selected) : matches[0];
  useEffect(() => { if (active) onSelect(current?.id ?? null); }, [active, current, onSelect]);
  if (!active) return null;
  if (error) return <div role="alert" className="banner banner--error">{error}
    <button type="button" className="btn" onClick={() => reload(value => value + 1)}>重新读取</button>
  </div>;
  if (!groups) return <p role="status">正在读取群聊…</p>;
  function search(value: string) {
    apply(value.trim());
    select(null);
    expand(false);
  }
  return (
    <div className={'id-layout relationship-roster' + (open && current ? ' show-detail' : '')}>
      <aside className="id-roster" aria-label="群聊名册">
        <form className="identity-search" role="search" onSubmit={e => { e.preventDefault(); search(query); }}>
          <input type="search" className="input input--small" aria-label="搜群名、群号或接收账号"
            placeholder="搜群名、群号或接收账号" value={query} onChange={e => type(e.target.value)} />
          <button type="submit" className="btn id-search__submit">搜索</button>
          {term && <button type="button" className="btn btn--ghost id-search__clear"
            onClick={() => { type(''); search(''); }}>清除</button>}
        </form>
        {selected && !current && <p role="alert">指定群聊已不可用，请重新选择。</p>}
        {matches.length === 0 ? <p className="page__hint">{term ? '没有匹配的群聊。' : '暂无可设置的群聊。'}</p> :
          <div className="identity-list id-roster__list">
            {matches.map(g => (
              <div className={'id-person-row' + (g === current ? ' id-person-row--selected' : '')} key={g.id}>
                <button className="id-person-row__trigger" aria-pressed={g === current} data-group={g.id}
                  type="button" onClick={() => { select(g.id); expand(true); }}>
                  <span className="id-avatar" aria-hidden="true">{Array.from(g.name)[0]}</span>
                  <span className="id-person-row__body"><strong className="id-person-row__name">{g.name}</strong>
                    <span className="id-person-row__meta">
                      <span className="platform-chip">{g.channel}</span> {g.account} · {g.number}
                    </span>
                  </span>
                </button>
              </div>
            ))}
          </div>}
      </aside>
      <div className="id-dossier-pane">
        {current && <article className="id-dossier">
          <header className="id-dossier__head">
            <div className="id-dossier__identity">
              <span className="id-avatar id-avatar--lg" aria-hidden="true">{Array.from(current.name)[0]}</span>
              <div className="id-dossier__title-wrap">
                <h2 className="id-dossier__name">{current.name}</h2>
                <div className="id-dossier__meta">
                  <span className="platform-chip">{current.channel}</span>
                  <span className="id-dossier__account-count">{current.account} · 群 {current.number}</span>
                </div>
              </div>
            </div>
          </header>
          <div className="id-dossier__body">
            <NotesEditor kind="group" id={current.id} key={current.id} name={current.name + ' · ' + current.account} />
          </div>
        </article>}
      </div>
    </div>
  );
}
