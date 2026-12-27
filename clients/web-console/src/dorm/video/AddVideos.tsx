import { useEffect, useRef, useState } from 'react';
import { PersonaFeed } from '../../components/persona/PersonaFeed';
import { Dialog, ErrorNote, Original, stamp } from './shared';
import { failure, videoApi, type Added, type Overview, type Preview } from './api';

type Entry = Preview & { start: string; page: number };
type Props = {
  data: Overview; initial: string; close: () => void; changed: () => void; open: (id: string) => void;
  invite: (id?: string, replay?: boolean, start?: number) => void; busy: boolean; shown: boolean; suspend: () => void;
};

function target(row: Entry) {
  const part = row.parts.find(p => p.page === row.page);
  const seconds = Number(row.start || '0');
  if (!row.details?.url || row.issue) return;
  if (row.details.kind === 'link') return { url: row.details.url, cid: null };
  if (!part || !/^\d*$/.test(row.start) || !Number.isSafeInteger(seconds) ||
      (part.duration_sec > 0 && seconds >= part.duration_sec)) return;
  const link = new URL(row.details.url);
  link.searchParams.set('p', String(part.page));
  if (seconds > 0) link.searchParams.set('t', String(seconds));
  return { url: link.href, cid: part.cid };
}

function PreviewLine({ row, change, disabled }: { row: Entry; change: (value: Entry) => void; disabled: boolean }) {
  const selected = row.parts.find(p => p.page === row.page);
  const dest = target(row);
  return <div className="vid-line">
    <strong>{row.line} · {row.title || row.issue}</strong>
    {row.author && <p>{row.author}</p>}
    {row.title && row.issue && <p role="alert">{row.issue}</p>}
    {(!row.issue || row.parts.length > 0) && <div className="vid-actions">
      {row.parts.length > 0 && <>
        <label className="field vid-grow">
          <span className="field__label">选择分 P</span>
          <select className="field__input" disabled={disabled} value={row.page}
            onChange={e => change({ ...row, page: Number(e.target.value), start: '0', issue: '' })}>
            {!selected && <option value="0" disabled>请选择分集</option>}
            {row.parts.map(p => <option key={p.page} value={p.page}>
              P{p.page} · {p.title || row.title}{p.duration_sec ? ' · ' + stamp(p.duration_sec) : ''}
            </option>)}
          </select>
        </label>
        {selected && <label className="field vid-start">
          <span className="field__label">起点（秒）</span>
          <input className="field__input" inputMode="numeric" value={row.start} disabled={disabled}
            onChange={e => change({ ...row, start: e.target.value })} aria-invalid={!dest} />
        </label>}
      </>}
      {dest && <Original url={dest.url} />}
    </div>}
    {!row.issue && !dest && <p role="alert">请输入小于本集时长的非负整数。</p>}
  </div>;
}

function LocalFiles({ after, working, setWorking }: {
  after: (result: Added) => void; working: boolean; setWorking: (busy: boolean) => void;
}) {
  const [error, setError] = useState('');
  const [names, setNames] = useState<string[]>([]);
  return <form className="vid-stack" onSubmit={async event => {
    event.preventDefault();
    if (working) return;
    const form = event.currentTarget;
    const data = new FormData(form);
    const files = data.getAll('files') as File[];
    if (!files.length || !files[0]?.size || files.length > 16 || files.reduce((sum, f) => sum + f.size, 0) > 20 * 1024 * 1024) {
      setError('请选择一段视频或 1 到 16 张图片，合计不超过 20 MiB。');
      return;
    }
    setError('');
    setWorking(true);
    try {
      const result = await videoApi.upload(data);
      form.reset();
      setNames([]);
      after({ line: 1, ...result });
    } catch (e) { setError(failure(e)); }
    finally { setWorking(false); }
  }}>
    <p>上传一段 MP4、WebM 或最多 16 张 JPG、PNG、WebP 图片，合计不超过 20 MiB。只保留采样画面或缩略图，按所选顺序阅读。</p>
    <label className="field"><span className="field__label">素材</span>
      <input className="field__input" type="file" name="files" accept="video/mp4,video/webm,image/jpeg,image/png,image/webp"
        required multiple disabled={working} onChange={event => setNames(Array.from(event.target.files ?? [], f => f.name))} />
    </label>
    {names.length > 1 && <ol className="vid-files">{names.map((name, i) => <li key={i}>{name}</li>)}</ol>}
    <label className="field"><span className="field__label">标题</span>
      <input className="field__input" name="title" required maxLength={180} disabled={working} />
    </label>
    <label className="field"><span className="field__label">给她的留言（可选）</span>
      <input className="field__input" name="message" maxLength={300} disabled={working} />
    </label>
    <label className="vid-check"><input type="checkbox" name="authorized" value="true" required disabled={working} />
      我有权提供这些素材，同意把采样画面和留言交给当前配置的模型分析。</label>
    <ErrorNote error={error} />
    <button className="button button--primary" disabled={working}>{working ? '正在提取画面…' : '加入待选'}</button>
  </form>;
}

export function AddVideos({ data, initial, close, changed, open, invite, busy, shown, suspend }: Props) {
  const bili = data.platform === 'bilibili';
  const [source, setSource] = useState(initial);
  const [entries, setEntries] = useState<Entry[]>([]);
  const [message, setMessage] = useState('');
  const [error, setError] = useState('');
  const [working, setWorking] = useState(false);
  const [submitted, setSubmitted] = useState<{results: Added[]; action: 'save' | 'suggest'}>();
  const [local, setLocal] = useState(!bili && !initial);
  const [trial, setTrial] = useState(false);
  const controller = useRef<AbortController | null>(null);
  const lines = source.split(/\r?\n/).map(s => s.trim()).filter(Boolean);
  const ready = entries.filter(row => !!target(row));
  const invalid = entries.some(row => !row.issue && !target(row));
  const disabled = busy || working;
  const successes = submitted?.results.filter(r => r.item_id) ?? [];
  const reset = () => { setSubmitted(undefined); setError(''); setEntries([]); };

  async function preview() {
    if (disabled || !lines.length || lines.length > 8) return;
    reset();
    const token = controller.current = new AbortController();
    setWorking(true);
    try {
      const { results } = await videoApi.resolve(data.platform, lines, token.signal);
      if (!token.signal.aborted) setEntries(results.map(row => ({
        ...row, start: String(row.start_sec ?? 0), page: row.issue ? 0 : row.details?.page ?? 1,
      })));
    } catch (e) { if (!token.signal.aborted) setError(failure(e)); }
    finally { if (!token.signal.aborted) setWorking(false); }
  }

  useEffect(() => () => controller.current?.abort(), []);
  async function submit(action: 'save' | 'suggest') {
    if (disabled || !ready.length || invalid) return;
    setWorking(true);
    setError('');
    const targets = ready.map(row => target(row)!);
    try {
      const { results } = await videoApi.add(data.platform, targets.map(t => t.url), action,
        action === 'suggest' ? message : '', targets.map(t => t.cid));
      setSubmitted({ results: results.map(r => ({ ...r, line: ready[r.line - 1]!.line })), action });
      changed();
    } catch (e) { setError(failure(e)); }
    finally { setWorking(false); }
  }

  return <Dialog label={bili ? '推荐给她' : '添加到片库'} close={submitted || local ? close : suspend} busy={disabled} shown={shown}>
    <div className="vid-stack">
      {!bili && <div className="vid-actions">
        <button className="button" aria-pressed={local} disabled={disabled} onClick={() => { reset(); setLocal(true); }}>自有短片与图集</button>
        <button className="button" aria-pressed={!local} disabled={disabled} onClick={() => { reset(); setLocal(false); }}>抖音链接</button>
      </div>}
      {local ? <>
        {!data.capabilities.can_analyze_uploads && <p>可先存入待选。请在<a href="/settings/privacy">权限与隐私</a>核对媒体描述和外部上传授权，允许后她才可以看。</p>}
        {!data.capabilities.local_clips && <p>服务端缺少视频解码工具，目前可以添加图集。</p>}
        {!submitted && <LocalFiles working={working} setWorking={setWorking} after={result => {
          setSubmitted({ results: [result], action: 'suggest' }); changed();
        }} />}
      </> : <>
        <label className="field">
          <span className="field__label">{bili ? 'BV 号、av 号或视频链接' : '抖音作品或分享链接'}，每行一条，最多八条</span>
          <textarea rows={3} className="field__input field__textarea" value={source} disabled={disabled}
            placeholder={bili ? '粘贴视频链接，可以带分 P 和起点' : '粘贴视频、图文或分享链接'}
            onChange={e => { reset(); setSource(e.target.value); }} />
        </label>
        {!bili && <p>只保存链接。公开的视频可由你手动加载官方预览，图文请去原站。两种操作都不会计入她的进度。</p>}
        {bili && !data.capabilities.read && <p>服务端未开启 B 站视频读取，暂时不能解析作品。</p>}
        {lines.length > 8 && <p role="alert">请分批提交，每批不超过八条。</p>}
        {!entries.length && <button className="button button--primary" onClick={preview}
          disabled={disabled || !lines.length || lines.length > 8 || (bili && !data.capabilities.read)}>
          {working ? '正在识别…' : '核对作品'}
        </button>}
        {!!entries.length && <div className="vid-stack">{entries.map(row =>
          <PreviewLine key={row.line} row={row} disabled={disabled || !!submitted}
            change={value => setEntries(entries.map(x => x.line === row.line ? value : x))} />)}
        </div>}
        {!!ready.length && !submitted && <>
          {bili && <>
            <label className="field"><span className="field__label">给她的留言（可选）</span>
              <input className="field__input" value={message} maxLength={300} disabled={disabled}
                onChange={e => setMessage(e.target.value)} />
            </label>
            <p>推荐会把作品和留言交给她选择。稍后看只留下分集和起点，她之后也能挑选。两者都保存在 Ling。</p>
          </>}
          <div className="vid-actions">
            {bili && <button className="button button--primary" disabled={disabled || invalid} onClick={() => submit('suggest')}>递给她 · {ready.length} 条</button>}
            <button className={bili ? 'button' : 'button button--primary'} disabled={disabled || invalid} onClick={() => submit('save')}>
              {bili ? '放入稍后看' : '保存链接'}
            </button>
          </div>
        </>}
      </>}
      <ErrorNote error={error} />
      {submitted && <div className="vid-stack">
        <div role="status">
          {submitted.results.map(r => <p key={r.line}>第 {r.line} 条 · {r.issue || (!r.changed ? '已在片库，无需重复添加' :
            submitted.action === 'save' ? '已保存到本地片库' : '已放入她的待选')}</p>)}
        </div>
        <div className="vid-actions">
          {!!successes.length && submitted.action === 'suggest' && !data.session && !data.other_platform &&
            (bili || data.capabilities.can_analyze_uploads) &&
            <button className="button button--primary" disabled={disabled} onClick={() => {
              close();
              const only = successes.length === 1 ? successes[0] : undefined;
              invite(only?.item_id, false, bili ? only?.start_sec : undefined);
            }}>请她现在看</button>}
          {successes.length === 1 && <button className="button" disabled={disabled} onClick={() => {
            close(); open(successes[0]!.item_id!);
          }}>查看详情</button>}
          <button className="button" disabled={disabled} onClick={() => {
            const done = new Set(successes.map(r => r.line));
            setSource(lines.filter((_, n) => !done.has(n + 1)).join('\n'));
            if (!submitted.results.some(r => r.issue)) setMessage('');
            reset();
          }}>{submitted.results.some(r => r.issue) || entries.some(e => e.issue) ? '修改未成功项' : '继续添加'}</button>
        </div>
      </div>}
      {bili && <details className="vid-tools" onToggle={e => { if (e.currentTarget.open) setTrial(true); }}>
        <summary>按人设试排与单次字幕工具</summary>
        <p>试排不会创建建议或观看记录。单次读取只获取字幕。</p>
        {trial && <PersonaFeed initialSource={source} />}
      </details>}
    </div>
  </Dialog>;
}
