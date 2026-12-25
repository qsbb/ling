import { useEffect, useState, type FormEvent } from 'react';
import { api } from '../api';
import { explainError } from '../errors';
import type { CalendarEntry, CalendarKind, CalendarWrite, LifeCalendar } from '../life-calendar-types';
import type { LifeTimelineOut } from '../types';
import { LifeTimelinePanel } from './LifeTimeline';
import '../life-calendar.css';

const WEEKDAYS = ['周一', '周二', '周三', '周四', '周五', '周六', '周日'];
const KINDS: Record<CalendarKind, string> = { intent: '弹性计划', appointment: '固定时间', weekly: '每周重复' };
const DAY = 86_400_000; // Arithmetic on ISO date labels, never on local timestamps.

function isoDate(ms: number): string {
  return new Date(ms).toISOString().slice(0, 10);
}

export function calendarCells(month: string): Array<string | null> {
  const [year, m] = month.split('-').map(Number) as [number, number];
  const first = Date.UTC(year, m - 1, 1);
  const next = Date.UTC(year, m, 1);
  const offset = (new Date(first).getUTCDay() + 6) % 7;
  return [...Array<null>(offset).fill(null), ...Array.from({ length: (next - first) / DAY }, (_, i) => isoDate(first + i * DAY))];
}

export function calendarText(text: string, today: string): Pick<CalendarWrite, 'title' | 'date_start' | 'date_end'> | null {
  const match = /^(下个月|今天|明天|后天|\d{4}-\d{2}-\d{2})\s*(.+)$/u.exec(text.trim());
  if (!match?.[1] || !match[2]?.trim()) return null;
  const title = match[2].trim();
  const day = Date.parse(today + 'T00:00:00Z');
  if (match[1] === '下个月') {
    const [year, month] = today.split('-').map(Number) as [number, number];
    return { title, date_start: isoDate(Date.UTC(year, month, 1)), date_end: isoDate(Date.UTC(year, month + 1, 0)) };
  }
  const offset: Record<string, number> = { 今天: 0, 明天: 1, 后天: 2 };
  const date = offset[match[1]] === undefined ? match[1] : isoDate(day + DAY * offset[match[1]]!);
  const value = Date.parse(date + 'T00:00:00Z');
  return Number.isFinite(value) && isoDate(value) === date ? { title, date_start: date, date_end: date } : null;
}

function moveMonth(month: string, by: number): string {
  const [year, m] = month.split('-').map(Number) as [number, number];
  return isoDate(Date.UTC(year, m - 1 + by, 1)).slice(0, 7);
}

function uuid(): string {
  const bytes = crypto.getRandomValues(new Uint8Array(16));
  bytes[6] = (bytes[6]! & 15) | 64;
  bytes[8] = (bytes[8]! & 63) | 128;
  const h = Array.from(bytes, b => b.toString(16).padStart(2, '0')).join('');
  return [h.slice(0, 8), h.slice(8, 12), h.slice(12, 16), h.slice(16, 20), h.slice(20)].join('-');
}

function clock(value: number | null): string {
  return value === null ? '' : Math.floor(value / 60).toString().padStart(2, '0') + ':' + (value % 60).toString().padStart(2, '0');
}

function minute(value: string): number {
  const [h, m] = value.split(':').map(Number) as [number, number];
  return h * 60 + m;
}

function EntryLabel({ entry }: { entry: CalendarEntry }) {
  const state = entry.conflict ? '时段冲突' : entry.overridden ? '仅此一次修改' :
    entry.kind === 'intent' ? (entry.selected_day ? '已安排 ' + entry.selected_day : '未安排') : KINDS[entry.kind];
  return <><strong>{entry.title}</strong> <small>{state}</small></>;
}

interface CalendarSync {
  today?: LifeTimelineOut | null;
  onTodayChange?: (value: LifeTimelineOut) => void;
}

export function LifeCalendarDisclosure(props: CalendarSync) {
  const [open, setOpen] = useState(false);
  return (
    <details className="life-full-schedule" onToggle={event => setOpen(event.currentTarget.open)}>
      <summary>月历与固定日程</summary>
      {open && <LifeCalendarPanel {...props} />}
    </details>
  );
}

function LifeCalendarPanel({today, onTodayChange}: CalendarSync) {
  const [month, setMonth] = useState<string>();
  const [data, setData] = useState<LifeCalendar | null>(null);
  const [error, setError] = useState('');
  const [change, setChange] = useState(0);
  const [selected, setSelected] = useState('');
  const [dayTimeline, setDayTimeline] = useState<LifeTimelineOut | null>(null);
  const [dayError, setDayError] = useState('');
  const [showDayTimeline, setShowDayTimeline] = useState(false);
  const [scheduleChange, setScheduleChange] = useState(0);
  const [busy, setBusy] = useState(false);
  const [editing, setEditing] = useState<CalendarEntry>();
  const [kind, setKind] = useState<CalendarKind>('intent');
  const [title, setTitle] = useState('');
  const [from, setFrom] = useState('');
  const [to, setTo] = useState('');
  const [start, setStart] = useState('09:00');
  const [end, setEnd] = useState('17:00');
  const [weekday, setWeekday] = useState(0);
  const [duration, setDuration] = useState('');
  const [quick, setQuick] = useState('');
  const [note, setNote] = useState('');
  const [key, setKey] = useState(uuid);

  useEffect(() => {
    let live = true;
    void api.lifeCalendar(month).then(result => {
      if (!live) return;
      setData(result);
      setError('');
      setSelected(previous => previous.startsWith(result.month.slice(0, 7)) ? previous :
        (result.display_today.startsWith(result.month.slice(0, 7)) ? result.display_today : result.month));
      setFrom(previous => previous || result.actor_today);
      setTo(previous => previous || result.actor_today);
    }).catch(cause => {
      if (live) { setData(null); setError(explainError(cause).reason); }
    });
    return () => { live = false; };
  }, [month, change, today?.revision, scheduleChange]);

  useEffect(() => {
    if (!showDayTimeline || !selected) return;
    let live = true;
    setDayTimeline(null);
    setDayError('');
    void api.lifeTimeline(selected).then(result => live && setDayTimeline(result))
      .catch(cause => { if (live) setDayError(explainError(cause).reason); });
    return () => { live = false; };
  }, [showDayTimeline, selected, change, today?.revision]);

  function clear() {
    setEditing(undefined);
    setTitle('');
    setDuration('');
    setKey(uuid());
  }

  async function mutate(action: () => Promise<unknown>, done: string) {
    if (busy) return;
    setBusy(true);
    setNote('');
    try {
      await action();
      setNote(done);
      setChange(value => value + 1);
      if (onTodayChange) {
        void api.lifeTimeline().then(onTodayChange).catch(() => setNote(`${done}。今天的安排未能重新读取。`));
      }
    } catch (cause) {
      setNote(explainError(cause).reason);
    } finally {
      setBusy(false);
    }
  }

  function edit(entry: CalendarEntry) {
    setEditing(entry);
    setKind(entry.kind); setTitle(entry.title);
    setFrom(entry.date_start); setTo(entry.date_end);
    setWeekday(entry.weekday ?? 0);
    setStart(clock(entry.start_minute) || '09:00');
    setEnd(clock(entry.end_minute) || '17:00');
    setDuration(entry.duration_minutes?.toString() ?? '');
    setKey(uuid());
  }

  function write(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const body: CalendarWrite = { kind, title, date_start: from, date_end: kind === 'appointment' ? from : to, request_key: key };
    if (editing) body.revision = editing.revision;
    if (kind !== 'intent') { body.start_minute = minute(start); body.end_minute = minute(end); }
    if (kind === 'weekly') body.weekday = weekday;
    if (kind === 'intent' && duration) body.duration_minutes = Number(duration);
    void mutate(async () => { await api.writeLifeCalendar(body, editing?.id); clear(); }, '已保存，空档由角色自己决定。');
  }

  function preview() {
    if (!data) return;
    const parsed = calendarText(quick, data.actor_today);
    if (!parsed) { setNote('可输入“后天逛商场”“下个月买书”或带 YYYY-MM-DD 的一句话。'); return; }
    clear(); setKind('intent'); setTitle(parsed.title); setFrom(parsed.date_start); setTo(parsed.date_end);
    setNote('已填入预览，还没有保存。确认日期和时区后可保存。');
  }

  if (error) return <div className="life-full-schedule__body" role="alert">
    {error} <button type="button" className="button button--small" onClick={() => setChange(c => c + 1)}>重试</button>
  </div>;
  if (!data) return <p className="life-full-schedule__body">正在读取月历…</p>;
  const current = data.month.slice(0, 7);
  const dateItems = data.entries.filter(item => item.kind !== 'intent' || item.date_start === item.date_end || item.selected_day);
  const broad = data.entries.filter(item => item.kind === 'intent' && item.date_start !== item.date_end && !item.selected_day);
  const containsDay = (item: CalendarEntry, day: string) => item.selected_day ? item.selected_day === day : item.display_dates.includes(day);

  return <div className="life-full-schedule__body life-calendar">
    <div className="life-calendar__toolbar">
      <button type="button" onClick={() => setMonth(moveMonth(current, -1))}>上月</button>
      <strong>{current}</strong>
      <button type="button" onClick={() => setMonth(moveMonth(current, 1))}>下月</button>
      <button type="button" onClick={() => setMonth(data.display_today.slice(0, 7))}>本月</button>
    </div>
    <p className="page__hint">展示时区：{data.display_timezone} · 新安排时区：{data.actor_timezone}</p>
    <div className="life-calendar__grid" aria-label="月历">
      {WEEKDAYS.map(s => <span key={s} className="life-calendar__weekday">{s}</span>)}
      {calendarCells(current).map((day, i) => day ? <button type="button" key={day} aria-label={day} aria-pressed={day === selected}
        onClick={() => { setSelected(day); setShowDayTimeline(false); }}>
        <span>{Number(day.slice(-2))}</span>
        {dateItems.filter(item => containsDay(item, day)).slice(0, 2).map(item =>
          <small key={item.kind + item.id} className={item.conflict ? 'life-calendar__conflict' : ''}>{item.title}</small>)}
      </button> : <span key={'pad' + i} />)}
    </div>

    {broad.length > 0 && <section>
      <h3>日期范围意向（不占用整段时间）</h3>
      <ul>{broad.map(item => <li key={item.id}><EntryLabel entry={item} /> · {item.date_start} 至 {item.date_end}
        <button type="button" onClick={() => edit(item)}>编辑</button>
      </li>)}</ul>
    </section>}

    <section>
      <h3>{selected} 的日历安排</h3>
      {!data.plan_states[selected] || data.plan_states[selected] === 'pending' ?
        <p className="page__hint">当天时间轴尚未生成或有待更新，下面是已经录入的日历。</p> : null}
      {dateItems.some(item => containsDay(item, selected)) ?
        <ul>{dateItems.filter(item => containsDay(item, selected)).map(item =>
          <li key={item.kind + item.id}><EntryLabel entry={item} />
            {item.kind === 'weekly' ? <>
              <button type="button" disabled={busy} onClick={() => item.occurrence_day && void mutate(
                () => api.lifeCalendarException(item.id, item.occurrence_day!, { action: 'skip', revision: item.revision }),
                '仅跳过本次。',
              )}>跳过本次</button>
              <button type="button" disabled={busy} onClick={() => {
                const a = minute(start), b = minute(end);
                if (!item.occurrence_day || !Number.isFinite(a) || !Number.isFinite(b)) { setNote('请先在表单填入新起止时刻。'); return; }
                void mutate(() => api.lifeCalendarException(item.id, item.occurrence_day!, {
                  action: 'override', revision: item.revision, start_minute: a, end_minute: b,
                }), '仅更新本次时段。');
              }}>仅本次改为表单时间（{start}–{end}）</button>
              {item.overridden && <button type="button" disabled={busy} onClick={() => item.occurrence_day && void mutate(
                () => api.lifeCalendarException(item.id, item.occurrence_day!, { action: 'restore', revision: item.revision }),
                '已恢复本次的原规则。',
              )}>恢复原时段</button>}
            </> : <button type="button" onClick={() => edit(item)}>编辑</button>}
          </li>)}</ul> : <p className="page__hint">没有已录入的日历安排。</p>}
      <button type="button" aria-expanded={showDayTimeline} onClick={() => setShowDayTimeline(value => !value)}>
        {showDayTimeline ? '收起当天时间轴' : '查看当天时间轴'}
      </button>
      {showDayTimeline && (dayTimeline ?
        <>
          {dayTimeline.action?.position === 'today' && (
            <button type="button" className="ghost-button" onClick={() => {
              const element = document.querySelector<HTMLElement>('.life-today [data-testid="tl-generate-button"]');
              element?.scrollIntoView({block: 'center'});
              element?.focus({preventScroll:true});
            }}>回到今天</button>
          )}
          <LifeTimelinePanel key={dayTimeline.display_date} title="当天时间轴" timeline={dayTimeline}
            onTimelineChange={next => {
              if (next.display_date !== selected) return;
              if (next.revision !== dayTimeline.revision) setScheduleChange(v => v + 1);
              setDayTimeline(next);
              if (next.display_date === today?.display_date) onTodayChange?.(next);
            }} />
        </> :
        <p role={dayError ? 'alert' : 'status'}>{dayError || '正在读取时间轴…'}</p>)}
    </section>

    <section>
      <h3>每周规则</h3>
      {data.rules.length ? <ul>{data.rules.map(rule => <li key={rule.id}>
        <strong>{rule.title}</strong> · {WEEKDAYS[rule.weekday ?? 0]} {clock(rule.start_minute)}–{clock(rule.end_minute)}
        <button type="button" onClick={() => edit(rule)}>编辑规则</button>
        {data.skipped[rule.id]?.map(day => <button key={day} type="button" disabled={busy} onClick={() => void mutate(
          () => api.lifeCalendarException(rule.id, day, { action: 'restore', revision: rule.revision }),
          '已恢复该日的原规则。',
        )}>恢复 {day}</button>)}
      </li>)}</ul> : <p className="page__hint">本月没有每周规则。</p>}
    </section>

    <section aria-label="日历编辑">
      <h3>{editing ? '编辑：' + editing.title : '新增日历安排'}</h3>
      <div className="life-calendar__quick">
        <label>一句话预览<input className="field__input" value={quick} placeholder="后天逛商场" onChange={event => setQuick(event.target.value)} /></label>
        <button type="button" onClick={preview}>解析日期</button>
      </div>
      <form className="life-calendar__form" onSubmit={write}>
        <label>类型<select className="field__input" value={kind} disabled={!!editing} onChange={event => setKind(event.target.value as CalendarKind)}>
          {Object.entries(KINDS).map(([value, label]) => <option key={value} value={value}>{label}</option>)}
        </select></label>
        <label>安排名称<input className="field__input" value={title} maxLength={120} required onChange={event => setTitle(event.target.value)} /></label>
        <label>{kind === 'appointment' ? '约定日期' : '起始日期'}<input className="field__input" type="date" required value={from} onChange={event => {
          setFrom(event.target.value); if (!to || to < event.target.value) setTo(event.target.value);
        }} /></label>
        {kind !== 'appointment' && <label>结束日期<input className="field__input" type="date" required value={to} min={from} onChange={event => setTo(event.target.value)} /></label>}
        {kind === 'weekly' && <label>重复星期<select className="field__input" value={weekday} onChange={event => setWeekday(Number(event.target.value))}>
          {WEEKDAYS.map((day, i) => <option key={day} value={i}>{day}</option>)}
        </select></label>}
        <label>开始时刻<input className="field__input" type="time" value={start} required={kind !== 'intent'} onChange={event => setStart(event.target.value)} /></label>
        <label>结束时刻<input className="field__input" value={end} placeholder="17:00" pattern="([01][0-9]|2[0-3]):[0-5][0-9]|24:00" required={kind !== 'intent'} onChange={event => setEnd(event.target.value)} /></label>
        {kind === 'intent' && <label>预计时长（可选，分钟）<input className="field__input" type="number" min="5" max="1440" value={duration} onChange={event => setDuration(event.target.value)} /></label>}
        <div className="life-calendar__toolbar">
          <button type="submit" disabled={busy}>保存</button>
          {editing && <>
            <button type="button" onClick={clear}>结束编辑</button>
            <button type="button" disabled={busy} onClick={() => void mutate(async () => {
              await api.removeLifeCalendar(editing); clear();
            }, '已取消此安排。')}>取消此安排</button>
          </>}
        </div>
      </form>
      {note && <p role="status">{note}</p>}
    </section>
  </div>;
}
