import { useEffect, useRef, useState } from 'react';
import { api } from '../../api';
import { navigate, useLocationHref } from '../../route';
import type { ModelHealthResponse, ModelRef, ProfileUsage, SpeechChoice } from '../../types';
import {
  AlertIcon, ArrowLeftIcon, ChatIcon, CheckIcon, ChevronIcon, CloseIcon, LifeIcon,
  LiveIcon, PlusIcon, SettingsIcon, RefreshIcon, RelationshipsIcon, SlidersIcon,
} from '../Icons';
import { DistributionEditor, type Edit } from './DistributionEditor';
import { UsageDetails, UsageSummary } from './DailyUsage';
import { Glyph, matches } from './ModelPicker';
import { isDistribution } from './ModelSave';
import {
  activeFallback, backupOf, chains, describe, followsDefault, groupLabel, isMedia, own, roleName,
  routeOf, sceneKeys, scenes, source, sourceName, speech, textRoles, type Config,
} from './distribution';
import { fallbackWarning, providerEquals, roleMeta, toProviderDraft } from './shared';
import { VideoModeSection } from './VideoModeSection';
import { ProviderManager } from './ProviderManager';
import { RequestSettings } from './RequestSettings';
import { samePolicy } from './requestPolicy';
import { useModelGuard } from './useModelGuard';
import './distribution.css';
import './providerManagement.css';

type View = 'home' | 'detail' | 'usage' | 'routes' | Edit;
type Props = {
  config: Config;
  owner: boolean;
  onBack: () => void;
  onConfig: (config: Config) => void;
  usage: Awaited<ReturnType<typeof api.settingsUsage>>['usage'];
  profileUsage: ProfileUsage[] | null;
  daily: Awaited<ReturnType<typeof api.settingsUsage>> | null;
  onRefreshUsage: () => Promise<void>;
  health: ModelHealthResponse | null;
};

const symbols = [<LifeIcon />, <Glyph name="action" />, <ChatIcon />, <Glyph name="book" />, <Glyph name="sound" />];
const savedMessage = <span className="lx-ok" role="status"><CheckIcon />已保存</span>;

function ModelValue({ value }: { value: ModelRef | null }) {
  return value && <span className="lx-identity"><b>{value.model_id}</b><small>{value.provider_id}</small></span>;
}

function reviewConnections(config: Config, ref: ModelRef) {
  const provider = config.providers.find(p => p.provider_id === ref.provider_id);
  return !provider?.enabled || provider.models.some(m => m.model_id === ref.model_id && !m.enabled);
}

function Allocations({ config }: { config: Config }) {
  const [term, setTerm] = useState('');
  const rows = config.speech_endpoints.filter(e =>
    matches(term, e.label, scenes[e.scene], e.source === 'group' ? '自选' : sourceName(config, e), describe(e.effective)));
  return <>
    <input type="search" className="lx-input" aria-label="搜索平台或场景" placeholder="搜索平台、场景或模型"
      value={term} onChange={e => setTerm(e.target.value)} />
    {rows.map(e => <div key={e.key} className="lx-row">
      <div>{e.label}<small>{scenes[e.scene]} · {sourceName(config, e)}</small></div>
      {e.effective ? <ModelValue value={e.effective} /> : <small className="lx-warn">{e.reason || '未分配'}</small>}
    </div>)}
    {!rows.length && <div className="lx-empty">没有匹配的渠道</div>}
  </>;
}

export function ModelDistribution({ config, owner, onBack, onConfig, usage, profileUsage, daily, health, onRefreshUsage }: Props) {
  const [index, setIndex] = useState(2);
  const [view, setView] = useState<View>('home');
  const [session, setSession] = useState(0);
  const [dirty, setDirty] = useState(false);
  const [saving, setSaving] = useState(false);
  const [search, setSearch] = useState(false);
  const [query, setQuery] = useState('');
  const [saved, setSaved] = useState('');
  const [warning, setWarning] = useState('');
  const { pending, setPending, guard } = useModelGuard(dirty, saving);
  const tab = new URLSearchParams(useLocationHref().split('?')[1]).get('tab');
  const providers = tab === 'providers';
  const requests = tab === 'requests' && !!config.request_policy;
  const lastProvider = useRef<ModelRef | undefined>(undefined);
  const focusTarget = useRef('');
  const sheet = useRef<HTMLElement>(null);
  const route = config.model_routing;
  const defaultBackup = backupOf(route.default_model);
  const chain = chains[index]!;
  const known = (r: string) => config.known_profiles.includes(r);
  const followers = textRoles.filter(k => known(k) && followsDefault(config, k));
  const hasModel = Boolean(routeOf(config, speech)?.effective);
  const laneUsage = profileUsage?.filter(p => chain.roles.includes(p.profile));
  const edit = typeof view === 'object' ? view : null;
  const grouped = Boolean(route.groups.length || Object.keys(route.scenes).length);
  const live = config.speech_endpoints;
  const available = live.filter(e => e.available);
  const ungrouped = available.filter(e => e.source === 'speech');
  const paused = route.paused || own(config, speech)?.enabled === false;
  const broken = live.some(e => (!e.available && e.source === 'group') || (e.available && !e.effective && !paused));

  useEffect(() => {
    if (!saved) return;
    const timer = window.setTimeout(() => setSaved(''), 2100);
    return () => clearTimeout(timer);
  }, [saved]);

  useEffect(() => {
    if (pending) sheet.current?.querySelector('.lx-alert')?.scrollIntoView({ block: 'nearest' });
  }, [pending]);
  useEffect(() => {
    if (providers || requests) return;
    const target = focusTarget.current;
    if (target) {
      const node = document.querySelector<HTMLElement>('[data-allocation="' + CSS.escape(target) + '"]');
      node?.focus({ preventScroll: true });
      node?.scrollIntoView({ block: 'center' });
    }
    focusTarget.current = '';
    lastProvider.current = lastProvider.current && { ...lastProvider.current, model_id: '' };
  }, [providers, requests]);

  function settingsButton(ref: ModelRef | null | undefined, target: string) {
    if (!ref || !config.providers.some(p => p.provider_id === ref.provider_id)) return null;
    return <button className="lx-link pm-shortcut" aria-label={'管理 ' + describe(ref)} onClick={() => {
      lastProvider.current = ref;
      focusTarget.current = target;
      navigate('/settings/model?tab=providers');
    }}><SettingsIcon /><span>{ref.provider_id}</span></button>;
  }
  function jump(target: string) {
    focusTarget.current = target;
    const lane = chains.findIndex(c => c.roles.includes(target));
    show(target === 'default' ? 'home' : 'detail', lane < 0 ? 2 : lane);
    navigate('/settings/model');
  }
  function show(next: View, lane = index) {
    setPending(null);
    setWarning('');
    setIndex(lane);
    setView(next);
    setSession(n => n + 1);
    setDirty(false);
    if (next !== 'home') requestAnimationFrame(() => {
      const panel = sheet.current;
      if (panel && panel.getBoundingClientRect().top < 10) panel.scrollIntoView({ block: 'start' });
      panel?.focus({ preventScroll: true });
    });
  }
  function open(next: View, lane = index) {
    guard(() => show(next, lane));
  }
  async function refresh(secret = false) {
    const next = await api.settingsConfig();
    if (!isDistribution(next)) throw new Error('请重新读取配置');
    const sameConnections = config.providers.length === next.providers.length && config.providers.every(p => {
      const read = next.providers.find(n => n.provider_id === p.provider_id);
      return read && providerEquals(toProviderDraft(p), toProviderDraft(read));
    });
    if (secret && (!sameConnections || !samePolicy(config.request_policy, next.request_policy) || config.test_mode !== next.test_mode ||
      config.log_access_denials !== next.log_access_denials ||
      JSON.stringify([config.profiles, config.model_routing]) !== JSON.stringify([next.profiles, next.model_routing]))) {
      throw new Error('连接已更新，请重新读取配置');
    }
    onConfig(next);
  }
  function done(next: Config) {
    onConfig(next);
    const item = edit?.kind === 'role' ? edit.role : edit?.kind ?? '';
    setSaved(item);
    show(item === 'default' || item === 'advanced' || item === 'connections' ? 'home' : 'detail');
  }

  function issue(role: string) {
    const row = routeOf(config, role);
    const state = source(config, role);
    if (role === speech && broken && row?.effective) return '有分配需检查';
    if (state === '环境变量' || state === '已停用' || state === '已暂停') return '';
    if (row?.fell_back) return '原模型不可用，已回退到 ' + describe(row.effective);
    if (state === '待配置') return row?.reason || '请配置模型';
    const recent = row?.effective && health?.health[`${row.effective.provider_id}/${row.effective.model_id}`];
    if (recent?.open || recent?.consecutive_failures) return '最近请求失败';
    const fallback = activeFallback(config.profiles, role, row, defaultBackup);
    return fallbackWarning(role, fallback, row?.effective ?? null, config.providers, config.test_mode) || '';
  }
  function status(roles: string[]) {
    if (roles.some(issue)) return <span className="lx-attn"><AlertIcon />需处理</span>;
    if (roles.includes(speech) && grouped && !paused) return '分场景';
    if (roles.every(r => followsDefault(config, r))) return '默认';
    if (roles.some(r => source(config, r) === '单独指定')) return '单独指定';
    if (roles.some(r => source(config, r).startsWith('沿用'))) return '沿用原设置';
    return roles.length === 1 ? source(config, roles[0]!) : '';
  }

  function roleBlock(key: string) {
    const row = routeOf(config, key);
    const backup = key === speech && paused ? null : activeFallback(config.profiles, key, row, defaultBackup);
    const state = source(config, key);
    const problem = issue(key);
    const summary = key === 'dialogue.group' ? '决定是否参与群聊、接哪条消息' : roleMeta(key)?.hint;
    return <article key={key} className="lx-block" tabIndex={-1} data-allocation={key}>
      <div className="lx-between"><h3>{roleName(key)}</h3>
        {settingsButton(row?.effective ?? row?.requested ?? own(config, key), key)}</div>
      {key !== speech && !isMedia(key) && !key.startsWith('speech.') && <p>{summary}</p>}
      {key === 'reflection' && row?.enabled === false && <small>{row.reason}</small>}
      <button type="button" className="lx-pick" disabled={!owner} onClick={() => open({ kind: 'role', role: key })}
        aria-label={`设置${roleName(key)}，${state}，${describe(row?.effective)}`}>
        {saved === key ? savedMessage : <span className="lx-source">{state}</span>}
        {state !== '环境变量' && !((key === speech) && paused) && <ModelValue value={row?.effective ?? row?.requested ?? null} />}
        {owner && <ChevronIcon />}
      </button>
      {backup && <div className="lx-flex lx-wrap"><small>备用 · {describe(backup)}</small>{settingsButton(backup, key)}</div>}
      {problem && <div className="lx-warn">{problem}
        {owner && problem === '最近请求失败' && row?.effective && <button className="lx-link" onClick={() =>
          navigate('/logs?view=calls&' + new URLSearchParams({
            model_id: row.effective!.model_id, provider_id: row.effective!.provider_id,
          }))}>查看记录</button>}
      </div>}
      {isMedia(key) && !row?.effective && <small>未单独描述时，原件可能交给本次对话模型。</small>}
      {key === speech && <div className="lx-between lx-wrap lx-coverage">
        <small>{paused ? '所有场景已暂停，分配保持不变' : ungrouped.length === available.length
          ? '所有渠道都使用此模型' : `${ungrouped.length} 个渠道跟随说话模型`}</small>
        <button className="lx-link" onClick={() => open('routes')}><Glyph name="search" />查看分配</button>
      </div>}
      {key === 'dialogue.group' && <button className="lx-link" onClick={() => open('detail', 2)}>去设置说话模型 ↗</button>}
    </article>;
  }

  function allocation(name: string, caption: string, selection: SpeechChoice, next: Edit, bad = false) {
    const alt = backupOf(selection);
    return <button type="button" className="lx-scene" aria-disabled={!owner} key={JSON.stringify(next)}
      data-allocation={next.kind === 'group' ? next.scene ?? 'group-' + next.index : undefined}
      onClick={() => owner && open(next)} aria-label={`设置${name}的说话模型，${describe(selection)}`}>
      <span className="lx-mark">{name === scenes.message ? <ChatIcon /> : name === scenes.live ?
        <LiveIcon /> : name === scenes.realtime ? <Glyph name="sound" /> : <RelationshipsIcon />}</span>
      <span className="lx-grow">{name}<small>{caption}</small></span>
      <span className="lx-value"><ModelValue value={selection} />
        {alt && <small>备用 · {describe(alt)}</small>}
        {(bad || reviewConnections(config, selection) || (alt && reviewConnections(config, alt))) &&
          <small className="lx-warn">需检查连接</small>}
      </span>
      {owner && <ChevronIcon />}
    </button>;
  }

  function groups() {
    return <>
      <section className="lx-scenes">
        <div className="lx-between lx-wrap">
          <h3>按场景分配</h3>
          {saved === 'group' ? savedMessage : owner && !paused && (
            sceneKeys.some(k => !route.scenes[k]) || available.some(e => e.source !== 'group')) &&
            <button className="lx-link" onClick={() => open({ kind: 'group' })}><PlusIcon />添加分组</button>}
        </div>
        {sceneKeys.map(scene => {
          const selected = route.scenes[scene];
          const members = available.filter(e => e.scene === scene && e.source === 'scene');
          return selected && allocation(scenes[scene], members.length ? groupLabel(config, members.map(e => e.key))
            : '新接入的同类渠道', selected, { kind: 'group', scene });
        })}
        {route.groups.map((g, i) => allocation(groupLabel(config, g.endpoints), '自选渠道', g, { kind: 'group', index: i },
          g.endpoints.some(key => !available.some(e => e.key === key))))}
        {!grouped && <small>需要区分消息、实时交谈或直播时，可按场景或自选渠道设置。</small>}
      </section>
      <button type="button" className="lx-related" onClick={() => open('detail', 1)}>去「自主行为」设置群聊选话 ↗</button>
    </>;
  }

  const results = chains.map((lane, i) => {
    const keys = lane.roles.filter(known);
    const text = keys.flatMap(r => [roleName(r), r, describe(routeOf(config, r)?.effective), source(config, r)]);
    if (keys.includes(speech)) text.push(...live.map(e => [e.label, scenes[e.scene], describe(e.effective)].join(' ')));
    if (!keys.length || !matches(query, lane.title, lane.hint, ...text)) return null;
    return <button className="lx-chain" key={lane.title} aria-pressed={i === index && view !== 'usage'}
      onClick={() => open('detail', i)}>
      <span className="lx-mark">{symbols[i]}</span>
      <span className="lx-grow"><b>{lane.title}</b><small>{lane.hint}</small></span>
      <span className="lx-dim">{status(keys)}</span><ChevronIcon />
    </button>;
  });
  const details = view === 'routes' || view === 'usage';
  return <div className="page model-page">
    <div className="ms-routing" data-step={view === 'home' ? 'home' : 'detail'}>
      <header className="lx-between lx-top">
        <div className="lx-flex"><button type="button" title="返回系统" aria-label="返回系统" onClick={onBack}><ArrowLeftIcon /></button>
          <h1>模型与生成</h1></div>
        {!providers && !requests && <div className="lx-flex">
          {config.test_mode && <small>测试模式</small>}
          <button type="button" onClick={() => open('usage')}><Glyph name="stats" /> 今日用量</button>
          <button title="重新读取" aria-label="重新读取" disabled={saving} onClick={() => guard(async () => {
            show(view === 'usage' ? 'usage' : 'home');
            try { await Promise.all([refresh(), onRefreshUsage()]); } catch { setWarning('读取失败，当前仍显示上次的设置。'); }
          })}><RefreshIcon /></button>
        </div>}
      </header>
      <nav className="pm-tabs pm-main" aria-label="模型与生成">
        <button aria-pressed={!providers && !requests} onClick={() => (providers || requests) && navigate('/settings/model')}>
          <SlidersIcon />模型分配</button>
        <button aria-pressed={providers} onClick={() => {
          if (providers) return;
          navigate('/settings/model?tab=providers');
        }}>
          <Glyph name="local" />供应商管理<span>{config.providers.length}</span></button>
        {config.request_policy && <button className="rp-tab" aria-pressed={requests}
          onClick={() => !requests && navigate('/settings/model?tab=requests')}>
          <SettingsIcon />请求设置</button>}
      </nav>
      {requests && config.request_policy ? <RequestSettings config={config} policy={config.request_policy}
        owner={owner} daily={daily} onConfig={onConfig} refresh={refresh} refreshUsage={onRefreshUsage} /> :
        providers ? <ProviderManager config={config} owner={owner} refresh={refresh} onConfig={onConfig}
        startOverview={!lastProvider.current?.model_id}
        initial={lastProvider.current} remember={provider_id => { lastProvider.current = { provider_id, model_id: '' }; }}
        onJump={jump} /> : <>
      {!owner && <p className="lx-note">模型由所有者设置。你可以单独调整视频读取方式。</p>}
      {warning && <div className="lx-warn" role="alert">{warning}</div>}
      <section className="lx-shared" tabIndex={-1} data-allocation="default" aria-label="默认模型">
        <span className="lx-mark"><Glyph name="layers" /></span>
        <div><small>默认模型</small>
          {route.default_model ? <ModelValue value={route.default_model} /> : <b>尚未设置</b>}
          {route.default_model && reviewConnections(config, route.default_model) && <small className="lx-warn">连接或模型已停用</small>}
          {defaultBackup && <small className="lx-backup">备用 · {describe(defaultBackup)}
            {reviewConnections(config, defaultBackup) && <span className="lx-warn">（不可用）</span>}
          </small>}
        </div>
        <div className="lx-follow">
          <small>{followers.length ? `${followers.length} 项跟随` : '暂无跟随项'}</small>
          {followers.length ? <details><summary>查看跟随项</summary>{followers.map(roleName).join('、')}</details> : '现有职责保持原分配'}
        </div>
        {route.default_model && <div className="lx-flex lx-shared-tools">
          {settingsButton(route.default_model, 'default')}
          {owner && !defaultBackup && edit?.kind !== 'default' && <button className="lx-link"
            onClick={() => open({ kind: 'default', addBackup: true })}><PlusIcon />备用模型</button>}
        </div>}
        {saved === 'default' ? savedMessage : owner && <button className="lx-btn" aria-label={route.default_model ? '更换默认模型' : '设置默认模型'}
          onClick={() => open({ kind: 'default' })}><RefreshIcon />{route.default_model ? '更换模型' : '设置默认模型'}</button>}
      </section>
      <div className="lx-split">
        <aside className="lx-side" aria-label="按用途分配">
          <div className="lx-between lx-sidehead"><h2>按用途分配</h2>
            <button type="button" aria-expanded={search} onClick={() => { setQuery(''); setSearch(!search); }}>
              {search ? <><CloseIcon />收起</> : <><Glyph name="search" />查找</>}</button>
          </div>
          {search && <input className="lx-input" autoFocus type="search" value={query} placeholder="职责、渠道或模型"
            aria-label="搜索用途" onChange={e => setQuery(e.target.value)} />}
          {results.some(Boolean) ? results : <p className="lx-empty">没有匹配的职责或模型</p>}
          {owner && <div className="lx-flex lx-more">
            <button onClick={() => open({ kind: hasModel ? 'connections' : 'default' })}>
              {saved === 'connections' ? savedMessage : <><PlusIcon />快速接入</>}</button>
            <button onClick={() => open({ kind: 'advanced' })}>
              {saved === 'advanced' ? savedMessage : <><SlidersIcon />测试与日志</>}</button>
          </div>}
        </aside>
        <section className="lx-sheet" ref={sheet} tabIndex={-1} aria-label="分配详情">
          <button className="lx-mobile" onClick={() => open('home')}><ArrowLeftIcon />全部用途</button>
          {pending && <div className="lx-alert" role="alert">有未保存的选择
            <button onClick={() => setPending(null)}>继续编辑</button>
            <button onClick={() => { show('detail'); pending(); }}>放弃并切换</button>
          </div>}
          {edit ? <DistributionEditor key={session} config={config} edit={edit}
            onDirty={setDirty} saving={saving} setSaving={setSaving} onSecret={() => refresh(true)}
            saved={done} cancel={() => show(edit.kind === 'role' || edit.kind === 'group' ? 'detail' : 'home')} />
          : <>
            <div className="lx-between lx-head lx-wrap">
              <h2>{view === 'routes' ? '查看分配' : view === 'usage' ? '今日用量' : chain.title}</h2>
              {details ? <button aria-label="返回分工" onClick={() => show('detail')}><CloseIcon /></button> :
                !!laneUsage?.length && <span><UsageSummary rows={laneUsage} /></span>}
            </div>
            {view === 'routes' ? <Allocations config={config} /> :
              view === 'usage' ? <>
                {Object.keys(usage).length > 0 && <UsageSummary rows={Object.values(usage)} />}
                <UsageDetails usage={usage} profiles={profileUsage} />
                {owner && <button className="lx-link" onClick={() => navigate('/logs?view=calls')}>查看调用记录 ↗</button>}
                {owner && <button className="lx-link" onClick={() => navigate('/logs?view=performance')}>查看回复耗时 ↗</button>}
              </> : <>
                {chain.roles.filter(known).map(roleBlock)}
                {chain.roles.includes(speech) && known(speech) && groups()}
                {chain.roles.includes('perception.video') && <VideoModeSection />}
              </>}
          </>}
        </section>
      </div>
      </>}
    </div>
  </div>;
}
