import { useState } from 'react';
import type { CalendarAdjustment, CalendarEntry, CalendarSchedule, CalendarSlot } from '../life-calendar-types';
import {
  ADJUSTMENTS, WEEKDAYS, clock, firstMonday, slotLabel, uuid, weekday,
} from '../life/calendarModel';
import { formatInZone } from '../life/timelineModel';

export function CalendarTimes({ prefix = '', from = '09:00', to = '17:00', overnight = true }: {
  prefix?: string; from?: string; to?: string; overnight?: boolean;
}) {
  const [start, setStart] = useState(from);
  const [end, setEnd] = useState(to === '24:00' ? '00:00' : to);
  return <>
    <label>开始时刻<input name={prefix + 'start'} type="time" required value={start}
      onChange={event => setStart(event.target.value)} /></label>
    <label>结束时刻{start && end && (end === '00:00' || overnight && end < start) && '（次日）'}
      <input name={prefix + 'end'} type="time" required value={end}
        onChange={event => setEnd(event.target.value)} />
    </label>
  </>;
}

export function CalendarDates({ start, end, single, first = '起始日期', last = '结束日期', fixed, onStart }: {
  start: string; end?: string; single?: boolean; first?: string; last?: string; fixed?: boolean;
  onStart?: (value: string) => void;
}) {
  const [from, setFrom] = useState(start);
  const [to, setTo] = useState(end ?? '');
  return <>
    <label>{first}<input type="date" min="1970-01-01" max="9998-12-31" name="date_start"
      value={from} required readOnly={fixed} onChange={event => {
        const day = event.target.value;
        setFrom(day);
        if (day) onStart?.(day);
        if (to && to < day) setTo(day);
      }} /></label>
    {!single && <label>{last}<input type="date" min={from} max="9998-12-31" name="date_end"
      value={to} required onChange={event => setTo(event.target.value)} /></label>}
  </>;
}

function Weekdays({ prefix, initial }: {prefix: string; initial: number[]}) {
  const [customDays, setDays] = useState<number[]>();
  const days = customDays ?? initial;
  return <div className="cal-week" role="group" aria-label="重复星期">
    {WEEKDAYS.map((day, index) => <label key={day}>
      <input type="checkbox" name={prefix + 'days'} value={index} checked={days.includes(index)}
        onChange={event => setDays(event.target.checked ? [...days, index] : days.filter(d => d !== index))} />
      <span>{day}</span>
    </label>)}
    <button type="button" className="cal-text" onClick={() => setDays([0, 1, 2, 3, 4])}>周一至周五</button>
  </div>;
}

function Place({ prefix = '', value }: { prefix?: string; value?: string | null }) {
  return <label>地点<input name={prefix + 'location'} maxLength={120} defaultValue={value ?? ''} /></label>;
}

function Preparation({ prefix = '', value }: { prefix?: string; value?: number | null }) {
  return <label>提前准备（分钟）<input type="number" min="0" max="1440"
    name={prefix + 'preparation'} defaultValue={value ?? 0} /></label>;
}

type Mode = 'weekly' | 'term' | 'cycle' | 'term-cycle';

function SlotFields({ index, id, slot, cycling, teaching, day, remove }: {
  index: number; id: string; slot?: CalendarSlot; cycling: boolean; teaching: boolean; day: string; remove?: () => void;
}) {
  const prefix = id + '.';
  const [fixedWeek, setFixedWeek] = useState(cycling && !!slot?.weekdays.length);
  return <fieldset className="cal-slot">
    <legend>时段 {index + 1}</legend>
    <input type="hidden" name="slot" value={id} />
    {remove && <button type="button" className="cal-text cal-remove" onClick={remove}>移除时段 {index + 1}</button>}
    {cycling && <label className="cal-choice">
      <input type="checkbox" checked={fixedWeek} onChange={e => setFixedWeek(e.target.checked)} />
      这个时段按星期固定
    </label>}
    {cycling && !fixedWeek
      ? <label>周期内的第几天<input name={prefix + 'cycle'} defaultValue={slot?.cycle_days.join('，') ?? ''}
          placeholder="如 1，2" required /></label>
      : <Weekdays prefix={prefix} initial={slot?.weekdays.length ? slot.weekdays : [weekday(day)]} />}
    <div className="cal-fields">
      <label>时段名称<input name={prefix + 'title'} maxLength={120} placeholder="留空沿用安排名称"
        defaultValue={slot?.title} /></label>
      <CalendarTimes prefix={prefix} from={slot ? clock(slot.start_minute) : undefined}
        to={slot ? clock(slot.end_minute) : undefined} />
      {teaching && <>
        <label>开课规律<select name={prefix + 'parity'} defaultValue={slot?.parity || 'all'}>
          <option value="all">每周</option><option value="odd">单周</option><option value="even">双周</option>
        </select></label>
        <label>起始教学周<input name={prefix + 'from'} type="number" min="1" defaultValue={slot?.week_from ?? ''}
          placeholder="不限" /></label>
        <label>结束教学周<input name={prefix + 'to'} type="number" min="1" defaultValue={slot?.week_to ?? ''}
          placeholder="不限" /></label>
      </>}
    </div>
    <details open={!!(slot?.location || slot?.preparation_minutes)}>
      <summary>地点与准备时间</summary>
      <div className="cal-fields">
        <Place prefix={prefix} value={slot?.location} />
        <Preparation prefix={prefix} value={slot?.preparation_minutes} />
      </div>
    </details>
  </fieldset>;
}

export function ScheduleFields({ schedule, day, timezone }: {
  schedule?: CalendarSchedule; day: string; timezone: string;
}) {
  const [ids, setIds] = useState(() => schedule?.slots.map(slot => slot.id) ?? [uuid()]);
  const [mode, setMode] = useState<Mode>(schedule?.week_start
    ? schedule.cycle_start ? 'term-cycle' : 'term'
    : schedule?.cycle_start ? 'cycle' : 'weekly');
  const cycling = mode === 'cycle' || mode === 'term-cycle';
  const teaching = mode === 'term' || mode === 'term-cycle';
  const [first, setFirst] = useState(schedule?.date_start ?? day);
  const [week, setWeek] = useState(schedule?.week_start ?? '');
  const [cycle, setCycle] = useState(schedule?.cycle_start ?? '');
  const [zone, setZone] = useState(schedule?.timezone ?? timezone);
  return <>
    <div className="cal-fields">
      <label>常规安排名称<input name="title" required maxLength={120} defaultValue={schedule?.title}
        placeholder="如 书店兼职" /></label>
      <label>类别<select name="category" defaultValue={schedule?.category ?? 'other'}>
        <option value="other">一般安排</option><option value="work">工作班表</option><option value="school">学校课表</option>
      </select></label>
      <label>重复方式<select name="mode" value={mode} onChange={e => setMode(e.target.value as Mode)}>
        <option value="weekly">每周重复</option><option value="term">按教学周</option>
        <option value="cycle">按天轮班</option><option value="term-cycle">教学周内轮班</option>
      </select></label>
    </div>
    <div className="cal-fields">
      <CalendarDates start={first} end={schedule?.date_end} first="生效日期" last="最后一天（含）" onStart={setFirst} />
      {teaching && <label>第一教学周的周一<input type="date" name="week_start"
        value={week || firstMonday(first)} onChange={e => setWeek(e.target.value)} required /></label>}
      {cycling && <>
        <label>轮班第 1 天<input type="date" name="cycle_start"
          value={cycle || first} onChange={e => setCycle(e.target.value)} required /></label>
        <label>每轮天数<input type="number" name="cycle_length" min="1" required
          defaultValue={schedule?.cycle_length ?? ''} placeholder="上二休二填 4" /></label>
      </>}
    </div>
    <details open={!!schedule?.source}>
      <summary>依据与时区 · {zone}</summary>
      <div className="cal-fields">
        <label>安排依据<input name="source" maxLength={160} defaultValue={schedule?.source} placeholder="可选" /></label>
        <label>当地时区<input name="timezone" required readOnly={!!schedule} maxLength={64}
          value={zone} onChange={event => setZone(event.target.value)} /></label>
      </div>
    </details>
    {ids.map((id, index) => <SlotFields key={id} slot={schedule?.slots.find(slot => slot.id === id)}
      id={id} index={index} cycling={cycling} teaching={teaching} day={first}
      remove={ids.length > 1 ? () => setIds(ids.filter(key => key !== id)) : undefined} />)}
    <button type="button" className="cal-text" onClick={() => setIds([...ids, uuid()])}>＋ 添加时段</button>
  </>;
}

type Action = CalendarAdjustment['action'];

const GUIDANCE: Record<Action, string> = {
  holiday: '暂停这份安排里的常规时段。另加的考试、值班和独立约定仍保留。',
  leave: '仅扣除本人在这份安排中获准休假的时间，包括额外班次。',
  skip: '只撤下所选日期的安排，原来的规律不变。',
  override: '只修改勾选的内容，地点留空可清除原地点。',
  move: '从原日撤下所选时段，连同这次调动一起保存或撤销。',
  borrow: '借用原日期的常规时段和教学周。原日的假期和私人约定不会搬过来。',
  add: '即使当天放假，也会额外安排这一次。',
};

export function AdjustmentFields({ schedule, day, entry }: {
  schedule: CalendarSchedule; day: string; entry?: CalendarEntry;
}) {
  const [action, setAction] = useState<Action>(entry ? 'override' : 'holiday');
  const [transferMode, setTransferMode] = useState<'merge' | 'replace' | 'exchange'>('merge');
  const [partial, setPartial] = useState(false);
  const [selected, setSelected] = useState('');
  const [titleChange, setTitleChange] = useState(false);
  const [clockChange, setClockChange] = useState(false);
  const [placeChange, setPlaceChange] = useState(false);
  const [prepChange, setPrepChange] = useState(false);
  const date = entry?.occurrence_day ?? day;
  const ordinary = entry?.slot_id && (!entry.origin_day || entry.origin_day === date)
    && schedule.slots.some(s => s.id === entry.slot_id);
  const actions: Action[] = entry
    ? ordinary ? ['override', 'skip', 'move'] : ['override', 'skip']
    : ['holiday', 'leave', 'skip', 'move', 'borrow', 'add'];
  const transfer = action === 'move' || action === 'borrow';
  const span = action === 'holiday' || action === 'leave';
  const slot = schedule.slots.find(s => s.id === (entry?.slot_id ?? selected));
  const specific = action === 'override' || action === 'move' && !!slot;
  const addition = action === 'add';
  return <>
    <div className="cal-fields">
      <label>调整方式<select name="adjust" value={action} onChange={e => {
        setAction(e.target.value as Action);
        setSelected('');
        setTransferMode('merge');
        setClockChange(false);
        setPlaceChange(false);
        setPrepChange(false);
        setTitleChange(false);
      }}>
        {actions.map(key => <option value={key} key={key}>{ADJUSTMENTS[key]}</option>)}
      </select></label>
      {action !== 'leave' && <label>通知范围<select name="scope" defaultValue="organization">
        <option value="organization">单位或学校</option>
        <option value="region">地区通知</option>
        <option value="personal">个人</option>
      </select></label>}
    </div>
    <p className="cal-hint">{GUIDANCE[action]}</p>
    <div className="cal-fields" key={action}>
      <CalendarDates start={action === 'borrow' ? '' : date} end={date} fixed={!!entry}
        single={!span} first={span ? '起始日期' : transfer ? '原课表或班表日期' : '调整日期'} />
      {transfer && <label>目标日期<input name="target_day" type="date" required
        defaultValue={action === 'borrow' ? date : ''} /></label>}
      {!entry && !addition && <label>影响时段
        <select name="slot_id" value={selected} onChange={e => {
          setSelected(e.target.value);
          if (transferMode === 'exchange') setTransferMode('merge');
        }}>
          <option value="">整份安排</option>
          {schedule.slots.map(slot => <option value={slot.id} key={slot.id}>
            {slot.title} · {slotLabel(slot)}
          </option>)}
        </select>
      </label>}
      {entry && action === 'move' && <input type="hidden" name="slot_id" value={entry.slot_id ?? ''} />}
    </div>
    {transfer && <label className="cal-choice">
      <input type="checkbox" name="replace_target" checked={transferMode === 'replace'}
        onChange={e => setTransferMode(e.target.checked ? 'replace' : 'merge')} />
      替换目标日这份安排的常规时段
    </label>}
    {action === 'move' && !slot && <label className="cal-choice">
      <input type="checkbox" name="exchange" checked={transferMode === 'exchange'}
        onChange={e => setTransferMode(e.target.checked ? 'exchange' : 'merge')} />
      交换两天的常规安排
    </label>}
    {action === 'holiday' && !selected && (schedule.cycle_length || schedule.week_start) && <label className="cal-choice">
      <input type="checkbox" name="pause_cycle" />
      {schedule.week_start && schedule.cycle_length ? '假期内暂停教学周和轮班计数'
        : schedule.week_start ? '假期内暂停教学周计数' : '假期内暂停轮班计数'}
    </label>}
    {action === 'leave' && <label className="cal-choice">
      <input type="checkbox" checked={partial} onChange={e => setPartial(e.target.checked)} />只请部分时段（每天相同）
    </label>}
    {specific && <div className="cal-actions">
      <label className="cal-choice"><input type="checkbox" checked={titleChange}
        onChange={event => setTitleChange(event.target.checked)} />改名称</label>
      <label className="cal-choice"><input type="checkbox" checked={clockChange}
        onChange={event => setClockChange(event.target.checked)} />改时间</label>
      <label className="cal-choice"><input type="checkbox" checked={placeChange}
        onChange={event => setPlaceChange(event.target.checked)} />改地点</label>
      <label className="cal-choice"><input type="checkbox" checked={prepChange}
        onChange={event => setPrepChange(event.target.checked)} />改准备时长</label>
    </div>}
    {(addition || (action === 'leave' && partial) || specific) && <div className="cal-fields" key={'changes-' + action + (specific ? selected : '')}>
      {specific && titleChange && <label>本次名称<input name="title" required maxLength={120}
        defaultValue={entry?.title ?? slot?.title} /></label>}
      {addition && <label>临时安排名称<input name="title" required maxLength={120} /></label>}
      {(!specific || clockChange) && <CalendarTimes
        from={entry ? formatInZone(entry.start_at, schedule.timezone) : specific && slot ? clock(slot.start_minute) : action === 'leave' ? '13:00' : undefined}
        to={entry ? formatInZone(entry.end_at, schedule.timezone) : specific && slot ? clock(slot.end_minute) : undefined} />}
      {(addition || specific && placeChange) && <Place value={entry ? entry.location : slot?.location} />}
      {(addition || specific && prepChange) && <Preparation value={entry ? entry.preparation_minutes : slot?.preparation_minutes} />}
    </div>}
    <div className="cal-fields">
      <label>调整依据<input name="source" maxLength={160} placeholder={action === 'leave' ? '如 下午假已获批' : '如 春季校历'} required /></label>
      <label>通知编号（可选）<input name="notice_id" maxLength={120} /></label>
    </div>
  </>;
}
