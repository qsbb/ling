import type { ArchiveWindow } from '../../types';

export function ArchiveWindowSelect({ windows, value, disabled, onChange, label = '接续到私聊',
  empty = '先保存记录，稍后再整理' }: {
  windows: ArchiveWindow[];
  value?: string | null;
  disabled?: boolean;
  onChange: (id: string) => void;
  label?: string;
  empty?: string;
}) {
  const titles = windows.map(item => (item.title || '未命名私聊') + ' · ' + item.channel);
  return (
    <label className="mem-field archive-window-field">
      <span>{label}</span>
      <select className="field__input" aria-label={label} disabled={disabled} value={value ?? ''}
        onChange={event => onChange(event.target.value)}>
        <option value="">{empty}</option>
        {windows.map((item, index) => (
          <option key={item.id} value={item.id}>
            {titles[index]!}{titles.indexOf(titles[index]!) === titles.lastIndexOf(titles[index]!) ? '' : ' · ' + item.id.slice(-6)}
          </option>
        ))}
      </select>
    </label>
  );
}
