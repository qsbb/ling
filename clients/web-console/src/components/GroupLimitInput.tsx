import type { GroupLimit } from '../types';
import './group-limit.css';

export function describeLimit(value: GroupLimit): string {
  if (value === 'unlimited') return '不限';
  if (typeof value === 'number') return `5 分钟内 ${value} 轮`;
  return `${value.minutes} 分钟内 ${value.turns} 轮`;
}

export function validLimit(value: GroupLimit | 'inherit') {
  return typeof value !== 'object' || (
    Number.isInteger(value.minutes) && value.minutes >= 1 && value.minutes <= 1440 &&
    Number.isInteger(value.turns) && value.turns >= 1 && value.turns <= 10000);
}

export function GroupLimitInput({ value, parent, id, disabled, onChange }: {
  value: GroupLimit | 'inherit'; parent?: string; id: string; disabled: boolean;
  onChange: (value: GroupLimit | 'inherit') => void;
}) {
  const current = typeof value === 'number' ? { minutes: 5, turns: value } : value;
  const custom = typeof current === 'object';
  return <div className="group-limit-input">
    <select id={id} disabled={disabled} value={custom ? 'custom' : current}
      onChange={event => onChange(event.target.value === 'inherit' ? 'inherit' :
        event.target.value === 'unlimited' ? 'unlimited' : { minutes: 0, turns: 0 })}>
      {parent && <option value="inherit">{parent}</option>}
      <option value="unlimited">不限</option>
      <option value="custom">自定义</option>
    </select>
    {custom && <div className="group-limit-input__fields">
      <label><input type="number" min={1} max={1440} required disabled={disabled}
        value={current.minutes || ''} onChange={event => onChange({ ...current, minutes: Number(event.target.value) })} />
        分钟内</label>
      <label><input type="number" min={1} max={10000} required disabled={disabled}
        value={current.turns || ''} onChange={event => onChange({ ...current, turns: Number(event.target.value) })} />
        轮</label>
    </div>}
    {typeof value === 'number' && <small>沿用旧版五分钟上限，可改时长、轮数或选择不限。</small>}
    {custom && !validLimit(current) && <small role="status">请填写 1–1440 分钟、1–10000 轮的整数。</small>}
  </div>;
}
