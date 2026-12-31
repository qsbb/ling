import { useEffect, useRef, useState } from 'react';
import { explainError } from '../../errors';
import { groupSessions, type Group, type GroupForgetPreview, type GroupSource } from '../../groupSessions';
import { navigate, routePath } from '../../route';
import { BinaryChoice, SwitchRow } from '../EditorControls';
import { QQHistory } from './QQHistory';

export function openOriginal(windowId: string, message?: string) {
  navigate(routePath({ name: 'chat', sessionId: windowId }) + (message ? '?message=' + encodeURIComponent(message) : ''));
}

export function label(source: GroupSource) {
  return source.receiver + (source.instance ? ' · ' + source.instance : ' · 导入');
}

export function routes(group: Group) {
  return group.sources.filter(s => s.end == null && s.evidence === 'native' && !s.excluded);
}

function EditRange({ source, submit, busy }: {
  source: GroupSource; busy: boolean; submit: (start: number | null, end: number | null) => void;
}) {
  const [partial, setPartial] = useState(false);
  const [start, setStart] = useState('');
  const [end, setEnd] = useState('');
  const [preview, setPreview] = useState(false);
  const action = source.excluded ? '重新关联' : '排除';
  return <form className="group-source__range" onSubmit={e => {
    e.preventDefault();
    if (!preview) return setPreview(true);
    submit(partial ? Number(start) : null, partial ? Number(end) : null);
  }}>
    <BinaryChoice value={partial} disabled={busy || preview} options={['整个区间', '部分消息']}
      label="调整范围" onChange={setPartial} />
    {partial && <div className="group-source__numbers">
      <label>起始序号<input className="input" value={start} required disabled={busy || preview}
        type="number" min={Math.max(1, source.start)} max={source.end ?? undefined} onChange={e => setStart(e.target.value)} /></label>
      <label>结束序号<input className="input" value={end} required disabled={busy || preview}
        type="number" min={Math.max(1, source.start, Number(start))} max={source.end ?? undefined} onChange={e => setEnd(e.target.value)} /></label>
    </div>}
    {preview && <p role="status">将{action} {source.receiver} 的{partial ? '第 ' + start + ' 至 ' + end + ' 条' : '整个来源区间'}。
      原消息留在原窗口。{source.excluded ? '可按原权限查阅，群历史仍要逐轮核实。' :
        '此范围将退出汇总和群记忆。排除当前入口还会影响之后的自动参与。'}</p>}
    <div className="group-source__actions">
      {preview && <button type="button" className="ghost-button" disabled={busy} onClick={() => setPreview(false)}>返回修改</button>}
      <button type="submit" className="button button--small" disabled={busy}>{preview ? '确认' : '预览'}{action}</button>
    </div>
  </form>;
}

export function GroupSources({ group, owner, onRefresh, close, onForget }: {
  group: Group; owner: boolean; onRefresh: (result: Group) => void; close: () => void; onForget: () => void;
}) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [status, setStatus] = useState('');
  const [selected, setSelected] = useState(group.preferred ?? '');
  const [edit, setEdit] = useState('');
  const [preview, review] = useState<GroupForgetPreview>();
  const [number, typeNumber] = useState('');
  const [forgetError, showForgetError] = useState('');
  const forgetForm = useRef<HTMLFormElement>(null);
  useEffect(() => {
    review(undefined); typeNumber(''); showForgetError('');
  }, [group.revision]);
  useEffect(() => { if (preview) forgetForm.current?.scrollIntoView({ block: 'nearest' }); }, [preview]);
  async function forget() {
    showForgetError(''); setBusy(true); setStatus(''); setError(''); setEdit('');
    try {
      if (!preview) {
        const data = await groupSessions.previewForget(group.id);
        if (data.revision !== group.revision || data.group_id !== group.id) {
          setError('来源已变化，请重新读取。');
        } else review(data);
      } else if (number === group.external_id) {
        await groupSessions.forget(preview, number);
        onForget();
      }
    } catch (e) {
      showForgetError(explainError(e).reason + ' 请重新预览范围。');
      review(undefined); typeNumber('');
    } finally { setBusy(false); }
  }
  const dialog = useRef<HTMLDialogElement>(null);
  const available = routes(group).filter(s => s.can_participate);
  const primary = available.find(s => s.window_id === group.primary);
  useEffect(() => {
    const node = dialog.current;
    if (node?.showModal) node.showModal();
    else node?.setAttribute('open', '');
    return () => node?.close?.();
  }, []);
  async function change(fn: () => Promise<unknown>, note: string) {
    setBusy(true); setStatus(''); setError('');
    try {
      await fn();
      const latest = await groupSessions.get(group.id);
      onRefresh(latest); setSelected(latest.preferred ?? ''); setStatus(note); setEdit('');
    } catch (e) { setError(explainError(e).reason); }
    finally { setBusy(false); }
  }
  return <dialog className="group-sources" ref={dialog} aria-labelledby="group-sources-title"
    onCancel={e => { e.preventDefault(); if (!busy) close(); }}>
    <header><h2 id="group-sources-title">群来源与参与</h2>
      <button type="button" className="ghost-button" disabled={busy} onClick={close}>完成</button>
    </header>
    <div className="group-sources__body">
      <p className="card__hint">群 {group.external_id} · {group.namespace === 'qq' ? 'QQ' : 'QQ 官方'} ·
        {primary ? ' 普通消息由 ' + primary.receiver + ' 负责' : ' 尚无可参与的接入'}</p>
      {owner && <>
        <SwitchRow value={group.paused} label="暂停本群自动参与" disabled={busy}
          hint="暂停后仍可查阅新收件，点名也不自动回复。"
          onChange={v => void change(() => groupSessions.change(group, group.preferred, v),
            v ? '本群已暂停自动参与。' : '恢复后只处理新消息。')} />
        <form className="group-source__actions" onSubmit={e => {
          e.preventDefault();
          void change(() => groupSessions.change(group, selected || null, group.paused), '普通入口已保存。旧号未发出的部分已停止。');
        }}>
          <label className="field"><span className="field__label">普通消息入口</span>
            <select className="input" value={selected} disabled={busy || !available.length}
              onChange={e => setSelected(e.target.value)}>
              <option value="">自动选择并沿用可用入口</option>
              {available.map(s => <option value={s.window_id} key={s.id}>{label(s)}</option>)}
              {group.preferred && !available.some(s => s.window_id === group.preferred)
                && <option value={group.preferred} disabled>原选择暂不可用</option>}
            </select>
          </label>
          <button className="button button--small" disabled={busy || selected === (group.preferred ?? '')}>保存入口</button>
        </form>
        <p className="card__hint">切换只影响后续收件。明确点名或回复时按原消息确定接入。</p>
      </>}
      {error && <p className="field__error" role="alert">{error} <button className="ghost-button" type="button"
        onClick={() => void change(async () => {}, '已重新读取。')}>重新读取</button></p>}
      {status && <p className="field__ok" role="status">{status}</p>}
      <h3>接收记录</h3>
      {group.sources.map(s => <section className="group-source" key={s.id}>
        <div className="group-source__actions"><strong>{label(s)}</strong>
          <span>{s.excluded ? '已排除' : s.end !== null ? '历史区间' : s.evidence === 'import' ? '导入档案'
            : s.contact === 'left' ? '已退群' : s.contact === 'kicked' ? '已被移出' : !s.enabled ? '已停用'
            : s.send_unavailable_reason || (s.window_id === group.primary ? '普通入口' : '可接收点名')}</span></div>
        <small>原窗口序号 {s.start || 1} 至 {s.end ?? '现在'}
          {s.generation != null ? ' · 接入代次 ' + s.generation : ''}{s.imports ? ' · 导入 ' + s.imports + ' 条，按原权限查档' : ''}</small>
        <div className="group-source__actions">
          <button className="ghost-button" type="button" onClick={() => openOriginal(s.window_id)}>查看原窗口</button>
          {owner && <button className="ghost-button" type="button" aria-expanded={edit === s.id}
            disabled={busy} onClick={() => setEdit(edit === s.id ? '' : s.id)}>
            {edit === s.id ? '收起' : s.excluded ? '恢复关联' : '纠正范围'}
          </button>}
        </div>
        {owner && group.namespace === 'qq' && !group.ended_at && s.evidence === 'native' &&
          s.instance && s.enabled && !s.contact && !s.excluded && !s.start && s.end === null &&
          <QQHistory key={group.revision} id={s.window_id}
            onRefresh={() => void change(async () => {}, '已刷新群记录。')} />}
        {edit === s.id && <EditRange source={s} busy={busy}
          submit={(start, end) => void change(() => groupSessions.amend(group, s, start, end), '来源已更新。原件和回执仍在原窗口。')} />}
      </section>)}
      {owner && !group.ended_at && <form className="group-source group-source--forget" ref={forgetForm}
        aria-label="遗忘本群" onSubmit={e => { e.preventDefault(); void forget(); }}>
        <strong>遗忘本群</strong>
        {preview ? <>
          <div>接收账号 {preview.receivers.join('、')}</div>
          <div>{preview.messages} 条收件与发言 · {preview.memories} 条记忆 · {preview.episodes} 条情节</div>
          {preview.partial && <strong>部分窗口只处理已关联的消息区间。已排除的原件将保留。</strong>}
          <small>清除这些来源的经历、看法、自动词条和待办。旧消息不再出现在群汇总中，图片预览也会失效。
            原记录与回执仍保留。手填设定、其他群和成员私聊不变。</small>
          <label className="field"><span className="field__label">此操作无法撤销。请输入群号 {group.external_id} 确认</span>
            <input className="input" autoComplete="off" aria-label="再次输入群号" maxLength={128}
              value={number} onChange={e => typeNumber(e.target.value.trim())} disabled={busy} /></label>
        </> : <small>先核对各接收账号的处理范围。</small>}
        {forgetError && <p role="alert" className="field__error">{forgetError}</p>}
        <div className="group-source__actions">
          {preview && <button type="button" className="ghost-button" disabled={busy}
            onClick={() => { review(undefined); typeNumber(''); }}>取消</button>}
          <button type="submit" className="btn btn--danger" disabled={busy || Boolean(preview && number !== group.external_id)}>
            {preview ? '确认遗忘本群' : '预览遗忘范围'}
          </button>
        </div>
      </form>}
    </div>
  </dialog>;
}
