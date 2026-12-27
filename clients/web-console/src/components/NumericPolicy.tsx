import { useId, type ReactNode } from 'react';
import type { LifePolicy, MemoryPolicy } from '../types';
import type { PolicyEditor, PolicyEditorProps } from './PolicyForm';
import './editor-controls.css';

interface NumericField {
  key: keyof LifePolicy | Exclude<keyof MemoryPolicy, 'gist_mode' | 'gist_processing'>;
  label: string;
  hint: string;
  min: number;
  max: number;
  step: 1 | 'any';
}

interface FieldGroup {
  title: string;
  fields: NumericField[];
}

function NumberRow({ field, form }: { field: NumericField; form: PolicyEditorProps }) {
  const id = useId();
  const { key, label, hint, min, max, step } = field;
  const error = form.issues.get(key);
  return (
    <div className="policy-number">
      <div>
        <label htmlFor={id}>{label}</label>
        <small id={id + '-hint'}>{hint}</small>
        {error && <small role="alert" id={id + '-error'}>{error}</small>}
      </div>
      <input id={id} type="number" inputMode={step === 1 ? 'numeric' : 'decimal'} required
        step={step} min={min} max={max} disabled={form.saving}
        value={String(form.values[key] ?? '')} aria-invalid={!!error}
        aria-describedby={error ? id + '-error' : id + '-hint'}
        onChange={event => form.edit(key, event.target.value === '' ? '' : Number(event.target.value))} />
    </div>
  );
}

/** 同一份范围和步长同时用于输入控件与发布校验。额外字段与数值一起撤销、发布。 */
export function numericPolicy(groups: FieldGroup[], extra?: {
  keys: readonly (keyof MemoryPolicy)[];
  Fields: (props: PolicyEditorProps) => ReactNode;
}): PolicyEditor {
  const fields = groups.flatMap(group => group.fields);
  return {
    keys: [...fields.map(field => field.key), ...(extra?.keys ?? [])],
    validate(values) {
      const issues = new Map<string, string>();
      for (const { key, min, max, step } of fields) {
        const n = values[key];
        if (typeof n !== 'number' || !Number.isFinite(n) || n < min || n > max || (step === 1 && !Number.isInteger(n))) {
          issues.set(key, `请输入 ${min} 到 ${max} 之间的${step === 1 ? '整数' : '数值'}。`);
        }
      }
      return issues;
    },
    Fields(form) {
      return (
        <>
          <div className="policy-numbers">
            {groups.map(group => (
              <section className="editor-panel" key={group.title} aria-label={group.title}>
                <h2>{group.title}</h2>
                {group.fields.map(field => <NumberRow key={field.key} field={field} form={form} />)}
              </section>
            ))}
            {extra && <extra.Fields {...form} />}
          </div>
          {form.actions}
        </>
      );
    },
  };
}
