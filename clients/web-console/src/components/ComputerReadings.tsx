import { useEffect, useState } from 'react';
import { ApiError } from '../api';
import { computer, computerError, type ReadingView } from '../computerUse';

function problem(error: unknown) {
  return error instanceof ApiError && error.status === 404
    ? '原授权或记录已变化，请刷新后核对。' : computerError(error);
}

export function ComputerReadings({ grant, refresh }: { grant: string; refresh: () => Promise<void> }) {
  const [open, setOpen] = useState(false);
  const [revision, setRevision] = useState(0);
  const [rows, setRows] = useState<ReadingView[] | null>(null);
  const [selected, setSelected] = useState('');
  const [busy, setBusy] = useState(false);
  const [result, setResult] = useState('');
  const [error, setError] = useState('');
  useEffect(() => {
    if (!open) return;
    const controller = new AbortController();
    const { signal } = controller;
    setRows(null);
    setSelected('');
    setError('');
    computer.readings(grant, signal).then(items => {
      if (!signal.aborted) setRows(items);
    }, err => {
      if (!signal.aborted) setError(problem(err));
    });
    return () => controller.abort();
  }, [open, grant, revision]);

  const remove = async (id: string) => {
    if (busy || selected !== id) return;
    setBusy(true);
    setResult('');
    setError('');
    try {
      const { removed, stopped, awaiting_receipt } = await computer.forget(grant, id);
      setResult((removed ? `已清除 ${removed} 条观察。` : '这条观察已经清除。') +
        (stopped ? `已停止向 ${stopped} 项关联任务派发新操作。` : '') +
        (awaiting_receipt ? '还有输入在等本机回执，请核对现场。' : ''));
      setRows(null);
      setRevision(n => n + 1);
    } catch (err) {
      setRows(null);
      setError(problem(err));
    } finally {
      setSelected('');
      setBusy(false);
      await refresh();
    }
  };
  return <div className="cu-readings">
    <button type="button" className="ghost-button" aria-expanded={open}
      onClick={() => { setOpen(!open); setRows(null); setResult(''); }} disabled={busy}>
      {open ? '收起观察记录' : '管理自用观察'}
    </button>
    {open && <section className="cu-disclosure" aria-label="自用观察记录">
      <span>这里只列出记录和到期时间，原文与想法仅供角色在原活动中使用。</span>
      {result && <span role="status">{result}</span>}
      {error && <span role="alert" className="cu-error">{error}</span>}
      {!rows && !error && <span>正在查询…</span>}
      {rows && !rows.length && <span>当前没有选留的观察。</span>}
      {rows?.map(item => <div className="cu-reading" key={item.id}>
        <div>
          <time dateTime={item.recorded_at}>{new Date(item.recorded_at).toLocaleString('zh-CN')}</time> 记录
          <div className="desktop-card__note">{new Date(item.expires_at).toLocaleString('zh-CN')} 到期</div>
        </div>
        {selected !== item.id && <button type="button" className="ghost-button cu-stop"
          disabled={busy} onClick={() => setSelected(item.id)}>清除这条</button>}
        {selected === item.id && <div>
          <p>清除后无法恢复。依赖这条记录的观察会一起清除，相关任务会停止。已发出的操作无法撤回。本机文件和授权保留。</p>
          <div className="desktop-form__actions">
            <button type="button" className="ghost-button" disabled={busy} onClick={() => setSelected('')}>取消</button>
            <button type="button" className="ghost-button cu-stop" disabled={busy}
              onClick={() => void remove(item.id)}>确认清除</button>
          </div>
        </div>}
      </div>)}
      <div><button type="button" className="ghost-button" disabled={busy}
        onClick={() => { setRevision(n => n + 1); setResult(''); }}>刷新记录</button></div>
    </section>}
  </div>;
}
