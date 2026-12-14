import { useEffect, useId, useRef, useState } from 'react';
import { CheckIcon, ChevronIcon, CloseIcon, PlusIcon } from '../Icons';

const paths = {
  search: 'M21 21l-5-5 M18 10.5a7.5 7.5 0 1 1-15 0 7.5 7.5 0 0 1 15 0',
  model: 'M12 2 3 7v10l9 5 9-5V7L12 2Zm-9 5 9 5 9-5M12 12v10',
  cloud: 'M6 18a4.5 4.5 0 0 1-.5-9 6.5 6.5 0 0 1 12.7 1A4 4 0 0 1 18 18H6Z',
  local: 'M3 13h18v6H3zM3 13 6 5h12l3 8M6 16h1m3 0h1',
  link: 'M10 13a5 5 0 0 0 7.5.5l3-3a5 5 0 0 0-7-7l-2 2M14 11a5 5 0 0 0-7.5-.5l-3 3a5 5 0 0 0 7 7l2-2',
  layers: 'm12 3 10 5-10 5L2 8l10-5ZM2 12l10 5 10-5M2 16l10 5 10-5',
  stats: 'M5 20v-6M12 20V4M19 20V9',
  sound: 'M3 10v4M8 6v12M12 3v18M16 7v10M21 10v4',
  action: 'm16 8-2.5 5.5L8 16l2.5-5.5L16 8ZM22 12a10 10 0 1 1-20 0 10 10 0 0 1 20 0',
  book: 'M12 6Q9 3 3 5v14q6-2 9 1 3-3 9-1V5q-6-2-9 1v14',
  none: 'M5 12h14',
};
type SymbolName = keyof typeof paths;
export function Glyph({ name }: { name: SymbolName }) {
  return <svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor"
    strokeWidth="1.65" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
    <path d={paths[name]} />
  </svg>;
}

export interface PickerItem {
  id: string;
  label: string;
  brand?: string;
  icon?: SymbolName;
  disabled?: boolean;
  special?: boolean;
}

export function matches(query: string, ...text: string[]) {
  const combined = text.join(' ').toLowerCase();
  return query.trim().toLowerCase().split(/\s+/).every((term) => combined.includes(term));
}

function Row({ item }: { item: PickerItem }) {
  return <>
    <span className="lx-opt-symbol" data-tone={item.special ? 'mode' : item.icon}>
      <Glyph name={item.icon ?? 'model'} />
    </span>
    <span className="lx-label" title={item.label}>{item.label}</span>
    <span className="lx-brand" title={item.brand}>{item.brand}{item.disabled && ' · 不可用'}</span>
  </>;
}

interface PickerProps {
  label: string;
  items: PickerItem[];
  value: string;
  onSelect: (id: string) => void;
  onConnect?: () => void;
  placeholder?: string;
  search?: string;
}

export function ModelPicker({ label, items, value, onSelect, onConnect,
  placeholder = '选择模型', search = '搜索模型或供应商' }: PickerProps) {
  const id = useId();
  const root = useRef<HTMLDivElement>(null);
  const trigger = useRef<HTMLButtonElement>(null);
  const input = useRef<HTMLInputElement>(null);
  const [open, setOpen] = useState(false);
  const [query, setQuery] = useState('');
  const [cursor, setCursor] = useState('');
  const [received, setReceived] = useState(false);
  const selected = items.find(item => item.id === value);
  const visible = items.filter(item => matches(query, item.label, item.brand ?? ''));
  const enabled = visible.filter(item => !item.disabled);
  const active = visible.findIndex(item => item.id === cursor);
  const optionId = (index: number) => `${id}-option-${index}`;

  function close(restore = false) {
    setOpen(false);
    setQuery('');
    setCursor('');
    if (restore) requestAnimationFrame(() => trigger.current?.focus({ preventScroll: true }));
  }
  function choose(item: PickerItem) {
    if (item.disabled) return;
    onSelect(item.id);
    setReceived(true);
    close(true);
  }
  useEffect(() => {
    if (!open) return;
    input.current?.focus({ preventScroll: true });
    const away = (e: Event) => {
      if (e.target instanceof Node && !root.current?.contains(e.target)) close();
    };
    document.addEventListener('pointerdown', away);
    document.addEventListener('focusin', away);
    return () => {
      document.removeEventListener('pointerdown', away);
      document.removeEventListener('focusin', away);
    };
  }, [open]);
  useEffect(() => {
    if (open) {
      const row = active < 0 ? root.current?.querySelector('[aria-selected="true"]')
        : document.getElementById(optionId(active));
      if (row instanceof HTMLElement && row.parentElement) {
        const list = row.parentElement;
        const diff = row.getBoundingClientRect().top - list.getBoundingClientRect().top;
        if (diff < 0) list.scrollTop += diff;
        else if (diff + row.offsetHeight > list.clientHeight) list.scrollTop += diff + row.offsetHeight - list.clientHeight;
      }
    }
  }, [open, active]);
  return <div ref={root} className="lx-chooser" onKeyDown={event => {
    if (event.nativeEvent.isComposing) return;
    if (open && event.key === 'Escape') {
      event.preventDefault();
      event.stopPropagation();
      close(true);
    }
    if (event.target !== input.current) return;
    if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
      event.preventDefault();
      const direction = event.key === 'ArrowDown' ? 1 : -1;
      const index = enabled.findIndex(item => item.id === cursor);
      const next = index < 0 ? (direction === 1 ? 0 : enabled.length - 1)
        : (index + direction + enabled.length) % enabled.length;
      setCursor(enabled[next]?.id ?? '');
    } else if (event.key === 'Enter') {
      event.preventDefault();
      const target = visible[active] ?? enabled[0];
      if (target) choose(target);
    }
  }}>
    <span className="lx-caption">{label}</span>
    {!open ? <button type="button" ref={trigger} aria-haspopup="listbox" aria-expanded="false"
      className={`lx-select-key${received ? ' lx-received' : ''}`}
      aria-label={`${label}，${selected ? [selected.label, selected.brand].filter(Boolean).join(' · ') : placeholder}`}
      onClick={() => { setOpen(true); setReceived(false); }}>
      {selected ? <Row item={selected} /> : <span className="lx-label lx-dim">{placeholder}</span>}
      <ChevronIcon className="lx-down" />
    </button> : <div className="lx-fly">
      <div className="lx-findbar"><Glyph name="search" />
        <input autoComplete="off" spellCheck={false} ref={input} placeholder={search} aria-label={search}
          value={query} role="combobox" aria-expanded="true" aria-autocomplete="list"
          aria-controls={id} aria-activedescendant={active >= 0 ? optionId(active) : undefined}
          onChange={e => { setQuery(e.target.value); setCursor(''); }} />
        {query && <button type="button" aria-label="清空搜索" onClick={() => {
          setQuery(''); setCursor(''); input.current?.focus();
        }}><CloseIcon /></button>}
        <button type="button" aria-label="收起选择" onClick={() => close(true)}><ChevronIcon className="lx-up" /></button>
      </div>
      <div className="lx-options" id={id} role="listbox" aria-label={label}>
        {visible.map((item, index) => <button type="button" key={item.id} id={optionId(index)}
          tabIndex={-1} role="option" aria-selected={item.id === value} disabled={item.disabled}
          data-special={item.special || undefined} data-cursor={item.id === cursor || undefined}
          data-separator={Boolean(visible[index - 1]?.special && !item.special) || undefined}
          className="lx-opt" onClick={() => choose(item)}>
          <Row item={item} />
          <span className="lx-check">{item.id === value && <CheckIcon />}</span>
        </button>)}
        {!visible.length && <div className="lx-empty" role="status">没有匹配的结果</div>}
      </div>
      {onConnect && <div className="lx-menu-add">
        <button type="button" onClick={() => { close(); onConnect(); }}><PlusIcon />接入模型</button>
      </div>}
    </div>}
  </div>;
}
