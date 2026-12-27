import { useEffect, useId, useState, type ReactNode } from 'react';
import { ChevronIcon } from './Icons';
import './editor-controls.css';

interface EditorSection<K> {
  key: K;
  label: string;
  icon: ReactNode;
  detail: string;
  badge?: ReactNode;
  pending?: boolean;
  error?: boolean;
}

/** 导航仅选择当前分区。草稿、作用对象和提交范围由页面持有。 */
export function SectionEditor<K extends string>({
  label, sections, current, onSelect, children,
}: {
  label: string;
  sections: readonly EditorSection<K>[];
  current: K;
  onSelect: (key: K) => void;
  children: ReactNode;
}) {
  const editorId = useId();
  return (
    <div className="section-editor">
      <div className="section-editor__layout">
        <div className="section-nav" role="group" aria-label={label}>
          {sections.map(({ key, label, icon, detail, badge, pending, error }) => (
            <button key={key} type="button" aria-pressed={current === key} aria-controls={editorId}
              data-pending={pending} data-error={error}
              aria-label={[label, detail, error ? '请检查输入' : pending && '有未保存修改'].filter(Boolean).join('，')}
              onClick={() => onSelect(key)}>
              {icon}
              <span>{label}{badge}<small>{error ? '请检查输入' : detail}</small></span>
              <ChevronIcon size={15} />
            </button>
          ))}
        </div>
        <div className="section-editor__content" id={editorId}>{children}</div>
      </div>
    </div>
  );
}

/** 首次进入才加载。切换到同一对象的其他分区时保留已打开的表单。 */
export function EditorPane({ active, children }: { active: boolean; children: ReactNode }) {
  const [visited, setVisited] = useState(active);
  useEffect(() => { if (active) setVisited(true); }, [active]);
  return active || visited ? <div className="editor-pane" hidden={!active}>{children}</div> : null;
}

interface ChoiceProps {
  options: readonly [off: string, on: string];
  value: boolean;
  onChange: (next: boolean) => void;
  disabled?: boolean;
}

type ChoiceName = { labelledBy: string; label?: never } | { label: string; labelledBy?: never };

/** 保存前的互斥选择，优先写明两个结果。原生单选提供方向键和焦点行为。 */
export function BinaryChoice({
  label, labelledBy, describedBy, id, testId, invalid, options, value, onChange, disabled,
}: ChoiceProps & ChoiceName & { describedBy?: string; id?: string; testId?: string; invalid?: boolean }) {
  const name = useId();
  return (
    <div className="binary-choice" id={id} role="radiogroup" data-testid={testId}
      aria-label={label} aria-labelledby={labelledBy} aria-describedby={describedBy} aria-invalid={invalid || undefined}>
      {options.map((text, index) => (
        <label key={index}>
          <input type="radio" name={name} disabled={disabled} checked={value === (index === 1)}
            onChange={() => onChange(index === 1)} />
          <span>{text}</span>
        </label>
      ))}
    </div>
  );
}

export function ChoiceRow({
  label, hint, error, ...props
}: ChoiceProps & { label: ReactNode; hint?: ReactNode; error?: string }) {
  const id = useId();
  return (
    <div className="choice-row">
      <div className="choice-row__copy">
        <span id={id}>{label}</span>
        {hint && <small id={id + '-hint'}>{hint}</small>}
        {error && <small id={id + '-error'} role="alert">{error}</small>}
      </div>
      <BinaryChoice {...props} labelledBy={id} invalid={!!error}
        describedBy={error ? id + '-error' : hint ? id + '-hint' : undefined} />
    </div>
  );
}

/** 点击整行即提交。调用方控制保存期间的禁用、出错恢复和回执。 */
export function SwitchRow({ label, hint, value, disabled, onChange, testId }: {
  label: string;
  hint?: ReactNode;
  value: boolean;
  disabled?: boolean;
  onChange: (next: boolean) => void;
  testId?: string;
}) {
  const hintId = useId();
  return (
    <label className="switch-row">
      <span>{label}{hint && <small id={hintId}>{hint}</small>}</span>
      <input type="checkbox" role="switch" aria-label={label} aria-describedby={hint ? hintId : undefined}
        checked={value} disabled={disabled} data-testid={testId} onChange={event => onChange(event.target.checked)} />
    </label>
  );
}
