import { useEffect, useRef, useState, type FormEvent } from 'react';
import { api } from '../api';
import { explainError } from '../errors';
import type { CalendarEntry, CalendarKind, CalendarWrite } from '../life-calendar-types';
import { calendarText, clock, readTimes, uuid, WEEKDAYS, weekday } from '../life/calendarModel';
import { field } from '../life/calendarSchedule';
import { formatInZone } from '../life/timelineModel';
import { CalendarDates, CalendarTimes } from './CalendarFields';

export type EntryEdit = { action: 'entry'; entry?: CalendarEntry } | { action: 'override'; entry: CalendarEntry };

export function CalendarEntryEditor({ task, day, today, timezone, close, saved, legacy }: {
  task: EntryEdit; day: string; today: string; timezone: string; close: () => void; legacy: boolean;
  saved: (day: string, message: string) => void;
}) {
  const {entry} = task;
  const once = task.action === 'override' ? task.entry : undefined;
  const [kind, setKind] = useState<CalendarKind>(entry?.kind ?? 'intent');
  const [key, setKey] = useState(uuid);
  const [parsed, setParsed] = useState<ReturnType<typeof calendarText>>(null);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const quick = useRef<HTMLInputElement>(null);
  const heading = useRef<HTMLHeadingElement>(null);
  const zone = entry?.timezone ?? timezone;
  useEffect(() => {
    heading.current?.scrollIntoView?.({block: 'start'});
    heading.current?.focus({preventScroll: true});
  }, []);

  function parse() {
    const result = calendarText(quick.current?.value ?? '', today);
    if (!result) return setError('可输入“后天逛商场”“下个月买书”或带 YYYY-MM-DD 的一句话。');
    setError('');
    setKind('intent');
    setParsed(result);
    setKey(uuid());
  }
  async function write(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (busy) return;
    const fields = new FormData(event.currentTarget);
    const get = (name: string) => field(fields, name);
    const date_start = get('date_start') || day;
    setError('');
    try {
      const time = kind === 'intent' ? undefined : readTimes(get('start'), get('end'));
      if (time && time.start_minute >= time.end_minute) return setError('结束时刻须晚于开始时刻。跨夜班请用常规安排。');
      if (!once && !get('title')) return setError('请填写安排名称。');
      setBusy(true);
      if (once) {
        if (!once.occurrence_day || !time) return setError('未能确认原时段，请重新读取月历。');
        await api.lifeCalendarException(once.id, once.occurrence_day, {action: 'override', revision: once.revision, ...time});
      } else {
        const body: CalendarWrite = { kind, title: get('title'), request_key: key, date_start,
          date_end: kind === 'appointment' ? date_start : get('date_end'), ...time };
        if (entry) body.revision = entry.revision;
        if (kind === 'weekly') body.weekday = Number(get('weekday'));
        if (get('duration')) body.duration_minutes = Number(get('duration'));
        await api.writeLifeCalendar(body, entry?.id);
      }
      saved(date_start, once ? '已修改本次时段' : '已保存安排');
    } catch (cause) { setError(cause instanceof Error ? cause.message : explainError(cause).reason); }
    finally { setBusy(false); }
  }
  async function remove() {
    if (busy || !entry) return;
    setBusy(true);
    try {
      await api.removeLifeCalendar(entry);
      saved(day, '已取消安排');
    } catch (cause) { setError(explainError(cause).reason); }
    finally { setBusy(false); }
  }

  const first = parsed?.date_start ?? entry?.date_start ?? day;
  const last = parsed?.date_end ?? entry?.date_end ?? day;
  const from = once ? formatInZone(once.start_at, zone) : clock(entry?.start_minute ?? 540);
  const to = once ? formatInZone(once.end_at, zone) : clock(entry?.end_minute ?? 1020);
  return <section className="cal-editor" aria-label="日历编辑">
    <h3 ref={heading} tabIndex={-1}>{once ? '仅本次改时' : entry ? '编辑安排' : '新增日历安排'}</h3>
    <p className="cal-context">{once && once.title + ' · ' + once.occurrence_day + ' · '}{zone}</p>
    {!entry && <div className="cal-actions">
      <label>一句话预览<input className="field__input" ref={quick} placeholder="后天逛商场" /></label>
      <button disabled={busy} type="button" onClick={parse}>解析日期</button>
    </div>}
    <form onSubmit={write} key={key} onInput={() => setError('')}>
      <fieldset className="cal-form" disabled={busy}>
        <div className="cal-fields">
          {!once && <>
            {!entry && <label>类型<select value={kind} onChange={e => setKind(e.target.value as CalendarKind)}>
              <option value="intent">弹性计划</option>
              <option value="appointment">固定时间</option>
              {legacy && <option value="weekly">每周重复</option>}
            </select></label>}
            <label>安排名称<input name="title" maxLength={120} required defaultValue={parsed?.title ?? entry?.title ?? ''} /></label>
            <CalendarDates first={kind === 'appointment' ? '约定日期' : '起始日期'} start={first} end={last}
              single={kind === 'appointment'} />
            {kind === 'weekly' && <label>重复星期<select name="weekday" defaultValue={entry?.weekday ?? weekday(day)}>
              {WEEKDAYS.map((label, i) => <option key={label} value={i}>{label}</option>)}
            </select></label>}
          </>}
          {kind === 'intent' ? <label>预计时长（可选，分钟）<input name="duration" type="number" min="5" max="1440"
            defaultValue={entry?.duration_minutes ?? ''} /></label>
            : <CalendarTimes from={from} to={to} overnight={false} />}
        </div>
        {!once && <p className="cal-hint">{kind === 'intent'
          ? '在所选日期内另找时间安排，预计时长仅供规划。'
          : '这个时段会留给约定。需要到点发消息，请单独设置提醒。'}</p>}
        <div className="cal-actions">
          <button type="submit" className="cal-primary">保存</button>
          <button type="button" onClick={close}>结束编辑</button>
          {entry && !once && <button type="button" onClick={() => void remove()}>取消此安排</button>}
        </div>
      </fieldset>
    </form>
    {error && <p role="alert">{error}</p>}
  </section>;
}
