import { useEffect, useRef, useState, type ReactNode } from 'react';
import { api, ApiError, request } from '../../api';
import { Header } from './common';
import './action-tests.css';

const endpoint = '/v1/action-tests';
const media = new Set(['vision', 'video', 'asr']);
type Choice = { id: string; label: string; platform: string; account: string };
type Feature = {
  id: string; name: string; group: string; description: string; intent: string;
  warning?: string; blocked?: string; choices?: Choice[]; input?: string;
};
type Incident = { at: string; reason: string; source: string };
type Failures = Record<string, Incident[]>;
type Work = { title: string; text: string; image?: string; written?: boolean };
type Result = {
  status: 'ok' | 'failed' | 'blocked' | 'unknown' | 'missed';
  requestId?: string; summary: string; output?: { label: string; text: string }[];
  steps?: string[]; audio?: string; work?: Work; elapsed_ms?: number;
};
const unique = (values: string[]) => Array.from(new Set(values));
function Popup({ title, children, close }: { title: string; children: ReactNode; close: () => void }) {
  const ref = useRef<HTMLDialogElement>(null);
  useEffect(() => {
    const node = ref.current!;
    node.showModal();
    return () => node.close();
  }, []);
  return <dialog className="action-popup" ref={ref} aria-label={title} onCancel={close}>
    <div className="sys-controls"><h2>{title}</h2><button className="button button--small" onClick={close}>关闭</button></div>
    {children}
  </dialog>;
}

function Picker({ title, value, choices, change }: {
  title: string; value: string; choices: string[]; change: (value: string) => void;
}) {
  return <label>{title}<select value={value} onChange={e => change(e.target.value)}>
    <option value="">请选择</option>
    {unique(choices).map(x => <option key={x}>{x}</option>)}
  </select></label>;
}

function Output({ result, open }: { result: Result; open: (work: Work) => void }) {
  const [broken, setBroken] = useState(false);
  return <div className="sys-detail sys-divider">
    <div className="sys-controls" role="status">
      <strong className="sys-tag" data-state={broken ? 'failed' : result.status === 'ok' ? 'ok' :
        result.status === 'failed' ? 'failed' : 'warning'}>
        {broken ? '浏览器无法播放本次音频' : result.summary}
      </strong>
      {result.elapsed_ms != null && <small>{(result.elapsed_ms / 1000).toFixed(2)} 秒</small>}
    </div>
    {result.audio && <audio aria-label="播放合成语音" controls src={result.audio} onError={() => setBroken(true)} />}
    {result.work && <button className="button" onClick={() => open(result.work!)}>查看作品 · {result.work.title}</button>}
    {result.output?.map(({label,text}, i) => <div key={i}><strong>{label}</strong><pre>{text}</pre></div>)}
    {!!result.steps?.length && <details><summary>处理记录 · {result.steps.length} 步</summary>
      <ol>{result.steps.map((step,i) => <li key={i}>{step}</li>)}</ol></details>}
  </div>;
}

// Only opaque request and selection IDs survive a reload. The server authorizes
// each lookup and supplies the current outcome without returning a transcript.
function savedRequest(key: string): string | undefined {
  try {
    const id = sessionStorage.getItem(key);
    if (id && /^[0-9a-f]{32}$/.test(id)) return id;
  } catch { /* Storage may be disabled. Keep the in-memory result. */ }
}

function remember(key: string, id?: string) {
  try {
    if (id) sessionStorage.setItem(key, id);
    else sessionStorage.removeItem(key);
  } catch { /* The server still enforces idempotency. */ }
}

export function ActionTests({owner}: {owner: string}) {
  const [features, setFeatures] = useState<Feature[]>([]);
  const [failed, setFailed] = useState(false);
  const [reload, refresh] = useState(0);
  const [counts, setCounts] = useState<Failures>();
  const [revision, update] = useState(0);
  const [filter, setFilter] = useState('');
  const [id, setId] = useState('tts');
  const [platform, setPlatform] = useState('');
  const [account, setAccount] = useState('');
  const [target, setTarget] = useState('');
  const [busy, setBusy] = useState('');
  const lock = useRef(false);
  const [results, setResults] = useState<Record<string, Result>>({});
  const [history, setHistory] = useState<Feature>();
  const [confirm, setConfirm] = useState(false);
  const [work, setWork] = useState<Work>();
  const [books, setBooks] = useState<Work[]>();
  const [booksError, setBooksError] = useState('');
  useEffect(() => {
    const ctl = new AbortController();
    setFailed(false);
    request<{items: Feature[]}>(endpoint, {signal:ctl.signal,cache:'no-store'})
      .then(data => { if (!ctl.signal.aborted) setFeatures(data.items); })
      .catch(() => { if (!ctl.signal.aborted) setFailed(true); });
    return () => ctl.abort();
  }, [reload]);
  useEffect(() => {
    const ctl = new AbortController();
    const load = () => request<Failures>(endpoint + '/failures', {signal:ctl.signal,cache:'no-store'})
      .then(data => { if (!ctl.signal.aborted) setCounts(data); })
      .catch(() => { if (!ctl.signal.aborted) setCounts(undefined); });
    void load();
    const timer = window.setInterval(load, 60000);
    return () => { ctl.abort(); clearInterval(timer); };
  }, [revision,reload]);
  function select(next: string) {
    setId(next); setPlatform(''); setAccount(''); setTarget('');
  }
  const item = features.find(f => f.id === id) ?? features[0];
  const choices = item?.choices ?? [];
  const scoped = choices.some(x => x.platform);
  const available = scoped ? choices.filter(x => x.platform === platform && x.account === account) : choices;
  const current = available.find(x => x.id === target);
  const key = 'ling:action:' + JSON.stringify([owner,item?.id,current?.id]);
  const result = results[key];
  const pending = !result && busy !== key ? savedRequest(key) : undefined;
  useEffect(() => {
    if (!pending) return;
    const ctl = new AbortController();
    const restore = (data: Result) => {
      if (ctl.signal.aborted || savedRequest(key) !== pending) return;
      setResults(old => old[key] ? old : {...old,[key]:{...data,requestId:pending}});
    };
    request<Result>(endpoint + '/results/' + pending, {signal:ctl.signal,cache:'no-store'})
      .then(restore)
      .catch(() => restore({status:'unknown',summary:'暂时无法核对上次结果，请稍后重试。'}));
    return () => ctl.abort();
  }, [key,pending]);
  const count = (f: Feature) => counts?.[f.id]?.length ?? 0;
  function badge(f: Feature) {
    return count(f) > 0 && <button className="at-badge" aria-haspopup="dialog"
      title={'最近 24 小时调用失败 ' + count(f) + ' 次'}
      aria-label={f.name + '，最近 24 小时调用失败 ' + count(f) + ' 次，查看详情'}
      onClick={() => setHistory(f)}>{count(f)}</button>;
  }
  async function run(f: Feature) {
    if (lock.current || pending || f.blocked || (f.choices && !current)) return;
    const requestId = Array.from(crypto.getRandomValues(new Uint8Array(16)), x => x.toString(16).padStart(2,'0')).join('');
    lock.current = true; setBusy(key); setConfirm(false);
    remember(key, requestId);
    setResults(old => { const copy = {...old}; delete copy[key]; return copy; });
    try {
      const data = await request<Result>(endpoint, {
        method:'POST', headers:{'Content-Type':'application/json'},
        body:JSON.stringify({ feature:f.id, target:current?.id, confirmed:true,
          request_id:requestId }),
      });
      setResults(old => ({...old,[key]:{...data,requestId}}));
    } catch (error) {
      const rejected = error instanceof ApiError && error.status >= 400 && error.status < 500;
      if (rejected) remember(key);
      setResults(old => ({...old,[key]:rejected ? {status:'blocked',summary:error.message} :
        {status:'unknown',requestId,summary:'未收到结果，请先核对调用记录，避免重复执行。'}}));
    } finally {
      setBusy(''); lock.current = false; update(x => x + 1);
    }
  }
  async function recheck(requestId: string) {
    try {
      const state = await request<Result>(endpoint + '/results/' + requestId, {cache:'no-store'});
      setResults(old => old[key]?.requestId === requestId && old[key].status === 'unknown'
        ? {...old,[key]:{...old[key],...state}} : old);
      update(n => n + 1);
    } catch {
      setResults(old => old[key]?.requestId === requestId && old[key].status === 'unknown'
        ? {...old,[key]:{...old[key],summary:'暂时无法核对，请稍后重试。'}} : old);
    }
  }
  async function loadBooks() {
    setBooksError('');
    const [written, drawings] = await Promise.allSettled([
      request<Work[]>(endpoint + '/works', {cache:'no-store'}),
      api.listCreativeDrafts(),
    ]);
    const errors = [];
    if (written.status === 'rejected') errors.push(
      written.reason instanceof ApiError ? written.reason.message : '文字作品读取失败，请刷新。'
    );
    if (drawings.status === 'rejected') errors.push('画稿读取失败，请刷新。');
    setBooksError(errors.join('。'));
    setBooks([
      ...(written.status === 'fulfilled' ? written.value.map(w => ({...w,written:true})) : []),
      ...(drawings.status === 'fulfilled' ? drawings.value.drafts.map(d => ({
        title:d.caption, text:d.image_prompt,
        image:d.image_url && /^(https?:\/\/|data:image\/(png|jpeg|webp|gif);base64,)/i.test(d.image_url) ? d.image_url : undefined,
      })) : []),
    ]);
  }
  const button = <button className="button button--small" disabled={!!busy} onClick={() => {
    if (result?.requestId && result.status === 'unknown') void recheck(result.requestId);
    setBooks(undefined); setBooksError(''); refresh(n => n + 1);
  }}>刷新</button>;
  const header = <Header title="功能测试">{button}</Header>;
  if (!item) return <>{header}<p role="status">{failed ? '暂时无法读取测试项，请刷新。' : '正在读取…'}</p></>;
  const noChoice = item.choices && !item.choices.length;
  const term = filter.trim().toLowerCase();
  const shown = features.filter(f => [f.name,f.id,f.group,f.description].join(' ').toLowerCase().includes(term));
  const sample = media.has(item.id);
  const disabled = !!busy || !!pending || !!item.blocked || (!!item.choices && !current) || (!sample && result?.status === 'unknown');
  return <>{header}
    {!counts && <small role="status">近期失败统计暂不可用</small>}
    <div className="action-tests">
      <aside>
        <input type="search" placeholder="筛选测试项" aria-label="筛选测试项" value={filter} onChange={e => setFilter(e.target.value)}/>
        <nav aria-label="功能列表">{unique(shown.map(f => f.group)).map(g => <div key={g}>
          <h3>{g}</h3>
          {shown.filter(f => f.group === g).map(f => <div key={f.id} className="at-row">
            <button aria-pressed={item.id === f.id} onClick={() => select(f.id)}>{f.name}
              {f.blocked && !count(f) && <small>{f.id === 'image' ? '未接入' : '条件不足'}</small>}
            </button>{badge(f)}
          </div>)}
        </div>)}
        {!shown.length && <p>没有匹配的功能。</p>}</nav>
        <select aria-label="选择功能" value={item.id} onChange={e => select(e.target.value)}>
          {unique(features.map(f => f.group)).map(g => <optgroup key={g} label={g}>
            {features.filter(f => f.group === g).map(f => <option key={f.id} value={f.id}>
              {f.name}{count(f) ? ' · 24 小时内失败 ' + count(f) + ' 次' : f.blocked ? (f.id === 'image' ? ' · 未接入' : ' · 条件不足') : ''}
            </option>)}
          </optgroup>)}
        </select>
      </aside>
      <div className="sys-detail">
        <section className="panel sys-detail">
          <div className="sys-controls"><div className="sys-pair"><h2>{item.name}</h2>{badge(item)}</div>
            <button className="button button--primary" aria-busy={busy === key} disabled={disabled}
              onClick={() => item.warning ? setConfirm(true) : void run(item)}>{item.warning ? '核对后测试' : '开始测试'}</button>
          </div>
          <p>{item.description}</p>
          {item.warning && <p className="sys-alert">{item.warning}</p>}
          {failed && <p className="sys-alert" role="status">刷新失败，请稍后重试。当前显示的是上次读取的条件。</p>}
          {item.blocked ? <p className="sys-alert">{item.blocked}</p> : noChoice ?
            <p className="sys-alert">当前没有可用的{item.input}，请检查授权与来源后刷新。</p> : item.choices &&
            <div className="at-fields">
              {scoped && <>
                <Picker title="平台" value={platform} choices={choices.map(x=>x.platform)}
                  change={v=>{setPlatform(v);setAccount('');setTarget('');}}/>
                <Picker title="连接器账号" value={account} choices={choices.filter(x=>x.platform===platform).map(x=>x.account)}
                  change={v=>{setAccount(v);setTarget('');}}/>
              </>}
              <label>{item.input}<select value={target} disabled={!available.length} onChange={e=>setTarget(e.target.value)}>
                <option value="">请选择</option>
                {available.map(x=><option key={x.id} value={x.id}>{x.label}</option>)}
              </select></label>
            </div>}
          {item.intent && <div className="at-wish"><small>{item.id === 'tts' ? '朗读原文' : '角色意愿'}</small>{item.intent}</div>}
          {busy === key && <p role="status">处理中…</p>}
          {pending && <p role="status">正在核对上次结果…</p>}
          {busy && busy !== key && <small>其他测试正在进行，请稍候。</small>}
          {result && (sample ? <div className="sys-divider" role="status">
            <strong className="sys-tag" data-state={result.status === 'ok' ? 'ok' : 'failed'}>
              {result.status === 'ok' ? '1 · 通过' : '0 · 未通过'}
            </strong>
            {result.status !== 'ok' && <p>{result.summary}</p>}
          </div> : <Output key={key} result={result} open={setWork}/>)}
          {result?.status === 'unknown' && result.requestId &&
            <button className="button button--small" onClick={() => void recheck(result.requestId!)}>核对结果</button>}
        </section>
        <details key={reload} className="sys-trace" onToggle={e=>{if(e.currentTarget.open && !books) void loadBooks();}}>
          <summary>浏览已有作品</summary>
          {books && <button className="button button--small" onClick={loadBooks}>刷新作品</button>}
          {booksError && <p role="status">{booksError}</p>}
          {books && (books.length ? <div className="at-books">{books.map((b,i)=>
            <button key={i} className="sys-row" onClick={()=>setWork(b)}><small>{b.written?'文字':b.image?'图片':'画稿'}</small>{b.written ? b.text.trim().slice(0,32) || b.title : b.title}</button>)}</div> : !booksError && <p>暂无作品。</p>)}
        </details>
      </div>
    </div>
    {confirm && <Popup title={'测试'+item.name} close={()=>setConfirm(false)}>
      {current && <p>{[platform, account,current.label].filter(Boolean).join(' / ')}</p>}
      <p>{item.warning}</p>
      <div className="sys-actions"><button className="button" onClick={()=>setConfirm(false)}>取消</button>
      <button className="button button--primary" onClick={()=>void run(item)}>{item.choices && scoped ? '确认测试并允许发送' : '确认测试'}</button></div>
    </Popup>}
    {history && <Popup title={history.name+' · 调用失败'} close={()=>setHistory(undefined)}>
      {counts ? <><small>最近 24 小时 · {count(history)} 次</small>
        {counts[history.id]?.map((x,i)=><div className="sys-divider" key={i}>
          <small>{new Date(x.at).toLocaleString()} · {x.source}</small><p>{x.reason}</p></div>)}</> : '统计暂不可用'}
    </Popup>}
    {work && <Popup title={work.title} close={()=>setWork(undefined)}>
      {work.image && <img src={work.image} referrerPolicy="no-referrer" alt={work.title}/>}
      <p className="at-body">{work.text}</p>
    </Popup>}
  </>;
}
