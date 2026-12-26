import { useEffect, useRef, useState, type FormEvent } from 'react';
import { api, ApiError } from '../api';
import { explainError } from '../errors';
import type { CalendarAdjustment, CalendarEntry, ScheduleCommand, SchedulePreview } from '../life-calendar-types';
import { adjustmentLabel, entryTime, rangeLabel, WEEKDAYS, weekday } from '../life/calendarModel';
import { adjustmentTitle, buildScheduleCommand, type ScheduleEdit } from '../life/calendarSchedule';
import { AdjustmentFields, ScheduleFields } from './CalendarFields';

export function CalendarEntryText({ item, day, zone, showExplanation = true }: {
  item: CalendarEntry; day: string; zone: string; showExplanation?: boolean;
}) {
  const time = entryTime(item, day, zone);
  const extra = [
    item.teaching_week && `第 ${item.teaching_week} 教学周`,
    item.location,
    item.preparation_minutes && `提前 ${item.preparation_minutes} 分钟准备`,
  ].filter(Boolean).join(' · ');
  return <div className="cal-entry">
    <div>{time && <time>{time}</time>}
      {item.conflict && <strong className="cal-conflict">时段冲突</strong>}
    </div>
    <strong>{item.title}</strong>
    {extra && <small>{extra}</small>}
    {showExplanation && item.explanation && <small>{item.explanation}</small>}
  </div>;
}

function PreviewColumn({ entries, opposite, day, zone, before }: {
  entries: CalendarEntry[]; opposite: CalendarEntry[]; day: string; zone: string; before: boolean;
}) {
  return <div>
    <h5>{before ? '原安排' : '调整后'}</h5>
    {!entries.length && <p className="cal-hint">无固定时段</p>}
    {entries.map(item => {
      const same = opposite.find(other => other.kind === item.kind && other.id === item.id);
      const kept = same && same.title === item.title && same.start_at === item.start_at && same.end_at === item.end_at
        && same.location === item.location && same.preparation_minutes === item.preparation_minutes
        && same.teaching_week === item.teaching_week;
      return <div className="cal-review-entry" key={item.kind + item.id + item.start_at}>
        <CalendarEntryText item={item} day={day} zone={zone} />
        {before ? !same && <span>撤下</span> : <span>{kept ? '保留' : same ? '变更' : '新增'}</span>}
      </div>;
    })}
  </div>;
}

function Preview({ result, command, restore }: {
  result: SchedulePreview; command: ScheduleCommand; restore?: CalendarAdjustment;
}) {
  const adjustment = restore ?? command.adjustment;
  const target = adjustment?.target_day;
  const original = adjustment?.date_start;
  const conflicts = result.days.filter(day => day.after.some(item => item.conflict));
  const firstConflict = useRef<HTMLElement>(null);
  return <section aria-label="常规安排预览" className="cal-preview">
    <h4>预览变动 · {result.timezone}</h4>
    {command.schedule && <p>{command.schedule.title} · {rangeLabel(command.schedule.date_start, command.schedule.date_end)}</p>}
    {command.adjustment && <p>{adjustmentLabel(command.adjustment)}</p>}
    {result.truncated && <p className="cal-warning">仅展示部分日期，保存将作用于整个生效范围。</p>}
    {!!conflicts.length && <button type="button" className="cal-text" onClick={() => {
      firstConflict.current?.scrollIntoView?.({block: 'center'});
      firstConflict.current?.focus({preventScroll:true});
    }}>
      <span className="cal-conflict">预览中有 {conflicts.length} 天时段冲突，查看首处 ›</span>
    </button>}
    {!result.days.length && <p className="cal-hint">预览中没有受影响的固定时段。</p>}
    <div className="cal-review-days">
      {result.days.map(({day, before, after}) => <section key={day} tabIndex={-1}
        ref={day === conflicts[0]?.day ? firstConflict : undefined}>
        <h4>{target && day === original ? '原日 · ' : target === day ? '目标日 · ' : ''}{day} {WEEKDAYS[weekday(day)]}</h4>
        <div className="cal-review-pair">
          <PreviewColumn entries={before} opposite={after} day={day} zone={result.timezone} before />
          <PreviewColumn entries={after} opposite={before} day={day} zone={result.timezone} before={false} />
        </div>
      </section>)}
    </div>
  </section>;
}

interface ScheduleReview {
  command: ScheduleCommand;
  result: SchedulePreview;
}

export function CalendarScheduleEditor({ task, day, timezone, close, saved, reload }: {
  task: ScheduleEdit; day: string; timezone: string; close: () => void;
  saved: (day: string, message: string) => void; reload: () => void;
}) {
  const [review, setReview] = useState<ScheduleReview>();
  const [busy, setBusy] = useState(false);
  const [stale, setStale] = useState(false);
  const [error, setError] = useState('');
  const heading = useRef<HTMLHeadingElement>(null);
  const {schedule} = task;

  useEffect(() => {
    heading.current?.scrollIntoView?.({block: 'start'});
    heading.current?.focus({preventScroll: true});
  }, [review]);
  function failed(cause: unknown) {
    setError(cause instanceof ApiError || cause instanceof TypeError ? explainError(cause).reason
      : cause instanceof Error ? cause.message : '请核对日期和时段。');
    setStale(cause instanceof ApiError && [409, 404].includes(cause.status));
  }
  async function preview(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (busy || stale || review) return;
    setError('');
    try {
      const command = buildScheduleCommand(task, new FormData(event.currentTarget));
      setBusy(true);
      const result = await api.previewLifeSchedule(command);
      setReview({command, result});
    } catch (cause) { failed(cause); }
    finally { setBusy(false); }
  }
  async function apply() {
    if (busy || stale || !review || review.result.replayed) return;
    setBusy(true);
    setError('');
    const { command, result } = review;
    try {
      const receipt = await api.applyLifeSchedule({...command, preview_token: result.preview_token});
      const adjustment = task.action === 'restore' ? task.adjustment : command.adjustment;
      const affected = adjustment?.target_day ?? adjustment?.date_start;
      const dates = command.schedule;
      const next = dates && (day < dates.date_start || day > dates.date_end) ? dates.date_start : day;
      saved(affected || next, receipt.replayed ? '已核对之前的保存结果' : {save: '已保存常规安排', cancel: '已停用常规安排', adjust: '已保存调整', restore: '已撤销该次调整'}[task.action]);
    } catch (cause) { failed(cause); }
    finally { setBusy(false); }
  }
  return <section className="cal-editor" aria-label={adjustmentTitle(task)}>
    <h3 ref={heading} tabIndex={-1}>{adjustmentTitle(task)}</h3>
    {schedule && <p className="cal-context">{schedule.title}
      {!review && <> · {schedule.timezone}<br />{rangeLabel(schedule.date_start, schedule.date_end)}</>}
    </p>}
    {!review && task.action === 'adjust' && task.entry && <CalendarEntryText item={task.entry}
      day={task.entry.occurrence_day ?? day} zone={task.schedule.timezone} />}
    {task.action === 'restore' && <p>{adjustmentLabel(task.adjustment)}</p>}
    {task.action === 'cancel' && <p>停用后将移除这份安排尚未开始的时段。</p>}
    <form hidden={!!review} onSubmit={preview} onInput={() => { if (!stale) setError(''); }}>
      <fieldset disabled={busy || stale} className="cal-form">
        {task.action === 'save' && <ScheduleFields schedule={schedule} day={day} timezone={timezone} />}
        {task.action === 'adjust' && <AdjustmentFields schedule={task.schedule} day={day} entry={task.entry} />}
        <div className="cal-actions">
          <button className="cal-primary" type="submit">{busy ? '读取中…' : '预览变动'}</button>
          {!stale && <button type="button" onClick={close}>取消</button>}
        </div>
      </fieldset>
    </form>
    {review && (review.result.replayed ? <>
      <p role="status">这份通知已处理，不会重复调整。</p>
      <div className="cal-actions">
        <button type="button" className="cal-primary" onClick={reload}>返回月历</button>
        <button type="button" onClick={() => setReview(undefined)}>返回修改</button>
      </div>
    </> : <>
      <Preview {...review} restore={task.action === 'restore' ? task.adjustment : undefined} />
      <div className="cal-actions">
        <button type="button" disabled={busy || stale} className="cal-primary" onClick={() => void apply()}>
          {busy ? '保存中…' : task.action === 'restore' ? '确认撤销' : task.action === 'cancel' ? '确认停用' : '确认保存'}
        </button>
        {!stale && <>
          <button type="button" disabled={busy} onClick={() => { setReview(undefined); setError(''); }}>返回修改</button>
          <button type="button" disabled={busy} onClick={close}>取消</button>
        </>}
      </div>
    </>)}
    {error && <p role="alert">{error}</p>}
    {stale && <button type="button" onClick={reload}>重新读取月历</button>}
  </section>;
}
