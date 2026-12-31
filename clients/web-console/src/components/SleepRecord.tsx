import { type Ref, useImperativeHandle, useRef, useState } from 'react';
import { eventTime } from '../life/restModel';
import { formatInZone, safeTimeZone } from '../life/timelineModel';

type Stage = 'W' | 'N1' | 'N2' | 'N3' | 'REM' | 'S' | '?';
type WakeReason = 'owner' | 'call' | 'gentle' | 'immediate';
export interface SleepSession {
  id: string;
  kind: 'main' | 'nap' | 'doze' | 'catch_up';
  day: string;
  recap_day?: string;
  started_at: string;
  ended_at: string | null;
  through: string;
  summary: string;
  feeling: string | null;
  sleep_seconds: number;
  awake_seconds: number;
  awakenings: number;
  longest_seconds: number;
  interrupted: boolean;
  wake_reason?: WakeReason | null;
  stages: { stage: Stage; started_at: string; ended_at: string; wake_reason?: WakeReason | null }[];
}

const kinds = { main: '主睡', nap: '小睡', doze: '打盹', catch_up: '补觉' };
const wake = { owner: '手动唤醒', call: '来电叫醒', gentle: '轻声叫醒', immediate: '即时响应唤醒' };
const stageNames = { W: '清醒', REM: 'REM', N1: '浅睡 N1', N2: '浅睡 N2', N3: '深睡', S: '已睡，未分期', '?': '记录缺失' };
const rows = ['清醒', 'REM', '浅睡', '深睡'];
const track: Record<Stage, number> = { W: 0, REM: 1, N1: 2, N2: 2, N3: 3, S: -1, '?': -1 };

export function primarySleep(sessions: SleepSession[]) {
  return sessions.find(item => item.kind === 'main') ?? sessions[0];
}

function duration(seconds: number) {
  const h = Math.floor(seconds / 3600);
  const m = Math.floor(seconds / 60) % 60;
  const s = Math.floor(seconds % 60);
  return [h && h + ' 小时', m && m + ' 分', s && s + ' 秒'].filter(Boolean).join(' ') || '0 秒';
}

function SleepChart({ session, zone }: { session: SleepSession; zone: string }) {
  const start = Date.parse(session.started_at);
  const end = Date.parse(session.through);
  const span = end - start;
  if (!(span > 0) || !session.stages.length) return <p>暂时没有分期记录。</p>;

  const clock = new Intl.DateTimeFormat('zh-CN', {
    timeZone: zone, hour: '2-digit', minute: '2-digit', hourCycle: 'h23',
    ...(span < 60_000 && { second: '2-digit' }),
  });
  const parts = session.stages.map(({ stage, started_at, ended_at, wake_reason }, index) => {
    const from = Date.parse(started_at);
    const to = Date.parse(ended_at);
    const next = session.stages[index + 1];
    const resumed = stage === 'W' && next && !['W', '?'].includes(next.stage) && Date.parse(next.started_at) === to;
    const cause = stage === 'W' && wake_reason && wake[wake_reason];
    const label = stageNames[stage] + (cause ? '（' + cause + '）' : '') + (resumed ? '，随后又睡着' : '');
    return { stage, from, to, label, time: clock.format(from) + '–' + clock.format(to) };
  });
  const totals = (stage: Stage) => parts.reduce((sum, p) => sum + (p.stage === stage ? p.to - p.from : 0), 0) / 1000;
  const unstaged = totals('S');
  const missing = totals('?');
  const staged = parts.some(p => p.stage !== 'W' && track[p.stage] !== -1);

  return (
    <figure className="sleep-chart">
      <figcaption>{staged ? '模拟睡眠分期' : '模拟睡眠记录'} · {zone}</figcaption>
      {staged && <div className="sleep-chart__grid" aria-hidden="true">
        <div className="sleep-chart__labels">{rows.map(name => <span key={name}>{name}</span>)}</div>
        <div className="sleep-chart__tracks">
          {parts.map(p => (
            <i key={p.from} data-stage={p.stage} title={p.time + ' ' + p.label} style={{
              left: (p.from - start) / span * 100 + '%', width: (p.to - p.from) / span * 100 + '%',
              ...(track[p.stage] >= 0 && { top: (track[p.stage] + 0.5) * 25 + '%' }),
            }} />
          ))}
        </div>
        <div className="sleep-chart__times">{[start, start + span / 2, end].map(time =>
          <span key={time}>{clock.format(time)}</span>)}</div>
      </div>}
      <div className="sleep-chart__totals">
        {staged && <>
          <span>浅睡 {duration(totals('N1') + totals('N2'))}</span>
          <span>深睡 {duration(totals('N3'))}</span>
          <span>REM {duration(totals('REM'))}</span>
        </>}
        {unstaged > 0 && <span><i data-stage="S" />已睡，未分期 {duration(unstaged)}</span>}
        {missing > 0 && <span><i data-stage="?" />记录缺失 {duration(missing)}</span>}
      </div>
      <details>
        <summary>逐段查看{staged ? '（含 N1、N2）' : ''}</summary>
        <ol>{parts.map(p => <li key={p.from}><span>{p.time}</span><span>{p.label}</span>
          <span>{duration((p.to - p.from) / 1000)}</span></li>)}</ol>
      </details>
    </figure>
  );
}

export function SleepRecord({ sessions, zone, ref, asleep }: {
  sessions: SleepSession[]; zone?: string; ref?: Ref<(id: string) => void>; asleep: boolean;
}) {
  const [selected, select] = useState<string>();
  const [expanded, expand] = useState(false);
  const details = useRef<HTMLDetailsElement>(null);
  useImperativeHandle(ref, () => id => {
    select(id);
    const panel = details.current;
    if (!panel) return;
    const body = panel.parentElement?.closest('details');
    if (body) body.open = true;
    panel.open = true;
    panel.querySelector('summary')?.focus({ preventScroll: true });
    panel.parentElement?.scrollIntoView({ block: 'start' });
  }, []);

  const dates = [...new Set(sessions.map(item => item.day))];
  const choice = sessions.find(item => item.id === selected);
  const day = choice?.day ?? dates[0];
  const today = sessions.filter(item => item.day === day);
  const current = choice ?? primarySleep(today);
  if (!current) return null;
  const tz = safeTimeZone(zone ?? Intl.DateTimeFormat().resolvedOptions().timeZone);
  const short = Date.parse(current.through) - Date.parse(current.started_at) < 60_000;
  const at = (iso: string) => eventTime(iso, tz, current.day) +
    (short ? ':' + String(new Date(iso).getUTCSeconds()).padStart(2, '0') : '');
  const end = current.ended_at;
  const incomplete = today.some(item => item.stages.some(part => part.stage === '?'));
  return (
    <section aria-label="睡眠记录" className="sleep-record">
      <div className="sleep-record__heading">
        <h3>睡眠</h3>
        {dates.length > 1 ?
          <label>日期 <select aria-label="睡眠日期" value={day}
            onChange={e => select(primarySleep(sessions.filter(item => item.day === e.target.value))?.id)}>
            {dates.map(date => <option key={date}>{date}</option>)}
          </select></label> : <time dateTime={day}>{day}</time>}
        {today.length > 1 ?
          <label>时段 <select aria-label="睡眠时段" value={current.id} onChange={e => select(e.target.value)}>
            {today.map(item => <option key={item.id} value={item.id}>{kinds[item.kind]} · {formatInZone(item.started_at, tz)}</option>)}
          </select></label> : <span>{kinds[current.kind]}</span>}
      </div>
      <p>{end || asleep ? current.summary : '有入睡记录，后来是否醒来还不清楚。'}</p>
      {end && current.feeling && <p className="sleep-record__feeling">醒后自述 · {current.feeling}</p>}
      <details ref={details} onToggle={e => expand(e.currentTarget.open)}>
        <summary>查看睡眠经过</summary>
        {expanded && <>
          {incomplete && <p>这一天有一段记录缺失，睡眠时长和醒来的次数只统计已确认的部分。</p>}
          <div className="sleep-record__facts">
            <span>{at(current.started_at)}{end ? '–' + at(end) : ' 起，记录到 ' + at(current.through)}</span>
            <span>睡了 {duration(current.sleep_seconds)}</span>
            <span>中途醒来 {current.awakenings} 次</span>
            {current.awake_seconds > 0 && <span>清醒 {duration(current.awake_seconds)}</span>}
            <span>最长连续睡眠 {duration(current.longest_seconds)}</span>
            {current.interrupted && <span>{current.wake_reason ? wake[current.wake_reason] : '睡眠中断'}</span>}
            {today.length > 1 && <span>这一天共睡 {duration(today.reduce((sum, item) => sum + item.sleep_seconds, 0))}</span>}
          </div>
          <SleepChart key={current.id} session={current} zone={tz} />
        </>}
      </details>
    </section>
  );
}
