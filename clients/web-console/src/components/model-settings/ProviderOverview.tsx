import type { ProviderDraftInput, ProviderView } from '../../types';
import { ArrowLeftIcon, ChevronIcon, PlusIcon, RefreshIcon } from '../Icons';
import { Glyph, matches } from './ModelPicker';
import { ProbeStatus, supportsProbe, type Probes } from './ProviderProbes';
import { providerUses, type Config } from './distribution';
import { capabilityLabel, catalogCapabilities, kindLabel } from './shared';

export type Pane = 'models' | 'connection' | 'usage';
export function ProviderMark({ value }: { value: ProviderDraftInput }) {
  const [cap] = catalogCapabilities(value);
  const icon = cap === 'asr' || cap === 'tts' ? 'sound' : cap === 'chat' ? value.kind === 'local' ? 'model' : 'layers' : 'cloud';
  return <span className="lx-mark" data-icon={icon}><Glyph name={icon} /></span>;
}

interface Props {
  config: Config;
  owner: boolean;
  probes: Probes;
  selected?: ProviderView;
  overview: boolean;
  canProbe: boolean;
  query: string;
  onSearch: (s: string) => void;
  open: (value: ProviderView, tab: Pane, model?: string) => void;
  showAll: () => void;
  add: () => void;
  refresh: () => void;
}

export function ProviderOverview({ config, probes, selected, overview, canProbe, query, onSearch,
  owner, open, showAll, add, refresh }: Props) {
  const actions = <>
    {owner && <>
      <button className="lx-btn" onClick={add}><PlusIcon />新增供应商</button>
      <button className="lx-link" disabled={!canProbe || probes.busy || !probes.eligible}
        onClick={() => void probes.batch()}><RefreshIcon />{probes.running ? '探测中…' : '全部探测'}</button>
      {!probes.eligible && !!config.providers.length && <small>{probes.skipped}</small>}
    </>}
    <button aria-label="重新读取供应商" title="重新读取" onClick={refresh}><RefreshIcon /></button>
  </>;

  if (!overview) return <aside className="lx-side pm-list" aria-label="供应商列表">
    <button className="lx-link" onClick={showAll}><ArrowLeftIcon />供应商总览</button>
    {config.providers.map(p => {
      const probe = probes.result(p.provider_id);
      const cap = catalogCapabilities(p).map(capabilityLabel).join('、');
      return <button key={p.provider_id} className="lx-chain" aria-pressed={selected === p}
        onClick={() => open(p, 'models')}>
        <ProviderMark value={p} />
        <span className="lx-grow"><b>{p.provider_id}</b>
          {probe !== undefined && (probe === null || !probe.ok) ? <ProbeStatus probe={probe} /> :
            <small>{p.enabled ? cap || kindLabel(p.kind) : '已停用'} · {p.models.length} 个模型</small>}
        </span>
        {selected === p && <ChevronIcon />}
      </button>;
    })}
    <div className="pm-side-actions">{actions}</div>
  </aside>;

  const items = config.providers.flatMap(p => {
    const id = p.provider_id;
    const protocol = kindLabel(p.kind);
    const model = p.models.find(m => matches(query, id, p.kind, protocol, m.model_id, m.note));
    if (!model && !matches(query, id, p.kind, protocol)) return [];
    const use = providerUses(config, id);
    const probe = probes.result(id);
    return <article className="pm-overview-row" key={id} data-provider={id}>
      <button className="pm-identity" onClick={() => open(p, 'connection')}>
        <ProviderMark value={p} /><span><b>{id}</b><small>{!p.enabled && '已停用 · '}{protocol}</small></span>
      </button>
      <button className="pm-name" onClick={() => open(p, 'models', query && model?.model_id)}>
        {model?.model_id || '暂无型号'}<small>{p.models.length} 个模型</small>
      </button>
      <button className="pm-name" onClick={() => open(p, 'usage')}>
        {use[0]?.label ?? '尚未分配'}{!!use.length && <small>{use.length} 项分配</small>}
      </button>
      {!p.enabled ? <small>已停用</small> : supportsProbe(p) ? <ProbeStatus probe={probe} /> : <small>仅支持型号测试</small>}
      <div className="lx-flex">
        {owner && supportsProbe(p) && <button className="lx-link" disabled={!p.enabled || !canProbe || probes.running || probe === null}
          onClick={() => void probes.run(id)}>探测</button>}
        <button className="lx-btn" onClick={() => open(p, 'connection')}>配置</button>
      </div>
    </article>;
  });
  return <section className="pm-overview">
    <div className="lx-between lx-wrap"><h2>供应商总览</h2><div className="lx-flex lx-wrap">{actions}</div></div>
    <label className="pm-search"><Glyph name="search" /><input type="search" placeholder="搜索名称、协议或型号"
      aria-label="搜索供应商" value={query} onChange={e => onSearch(e.target.value)} /></label>
    {items.length ? items : <p className="lx-empty">{query ? '没有匹配的供应商' : '尚未配置供应商'}</p>}
  </section>;
}
