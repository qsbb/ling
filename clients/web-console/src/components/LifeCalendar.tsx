import { useCallback, useEffect, useRef, useState } from 'react';
import { useTimelineRead } from '../life/useTimelineClock';
import { api, ApiError } from '../api';
import { explainError } from '../errors';
import type { CalendarEntry, LifeCalendar } from '../life-calendar-types';
import type { LifeTimelineOut } from '../types';
import {
  WEEKDAYS, adjustmentLabel, calendarCells, calendarDay, type CalendarDay, clock, moveMonth, rangeLabel, slotLabel, weekday,
} from '../life/calendarModel';
import type { ScheduleEdit } from '../life/calendarSchedule';
import { CalendarEntryEditor, type EntryEdit } from './CalendarEntryEditor';
import { CalendarEntryText, CalendarScheduleEditor } from './CalendarSchedule';
import { LifeTimelinePanel } from './LifeTimeline';
import '../life-calendar.css';

export { calendarCells, calendarText } from '../life/calendarModel';

interface CalendarSync {
  today?: LifeTimelineOut | null;
  bodyVersion?: string | null;
  onRefreshToday?: () => void;
  onOpenToday?: () => void;
  target?: {day: string};
  onNotes?: (value: CalendarDay) => void;
}

type Edit = ScheduleEdit | EntryEdit;

function containsDay(item: CalendarEntry, day: string) {
  return item.selected_day ? item.selected_day === day : item.display_dates.includes(day);
}

function entryKey(item: CalendarEntry) {
  return [item.kind, item.id, item.start_at].join('/');
}

function ScheduleList({ data, edit }: { data: LifeCalendar; edit: (task: Edit) => void }) {
  const schedules = data.schedules ?? [];
  if (!schedules.length) return null;
  return <section aria-label="本月常规安排">
    <h3>常规安排</h3>
    {schedules.map(schedule => {
      const adjustments = data.adjustments?.filter(item => item.schedule_id === schedule.id) ?? [];
      const category = {work: '班表', school: '课表', other: '常规'}[schedule.category];
      const mode = schedule.cycle_length ? `${schedule.week_start ? '教学周内' : ''}每 ${schedule.cycle_length} 天轮班`
        : schedule.week_start ? '按教学周' : '每周重复';
      return <article key={schedule.id} className="cal-rule" aria-label={schedule.title}>
        <div className="cal-rule-head">
          <div>
            <h4>{schedule.title}</h4>
            <p className="cal-hint">{category} · {mode} · {rangeLabel(schedule.date_start, schedule.date_end)}</p>
          </div>
          <div className="cal-actions">
            <button type="button" onClick={() => edit({action:'adjust', schedule})}>调班、调课或休假</button>
            <button type="button" onClick={() => edit({action:'save', schedule})}>编辑规律</button>
          </div>
        </div>
        <details>
          <summary>查看 {schedule.slots.length} 个时段 · {schedule.timezone}</summary>
          {schedule.source && <p className="cal-hint">{schedule.source}</p>}
          {schedule.week_start && <p className="cal-hint">第一教学周从 {schedule.week_start} 开始</p>}
          {schedule.cycle_start && <p className="cal-hint">轮班从 {schedule.cycle_start} 开始</p>}
          <ul>{schedule.slots.map(slot => <li key={slot.id}>
            <strong>{slot.title}</strong> · {slotLabel(slot)}
          </li>)}</ul>
          <button type="button" onClick={() => edit({action:'cancel', schedule})}>停用这份安排</button>
        </details>
        {adjustments.length > 0 && <div className="cal-changes">
          <h4>本月调整</h4>
          {adjustments.map(item => <div className="cal-row" key={item.id}>
            <span>{adjustmentLabel(item)}</span>
            <button type="button" onClick={() => edit({action:'restore', schedule, adjustment: item})}>撤销这次调整</button>
          </div>)}
        </div>}
      </article>;
    })}
  </section>;
}

function SelectedDay({ data, selected, entries, editing, edit, exception }: {
  data: LifeCalendar; selected: string; entries: CalendarEntry[]; editing: boolean;
  edit: (task: Edit) => void; exception: (item: CalendarEntry, day: string, action: 'skip' | 'restore') => void;
}) {
  const plan = data.plan_states[selected];
  const note = data.day_notes?.[selected];
  const rules = new Map(data.schedules?.map(rule => [rule.id, rule]));
  return <>
    <h3>{selected} {WEEKDAYS[weekday(selected)]}</h3>
    {note?.length ? <p className="cal-context">{note.join(' · ')}</p> : null}
    {!plan || plan === 'pending' ? <p className="cal-hint">{plan === 'pending'
      ? '当天时间轴待更新' : '当天时间轴尚未生成'}</p> : null}
    {entries.length ? <ul className="cal-items">{entries.map(item => {
      const schedule = item.schedule_id ? rules.get(item.schedule_id) : undefined;
      // 同一份课表当天有多节、单节叠加多次调整时，保留每节的来由。
      const ids = item.adjustment_ids;
      const change = ids?.length === 1 && data.adjustments?.find(a => a.id === ids[0] && a.schedule_id === item.schedule_id);
      const summarized = schedule && change && !entries.some(e => e !== item && e.schedule_id === schedule.id)
        && note?.some(text => text.includes(schedule.title) && text.includes(change.source)
          && ((item.explanation && text.includes(item.explanation))
            || (change.action === 'move' && item.origin_day && text.includes(item.origin_day))));
      return <li key={entryKey(item)}>
        <CalendarEntryText item={item} day={selected} zone={data.display_timezone} showExplanation={!summarized} />
        <div className="cal-actions">
          {item.schedule_id ? schedule && <>
            {!summarized && <small>{schedule.title}</small>}
            <button type="button" className="cal-text" disabled={editing}
              onClick={() => edit({action: 'adjust', schedule, entry: item})}>调整这一次</button>
          </> : item.kind === 'weekly' ? <>
            <button type="button" className="cal-text" disabled={editing} onClick={() => edit({action: 'override', entry: item})}>仅本次改时</button>
            {item.occurrence_day && <button type="button" className="cal-text" disabled={editing}
              onClick={() => exception(item, item.occurrence_day!, item.overridden ? 'restore' : 'skip')}>
              {item.overridden ? '恢复原时段' : '跳过本次'}
            </button>}
          </> : <>
            <small>{item.kind === 'appointment' ? '固定时间' : item.selected_day ? '已选日期' : '弹性计划'}</small>
            <button type="button" className="cal-text" disabled={editing}
              onClick={() => edit({action:'entry', entry: item})}>编辑</button>
          </>}
        </div>
      </li>;
    })}</ul> : <p className="cal-hint">没有已录入的日历安排。</p>}
  </>;
}

export function LifeCalendarDisclosure({today, onRefreshToday, onOpenToday, target, onNotes, bodyVersion}: CalendarSync) {
  const disclosure = useRef<HTMLDetailsElement>(null);
  const heading = useRef<HTMLDivElement>(null);
  const [month, setMonth] = useState<string>();
  const [data, setData] = useState<LifeCalendar | null>(null);
  const [error, setError] = useState('');
  const [change, setChange] = useState(0);
  const [selected, setSelected] = useState('');
  const [dayTimeline, setDayTimeline] = useState<LifeTimelineOut | null>(null);
  const [dayError, setDayError] = useState('');
  const [showDayTimeline, setShowDayTimeline] = useState(false);
  const [busy, setBusy] = useState(false);
  const [task, setTask] = useState<Edit>();
  const [note, setNote] = useState('');
  const [writeError, setWriteError] = useState('');
  const [open, setOpen] = useState(false);
  const [readStarted, setReadStarted] = useState<number>();

  useEffect(() => {
    if (!target || !disclosure.current) return;
    disclosure.current.open = true;
    if (!task) {
      setMonth(target.day.slice(0, 7));
      setSelected(target.day);
      setShowDayTimeline(false);
    }
    disclosure.current.scrollIntoView?.({block: 'start'});
    disclosure.current.querySelector('summary')?.focus({preventScroll: true});
  }, [target]);

  const displayDate = today?.display_date;
  const displayMonth = displayDate?.slice(0, 7);
  const openToday = selected === displayDate ? onOpenToday : undefined;
  const inlineTimeline = showDayTimeline && !openToday;
  const selectedMonth = month ?? displayMonth;
  const read = open || !!displayDate;
  const readingToday = selectedMonth === displayMonth;

  useEffect(() => {
    if (!read) return;
    let live = true;
    void api.lifeCalendar(selectedMonth).then(result => {
      if (!live) return;
      setData(result);
      setError('');
      setSelected(previous => previous.startsWith(result.month.slice(0, 7)) ? previous :
        (result.display_today.startsWith(result.month.slice(0, 7)) ? result.display_today : result.month));
    }).catch(cause => {
      if (!live) return;
      setError(explainError(cause).reason);
    });
    return () => { live = false; };
  }, [selectedMonth, displayDate, change, today?.revision, read]);

  useEffect(() => {
    if (!displayDate || !displayMonth || !onNotes) return;
    let live = true;
    const report = (result: LifeCalendar | null) => {
      if (!live) return;
      onNotes(calendarDay(displayDate, result));
      // 最多提前一天准备。月末还要看次月第一天的早班。
      if (result && displayDate === calendarCells(displayMonth).at(-1) && displayMonth < '9998-12') {
        void api.lifeCalendar(moveMonth(displayMonth, 1)).then(following => {
          if (live) onNotes(calendarDay(displayDate, result, following));
        }).catch(() => { /* 保留已经读到的本月依据。 */ });
      }
    };
    if (readingToday) {
      if (error) report(null);
      else if (data?.month.startsWith(displayMonth)) report(data);
    } else {
      // 查看其他月份时，跨月调动仍可能改变今天。
      void api.lifeCalendar(displayMonth).then(report, () => report(null));
    }
    return () => { live = false; };
  }, [displayDate, displayMonth, readingToday, readingToday ? data : null, readingToday ? error : '', change, today?.revision, onNotes]);

  const [version, refresh] = useState(0);
  const [checkingDay, setCheckingDay] = useState(false);
  const readSelected = useCallback(() => refresh(x => x + 1), []);
  useTimelineRead(open && inlineTimeline && !checkingDay && !dayError ? dayTimeline : null, readSelected, readStarted);
  useEffect(() => {
    if (!open || !inlineTimeline || !selected) {
      setDayTimeline(null);
      return;
    }
    const visible = () => { if (!document.hidden) readSelected(); };
    document.addEventListener('visibilitychange', visible);
    let live = true;
    setDayTimeline(old => old?.display_date === selected ? old : null);
    setCheckingDay(true);
    setDayError('');
    const started = Date.now();
    void api.lifeTimeline(selected).then(result => {
      if (!live) return;
      if (result.state === 'unavailable') {
        setDayError('暂时无法读取日程');
        return;
      }
      setReadStarted(started);
      setDayTimeline(result);
    }).catch(cause => {
      if (!live) return;
      if (cause instanceof ApiError && [401, 403].includes(cause.status)) setDayTimeline(null);
      setDayError(explainError(cause).reason);
    }).finally(() => { if (live) setCheckingDay(false); });
    return () => { live = false; document.removeEventListener('visibilitychange', visible); };
  }, [open, inlineTimeline, selected, change, today?.revision, bodyVersion, version, readSelected]);

  function go(day: string) {
    setMonth(day.slice(0, 7));
    setSelected(day);
    setNote('');
    setShowDayTimeline(false);
    setWriteError('');
  }
  function edit(next: Edit) {
    setTask(next);
    setNote('');
    setWriteError('');
  }
  function close() {
    setTask(undefined);
    requestAnimationFrame(() => {
      heading.current?.scrollIntoView?.({block: 'start'});
      heading.current?.focus({preventScroll:true});
    });
  }
  function reload() {
    close();
    setChange(value => value + 1);
  }
  function saved(day: string, message: string) {
    if (!disclosure.current) return;
    go(day);
    reload();
    setNote(message);
    // 让今天的自动更新和手动保存共用同一个读取顺序。
    onRefreshToday?.();
  }
  async function exception(item: CalendarEntry, day: string, action: 'skip' | 'restore') {
    if (busy) return;
    setBusy(true);
    setWriteError('');
    try {
      await api.lifeCalendarException(item.id, day, {action, revision: item.revision});
      saved(day, action === 'skip' ? '仅跳过本次' : '已恢复原时段');
    } catch (cause) {
      setWriteError(explainError(cause).reason);
    } finally { setBusy(false); }
  }

  function calendar(data: LifeCalendar) {
    const current = data.month.slice(0, 7);
    const dateItems = data.entries.filter(item => item.kind !== 'intent' || item.date_start === item.date_end || item.selected_day);
    const broad = data.entries.filter(item => item.kind === 'intent' && item.date_start !== item.date_end && !item.selected_day);
    const offersSchedules = Array.isArray(data.schedules);
    if (task) {
      const props = {day: selected, timezone: data.actor_timezone, close, saved};
      return task.action === 'entry' || task.action === 'override'
        ? <CalendarEntryEditor {...props} task={task} today={data.actor_today} legacy={!offersSchedules} />
        : <CalendarScheduleEditor {...props} task={task} reload={reload} />;
    }
    return <>
      <div className="cal-toolbar" ref={heading} tabIndex={-1}>
        <div className="cal-actions">
          <button type="button" disabled={current <= '1970-01'} onClick={() => go(moveMonth(current, -1) + '-01')}>上月</button>
          <input className="cal-month" aria-label="选择月份" type="month" min="1970-01" max="9998-12"
            value={current} onChange={event => { if (event.target.value && event.target.validity.valid) go(event.target.value + '-01'); }} />
          <button type="button" disabled={current >= '9998-12'} onClick={() => go(moveMonth(current, 1) + '-01')}>下月</button>
          <button type="button" className="cal-text" onClick={() => go(data.display_today)}>今天</button>
        </div>
        <div className="cal-actions">
          <button type="button" disabled={busy} onClick={() => edit({action:'entry'})}>＋ 日历安排</button>
          {offersSchedules && <button type="button" disabled={busy} className="cal-primary"
            onClick={() => edit({action:'save'})}>＋ 常规安排</button>}
        </div>
      </div>
      <p className="cal-hint">显示时区 {data.display_timezone}
        {data.display_timezone !== data.actor_timezone && ' · 新安排时区 ' + data.actor_timezone}
      </p>
      {note && <p role="status">{note}</p>}
      {writeError && <p role="alert">{writeError}</p>}
      <div className="cal-overview">
        <div className="life-calendar__grid" aria-label="月历">
          {WEEKDAYS.map(s => <span key={s} className="life-calendar__weekday">{s}</span>)}
          {calendarCells(current).map((day, index) => {
            if (!day) return <span key={'pad' + index} />;
            const items = dateItems.filter(item => containsDay(item, day));
            const conflict = items.some(item => item.conflict);
            const changed = !!data.day_notes?.[day]?.length;
            return <button type="button" key={day} aria-label={day} aria-pressed={day === selected}
              aria-current={day === data.display_today ? 'date' : undefined}
              aria-description={[changed && '有变动', conflict && '时段冲突', ...items.map(i => i.title)].filter(Boolean).join(' · ')}
              onClick={() => go(day)}>
              <span>{Number(day.slice(-2))}{conflict ? <b className="cal-conflict"> !</b> : changed ? <b> 调</b> : null}</span>
              {items.slice(0, 2).map(item => <small key={entryKey(item)}>{item.title}</small>)}
              {items.length > 0 && <i aria-hidden="true" />}
            </button>;
          })}
        </div>
        <section className="cal-selected">
          <SelectedDay data={data} selected={selected} entries={dateItems.filter(item => containsDay(item, selected))}
            editing={busy} edit={edit} exception={(item, day, action) => void exception(item, day, action)} />
          {openToday ? (
            <button type="button" className="cal-text" onClick={openToday}>查看今天的完整安排</button>
          ) : (
            <button type="button" className="cal-text" aria-expanded={showDayTimeline}
              onClick={() => setShowDayTimeline(value => !value)}>
              {showDayTimeline ? '收起当天时间轴' : '查看当天时间轴'}
            </button>
          )}
        </section>
      </div>
      {inlineTimeline && dayTimeline &&
        <LifeTimelinePanel ownerControls={today ? 'day' : 'full'} key={dayTimeline.display_date}
          title="当天时间轴" timeline={dayTimeline} recordsHidden={checkingDay || !!dayError}
          onTimelineChange={(next, started) => {
            if (next.display_date !== selected) return;
            if (next.state === 'unavailable') { setDayError('暂时无法读取日程'); return; }
            if (next.revision !== dayTimeline.revision) setChange(v => v + 1);
            setReadStarted(started);
            setDayTimeline(next);
            if (next.display_date === data.display_today) onRefreshToday?.();
          }} />}
      {inlineTimeline && (!dayTimeline || dayError) &&
          <p role={dayError ? 'alert' : 'status'}>{dayError || '正在读取时间轴…'}
            {dayError && <button type="button" className="cal-text" onClick={readSelected}>重新读取这一天</button>}
          </p>}
      {broad.length > 0 && <section>
        <h3>日期范围意向</h3>
        {broad.map(item => <div key={item.id} className="cal-row">
          <span>{item.title} · {rangeLabel(item.date_start, item.date_end)}
            {item.duration_minutes ? ` · 计划 ${item.duration_minutes} 分钟` : ''}</span>
          <button type="button" onClick={() => edit({action:'entry', entry: item})}>编辑</button>
        </div>)}
      </section>}
      <ScheduleList data={data} edit={edit} />
      {data.rules.length > 0 && <section>
        <h3>每周规则</h3>
        {data.rules.map(rule => <div className="cal-row" key={rule.id}>
          <span>{rule.title} · {WEEKDAYS[rule.weekday ?? 0]} {clock(rule.start_minute)}–{clock(rule.end_minute)}</span>
          <div className="cal-actions">
            <button type="button" onClick={() => edit({action: 'entry', entry:rule})}>编辑规则</button>
            {data.skipped[rule.id]?.map(day => <button key={day} type="button" disabled={busy}
              onClick={() => void exception(rule, day, 'restore')}>恢复 {day}</button>)}
          </div>
        </div>)}
      </section>}
    </>;
  }
  return <details className="life-full-schedule" ref={disclosure} onToggle={e => setOpen(e.currentTarget.open)}>
    <summary>月历与固定日程</summary>
    {(open || task) && <div className="life-full-schedule__body life-calendar">
      {error && !task ? <p role="alert">{error} <button type="button" onClick={reload}>重试</button></p>
        : data && (!selectedMonth || selectedMonth === data.month.slice(0, 7)) ? calendar(data)
        : <p role="status">正在读取月历…</p>}
    </div>}
  </details>;
}
