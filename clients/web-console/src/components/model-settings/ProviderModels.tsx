import { useEffect, useRef, useState } from 'react';
import { outputCeiling } from './requestPolicy';
import type { ModelRequestPolicy, ProviderDraftInput, ProviderModel } from '../../types';
import { ChevronIcon, PlusIcon, RefreshIcon, SettingsIcon } from '../Icons';
import { Glyph, matches } from './ModelPicker';
import { ProbeStatus, supportsProbe, type Probes } from './ProviderProbes';
import { limitErrors, outputLimit, parseLimit, tokenLabel, type InputValues, type Limit } from './modelLimits';
import { BinaryChoice } from '../EditorControls';
import type { ProviderUse } from './distribution';

interface Props {
  draft: ProviderDraftInput;
  policy?: ModelRequestPolicy;
  chat: boolean;
  owner: boolean;
  dirty: boolean;
  probes: Probes;
  uses: ProviderUse[];
  selected: string;
  expand: (model: string) => void;
  inputs: Map<string, InputValues>;
  setInputs: (inputs: Map<string, InputValues>) => void;
  change: (models: ProviderModel[]) => void;
  showUsage: (model: string) => void;
  showCap: () => void;
}

export function ProviderModels({ draft, policy, chat, owner, dirty, probes, uses, selected, expand,
  inputs, setInputs, change, showUsage, showCap }: Props) {
  const [query, setQuery] = useState('');
  const [adding, setAdding] = useState<'manual' | 'catalog'>();
  const [manual, setManual] = useState('');
  const [filter, setFilter] = useState('');
  const [error, setError] = useState('');
  const expanded = useRef<HTMLDivElement>(null);
  const id = draft.provider_id;
  const models = draft.models ?? [];
  const cap = outputCeiling(draft, policy);
  const source = cap != null && cap === policy?.max_output_tokens ? '全局' : '供应商';
  const connection = probes.result(id);
  const ids = new Set(models.map(m => m.model_id));
  const visible = models.filter(m => matches(query, m.model_id, m.note));
  const options = [...new Set(connection?.ok ? connection.models : [])]
    .filter(m => !ids.has(m) && matches(filter, m));
  useEffect(() => {
    if (selected) expanded.current?.scrollIntoView({ block: 'nearest' });
  }, [selected]);

  function add(value: string) {
    const model_id = value.trim();
    if (!model_id || model_id.length > 200 || ids.has(model_id)) {
      setError(ids.has(model_id) ? '该型号已在清单中' : '请填写 1 至 200 个字符的模型 ID');
      return;
    }
    change([...models, { model_id, note: '', enabled: true }]);
    setManual('');
    setError('');
    setQuery('');
    if (adding === 'manual') {
      setAdding(undefined);
      expand(model_id);
    }
  }

  function row(model: ProviderModel) {
    const name = model.model_id;
    const open = selected === name;
    const assigned = uses.filter(u => u.model === name);
    const result = probes.result(id, name);
    const edit = (patch: Partial<ProviderModel>) => change(models.map(m => m === model ? { ...m, ...patch } : m));
    const toggle = () => expand(open ? '' : name);
    const errors = limitErrors(model);
    const output = outputLimit(model, cap, source);
    function field(key: Limit, label: string) {
      const context = key === 'context_window_tokens';
      const hint = context ? model[key] ? '自定义 · 输入和输出合计' : '自动 · 沿用原有上下文策略' : output.hint;
      const value = inputs.get(name)?.[key] ?? String(model[key] ?? '');
      const write = (raw: string) => {
        setInputs(new Map(inputs).set(name, { ...inputs.get(name), [key]: raw }));
        edit({ [key]: parseLimit(raw) });
      };
      return <div>
        <div className="lx-between">
          <span>{label}</span>
          {owner && <button className="lx-link" disabled={!value} onClick={() => write('')}>{context ? '用默认值' : '恢复继承'}</button>}
        </div>
        <label className="pm-number">
          <input value={value} inputMode="numeric" aria-label={label} readOnly={!owner} aria-invalid={!!errors[key]}
            placeholder={context ? '自动' : '继承供应商'} onChange={e => write(e.target.value)} />
          <small>tokens</small>
        </label>
        {errors[key] ? <small className="lx-warn" role="alert">{errors[key]}</small> : <small>{hint}</small>}
      </div>;
    }
    return <div key={name} className="pm-model" data-expanded={open} ref={open ? expanded : null}>
      <div className="lx-flex pm-model-row">
        <button className="lx-grow pm-name" aria-expanded={open} onClick={toggle}>
          <b>{name}</b>
          {chat && <small>上下文 {errors.context_window_tokens ? '需修改' : tokenLabel(model.context_window_tokens)}
            {'　'}输出 {errors.max_output_tokens ? '需修改' : output.label}{output.capped ? '（受限）' : ''}</small>}
          {!chat && model.note && <small>{model.note}</small>}
        </button>
        {owner ? <>
          <BinaryChoice label={'模型 ' + name} options={['停用', '启用']}
            value={model.enabled} onChange={enabled => edit({ enabled })} />
          <button className="lx-link" aria-label={'测试 ' + name}
            disabled={!draft.enabled || !model.enabled || dirty || probes.running || result === null}
            title={dirty ? '请先保存改动' : '将向已保存的型号发送测试请求，可能计费'}
            onClick={() => { if (window.confirm('向「' + name + '」发送测试请求，可能计费。继续吗？')) void probes.run(id, name); }}>
            测试
          </button>
        </> : <small>{model.enabled ? '已启用' : '已停用'}</small>}
        <button className="pm-gear" aria-label={'设置模型 ' + name} aria-expanded={open} onClick={toggle}><SettingsIcon /></button>
      </div>
      {result !== undefined && !dirty && <ProbeStatus probe={result} model />}
      {!model.enabled && !!assigned.length && <small className="lx-warn">已停用 · 保留 {assigned.length} 项分配，请检查可用性</small>}
      {!open && Object.keys(errors).length > 0 && <small className="lx-warn">请展开并修正模型参数</small>}
      {open && <div className="pm-model-edit">
        {chat && <div className="pm-fields">{field('context_window_tokens', '上下文窗口')}{field('max_output_tokens', '单次输出上限')}</div>}
        {chat && model.note && <small>{model.note}</small>}
        <div className="lx-between lx-wrap pm-remove">
          {assigned.length ? <button className="lx-link" onClick={() => showUsage(name)}>{assigned.length} 项分配<ChevronIcon /></button>
            : <small>尚未分配</small>}
          {owner && <button disabled={!!assigned.length} className="pm-danger" onClick={() => {
            change(models.filter(m => m !== model));
            const next = new Map(inputs);
            next.delete(name);
            setInputs(next);
            expand('');
          }}>移出清单</button>}
        </div>
        {owner && !!assigned.length && <small>移出前请先更换或解除分配。</small>}
      </div>}
    </div>;
  }

  return <>
    <div className="lx-flex lx-wrap pm-tools">
      <label className="pm-search lx-grow"><Glyph name="search" />
        <input aria-label="搜索模型" type="search" placeholder="搜索模型" value={query} onChange={e => setQuery(e.target.value)} />
      </label>
      {owner && supportsProbe(draft) && <button className="lx-btn" disabled={dirty || !draft.enabled || probes.running || connection === null}
        title={dirty ? '请先保存改动' : '从已保存的连接获取型号'} onClick={() => {
          setFilter(''); setAdding('catalog'); setError(''); void probes.run(id);
        }}><RefreshIcon />获取模型</button>}
      {owner && <button className="lx-btn" onClick={() => { setAdding('manual'); setError(''); }}><PlusIcon />自定义模型</button>}
    </div>
    {adding && <section className="pm-add">
      <div className="lx-between"><h3>{adding === 'manual' ? '添加模型' : '可添加的模型'}</h3>
        <button onClick={() => setAdding(undefined)}>收起</button></div>
      {adding === 'manual' ? <form className="lx-flex" onSubmit={e => { e.preventDefault(); add(manual); }}>
        <input className="lx-input lx-grow" autoFocus aria-label="手动输入模型 ID" value={manual}
          placeholder="模型 ID" onChange={e => { setManual(e.target.value); setError(''); }} />
        <button type="submit" className="lx-btn">添加</button>
      </form> : !connection?.ok ? <ProbeStatus probe={connection} /> : <>
        <input type="search" className="lx-input" placeholder="筛选待添加型号" aria-label="筛选待添加型号"
          value={filter} onChange={e => setFilter(e.target.value)} />
        <div className="pm-catalog">
          {options.map(name => <button className="lx-between" key={name} onClick={() => add(name)}>
            {name}<PlusIcon /></button>)}
          {!options.length && <p>没有可添加的型号，可手动输入模型 ID。</p>}
        </div>
      </>}
      {error && <small className="lx-warn" role="alert">{error}</small>}
    </section>}
    <div className="lx-between lx-wrap pm-summary">
      <small>已配置的模型　{models.filter(m => m.enabled).length} / {models.length} 已启用</small>
      {chat && <button className="lx-link" onClick={showCap}>{source}输出上限 {cap && cap > 0 ? tokenLabel(cap) : '不限'}<ChevronIcon /></button>}
    </div>
    {visible.map(row)}
    {!visible.length && <p className="lx-empty">{query ? '没有匹配的模型' : '尚未添加模型'}</p>}
  </>;
}
