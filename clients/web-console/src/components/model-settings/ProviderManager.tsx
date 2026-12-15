import { useEffect, useLayoutEffect, useRef, useState } from 'react';
import type { ModelRef, ProviderDraftInput, ProviderView, SecretStatus } from '../../types';
import { ArrowLeftIcon, ChevronIcon } from '../Icons';
import { ModelSave } from './ModelSave';
import { ProviderFields, ProviderLimits, ProviderSecret, protocolOptions } from './ProviderDrawer';
import { ProviderModels } from './ProviderModels';
import { ProviderMark, ProviderOverview, type Pane } from './ProviderOverview';
import { ProbeStatus, supportsProbe, useProviderProbes } from './ProviderProbes';
import { providerUses, type Config } from './distribution';
import { limitErrors, providerChanges, type InputValues } from './modelLimits';
import { catalogCapabilities, kindLabel, MsSwitch, providerEquals, providerShapeIssues, targetChanged, toProviderDraft } from './shared';
import { useModelGuard } from './useModelGuard';

interface Props {
  config: Config;
  owner: boolean;
  initial?: ModelRef;
  startOverview: boolean;
  remember: (id: string) => void;
  refresh: (secret?: boolean) => Promise<void>;
  onConfig: (next: Config) => void;
  onJump: (target: string) => void;
}

const blank = (config: Config): ProviderDraftInput => ({
  provider_id: '', kind: protocolOptions(config.known_kinds)[0]?.value ?? '', enabled: true, base_url: null,
  models: [], timeout_seconds: 60, max_output_tokens: 200000, daily_token_limit: 200000,
});

export function ProviderManager({ config, owner, initial, startOverview, remember, refresh, onConfig, onJump }: Props) {
  const first = config.providers.find(p => p.provider_id === initial?.provider_id) ?? config.providers[0];
  const [id, setId] = useState(first?.provider_id ?? '');
  const [newProvider, setNewProvider] = useState(owner && !first);
  const [detail, setDetail] = useState(!!initial?.model_id);
  const [all, setAll] = useState(startOverview);
  const [narrow, setNarrow] = useState(false);
  const [search, setSearch] = useState('');
  const [tab, setTab] = useState<Pane>('models');
  const [selected, setSelected] = useState(initial?.model_id ?? '');
  const [inputs, setInputs] = useState(new Map<string, InputValues>());
  const [edits, setEdits] = useState<ProviderDraftInput>();
  const [preview, setPreview] = useState(false);
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState('');
  const [secret, setSecret] = useState<SecretStatus>();
  const [secretError, setSecretError] = useState(false);
  const container = useRef<HTMLDivElement>(null);
  const panel = useRef<HTMLElement>(null);
  const previous = useRef<{ top: number; id: string; button: number } | undefined>(undefined);
  const [jump, setJump] = useState('');
  const probes = useProviderProbes(config.providers);
  const saved = newProvider ? undefined : config.providers.find(p => p.provider_id === id);
  const overview = !newProvider && (!saved || all || (narrow && !detail));
  const draft = edits ?? (saved ? toProviderDraft(saved) : blank(config));
  const dirty = !!edits && (!saved || !providerEquals(draft, toProviderDraft(saved)));
  const { guard, pending, setPending } = useModelGuard(dirty, busy);
  const uses = saved ? providerUses(config, id) : [];
  const chat = catalogCapabilities(draft).includes('chat');
  const models = draft.models ?? [];
  const pane = newProvider ? 'connection' : tab;
  const changedTarget = !!saved && targetChanged(draft, saved);
  const issues = providerShapeIssues(draft).map(i => i.message);
  if (newProvider) {
    if (!draft.provider_id.trim() || draft.provider_id.trim().length > 64) issues.push('名称需填写 1 至 64 个字符');
    if (config.providers.some(p => p.provider_id === draft.provider_id.trim())) issues.push('供应商名称已存在');
  }
  if (draft.timeout_seconds < 1 || draft.timeout_seconds > 600) issues.push('超时范围为 1 到 600 秒');
  if ([draft.max_output_tokens, draft.daily_token_limit].some(v => v != null && v !== -1 && (!Number.isSafeInteger(v) || v <= 0)))
    issues.push('额度请填写正整数或 -1');
  const invalid = models.find(m => Object.keys(limitErrors(m)).length);
  const changes = preview && providerChanges(draft, saved, uses, chat);
  const prepared = { ...draft, provider_id: draft.provider_id.trim(), base_url: draft.base_url?.trim() || null };

  useLayoutEffect(() => {
    const element = container.current!;
    const resize = () => setNarrow(element.clientWidth <= 740);
    resize();
    const obs = new ResizeObserver(resize);
    obs.observe(element);
    return () => obs.disconnect();
  }, []);
  useEffect(() => {
    if (pending) container.current?.querySelector<HTMLElement>('.lx-alert button')?.focus();
  }, [pending]);
  useEffect(() => {
    if (preview) panel.current?.querySelector<HTMLElement>('.pm-review')?.focus();
  }, [preview]);

  useEffect(() => {
    if (jump && !dirty) onJump(jump);
  }, [jump, dirty, onJump]);

  function reset() {
    setEdits(undefined);
    setInputs(new Map());
    setPreview(false);
    setPending(null);
    setNotice(secret ? '密钥已单独更新，仍然有效。' : '');
  }
  function open(next?: ProviderView, page: Pane = 'models', model = '') {
    if (next && next === saved && !overview) { if (!preview && !busy) setTab(page); return; }
    guard(() => {
      const active = document.activeElement as HTMLElement | null;
      const row = active?.closest<HTMLElement>('[data-provider]');
      if (overview && row) previous.current = {
        top: row.getBoundingClientRect().top, id: row.dataset.provider!, button: [...row.querySelectorAll('button')].indexOf(active as HTMLButtonElement),
      };
      reset();
      setSecret(undefined);
      setNotice('');
      setNewProvider(!next);
      if (next) { setId(next.provider_id); remember(next.provider_id); }
      setTab(page);
      setSelected(model);
      setAll(false);
      setDetail(true);
      requestAnimationFrame(() => {
        if (!model) panel.current?.focus();
      });
    });
  }
  function showAll() {
    guard(() => {
      reset();
      setAll(true);
      setNewProvider(false);
      setDetail(false);
      requestAnimationFrame(() => {
        const last = previous.current;
        const row = [...(container.current?.querySelectorAll<HTMLElement>('[data-provider]') ?? [])]
          .find(node => node.dataset.provider === (last?.id ?? id));
        if (row) {
          row.querySelectorAll('button')[last?.button ?? 0]?.focus({ preventScroll: true });
          row.scrollIntoView({ block: 'nearest' });
          if (last) window.scrollBy(0, row.getBoundingClientRect().top - last.top);
        } else container.current?.querySelector('input')?.focus();
      });
    });
  }
  function update(patch: Partial<ProviderDraftInput>) {
    const next = { ...draft, ...patch };
    // 先移出又重新加入同一型号时，从已保存的参数恢复，避免和后端缺省合并规则不一致。
    if (patch.models && saved && saved.kind === draft.kind && patch.models.length > models.length) {
      next.models = patch.models.map(m => models.some(current => current.model_id === m.model_id)
        ? m : saved.models.find(old => old.model_id === m.model_id) ?? m);
    }
    if (patch.kind && patch.kind !== draft.kind) {
      next.capabilities = config.kind_capabilities?.[patch.kind];
      if (!catalogCapabilities(next).includes('chat') && models.some(m => m.context_window_tokens != null || m.max_output_tokens != null)) {
        if (!window.confirm('此协议不支持生成参数。切换后将清除各型号的上下文与输出设置，继续吗？')) return;
        next.models = models.map(m => ({ ...m, context_window_tokens: null, max_output_tokens: null }));
        setInputs(new Map());
      }
    }
    setEdits(next);
    setNotice('');
  }
  async function reload() {
    reset();
    setBusy(true);
    try { await refresh(); setSecretError(false); setSecret(undefined); setNotice('已重新读取'); }
    catch { setNotice('读取失败，请检查连接后重试。'); }
    finally { setBusy(false); }
  }
  function done(next: Config) {
    onConfig(next);
    reset();
    setNewProvider(false);
    setId(prepared.provider_id);
    remember(prepared.provider_id);
    setSecret(undefined);
    setNotice('已保存');
    if (newProvider) { setTab('connection'); setDetail(true); }
  }
  function showCap() {
    setTab('connection');
    requestAnimationFrame(() => {
      const advanced = panel.current?.querySelector('details');
      if (advanced) { advanced.open = true; advanced.scrollIntoView({ block: 'nearest' }); }
    });
  }
  return <div ref={container} className="pm-root">
    {pending && <div className="lx-alert" role="alert">
      有未保存的供应商改动。{secret && '已保存的密钥仍然有效。'}
      <button onClick={() => setPending(null)}>继续编辑</button>
      <button onClick={() => { reset(); pending(); }}>放弃改动</button>
    </div>}
    {secretError && <div className="lx-alert" role="alert">密钥已更新，未能核对其他配置。请重新读取后再保存。
      <button onClick={() => guard(reload)}>重新读取</button></div>}
    {notice && <p role="status" className="pm-notice">{notice}</p>}
    {probes.summary && <p role="status" className="pm-notice">{probes.summary}</p>}
    <div className={overview ? '' : 'pm-split'}>
      {(overview || !narrow) && <ProviderOverview config={config} probes={probes} owner={owner}
        selected={saved} overview={overview} canProbe={!dirty && !busy && !secretError}
        query={search} onSearch={setSearch} open={open} showAll={showAll} add={() => open()} refresh={() => guard(reload)} />}
      {!overview && <section ref={panel} tabIndex={-1} className="pm-panel" aria-label="供应商详情">
        {narrow && <button className="lx-link" onClick={showAll}><ArrowLeftIcon />供应商总览</button>}
        <div className="lx-flex pm-header">
          <ProviderMark value={draft} />
          <div className="lx-grow">
            <h2>{newProvider ? '新增供应商' : id}</h2>
            <div className="lx-flex lx-wrap"><small>{kindLabel(draft.kind)}</small>
              {!dirty && saved?.enabled && supportsProbe(saved) && <ProbeStatus probe={probes.result(id)} />}
            </div>
          </div>
          {owner && <MsSwitch label={'启用供应商 ' + draft.provider_id} checked={draft.enabled} disabled={busy || preview}
            onChange={enabled => update({ enabled })} />}
          <small>{draft.enabled ? '已启用' : '已停用'}</small>
        </div>
        {!draft.enabled && <small className="lx-warn">连接已停用，保留模型开关、参数与 {uses.length} 项分配。</small>}
        {preview && changes ? <section className="pm-review" tabIndex={-1}>
          <h3>核对改动</h3>
          {changes.lines.map(line => <p key={line}>{line}</p>)}
          {!!changes.related.length && <>
            <h3>涉及 {changes.related.length} 项分配</h3>
            {changes.related.map(u => <p key={u.target + u.label + u.model}>{u.model} · {u.label} · {u.status}</p>)}
            {(!draft.enabled || changes.related.some(u => models.some(m => m.model_id === u.model && !m.enabled))) &&
              <p className="lx-warn">停用后保留分配，部分请求可能无法执行或需要回退。</p>}
          </>}
          <ModelSave config={config} patch={{ providers: [prepared] }} saving={busy} setSaving={setBusy}
            cancel={() => setPreview(false)} saved={done} preserve={[]} setPreserve={() => {}} />
        </section> : <>
          {!newProvider && <nav className="pm-tabs" aria-label="供应商配置">
            <button aria-pressed={pane === 'models'} onClick={() => setTab('models')}>模型清单<span>{models.length}</span></button>
            <button aria-pressed={pane === 'connection'} onClick={() => setTab('connection')}>连接设置</button>
            <button aria-pressed={pane === 'usage'} onClick={() => { setTab('usage'); setSelected(''); }}>使用情况<span>{uses.length}</span></button>
          </nav>}
          {pane === 'models' && selected && !models.some(m => m.model_id === selected) &&
            <div className="lx-alert">{selected} 尚未登记。
              {owner && <button onClick={() => update({ models: [...models, { model_id: selected, note: '', enabled: true }] })}>
                加入清单</button>}</div>}
          {pane === 'models' && <ProviderModels key={id} draft={draft} owner={owner} chat={chat} dirty={dirty || secretError || busy}
            uses={uses} probes={probes} selected={selected} expand={setSelected} inputs={inputs} setInputs={setInputs}
            change={models => update({ models })} showCap={showCap} showUsage={model => { setSelected(model); setTab('usage'); }} />}
          {pane === 'connection' && <fieldset className="pm-connection" disabled={!owner || busy} key={newProvider ? '' : id}>
            <ProviderFields editing={!newProvider} showSwitch={false} provider={draft}
              kindOptions={protocolOptions(config.known_kinds, draft)} onPatch={update} />
            {saved && owner ? <>
              <ProviderSecret provider={draft} saved={saved} secretStatus={secret} confirmSave
                secretBusy={busy} setSecretBusy={setBusy} onSecretsChanged={async status => {
                  setSecret(status);
                  probes.invalidate(id);
                  try { await refresh(true); setNotice('密钥已单独更新'); }
                  catch { setSecretError(true); }
                }} />
              {supportsProbe(saved) && <button className="lx-btn" disabled={!draft.enabled || dirty || secretError || probes.busy}
                onClick={() => void probes.run(id)}>探测连接</button>}
            </> : newProvider ? <small>保存后可添加密钥和模型。</small> : null}
            <ProviderLimits provider={draft} patch={update} />
            {changedTarget && saved?.has_secret && <small className="lx-warn">新地址会沿用现有密钥，请确认地址可信。</small>}
          </fieldset>}
          {pane === 'usage' && <>
            {!uses.length && <p className="lx-empty">尚未分配</p>}
            {[...new Set(uses.map(u => u.model))].sort((a, b) => Number(b === selected) - Number(a === selected)).map(model =>
              <section key={model} className="pm-usage">
                <h3>{model}</h3>
                {uses.filter(u => u.model === model).map(u => <div key={u.target + u.label}>
                  <button className="lx-between" onClick={() => guard(() => setJump(u.target))}>
                    {u.label}<small>{u.status}</small><ChevronIcon />
                  </button>
                  {!!u.channels?.length && <details><summary>{u.channels.length} 个渠道</summary>{u.channels.join('、')}</details>}
                </div>)}
              </section>)}
          </>}
          {owner && <>
            {!!issues.length && (dirty || !newProvider) && <p className="lx-warn">{issues.join('。')}</p>}
            {invalid && <button className="lx-warn" onClick={() => { setSelected(invalid.model_id); setTab('models'); }}>
              请修正 {invalid.model_id} 的参数</button>}
            <div className="lx-actions">
              {dirty && <small className="lx-grow">有未保存的改动</small>}
              <button disabled={busy || (!dirty && !newProvider)} onClick={() => newProvider ? showAll() : reset()}>取消</button>
              <button className="lx-solid" disabled={busy || !dirty || !!issues.length || !!invalid || secretError}
                onClick={() => setPreview(true)}>预览改动</button>
            </div>
          </>}
        </>}
      </section>}
    </div>
  </div>;
}
