import { useEffect, useState } from 'react';
import type { ModelPatch, ModelRef, ProviderDraftInput, Scene, SpeechChoice } from '../../types';
import { ChevronIcon, CloseIcon, PlusIcon, RelationshipsIcon } from '../Icons';
import { ConnectionPicker } from './ConnectionPicker';
import {
  backupOf, choice, connectionUses, defaultRoles, describe, groupLabel, isMedia, modelKey, modelOptions, own,
  profile, readMatches, roleName, routeOf, sceneKeys, scenes, source, speech, textRoles, type Config,
} from './distribution';
import { matches, ModelPicker, type PickerItem } from './ModelPicker';
import { ModelSave } from './ModelSave';
import { configuredFallback, roleMeta, toProviderDraft } from './shared';

export type Edit = { kind: 'default'; addBackup?: boolean }
  | { kind: 'advanced' | 'connections' }
  | { kind: 'role'; role: string }
  | { kind: 'group'; scene?: Scene; index?: number };

interface Props {
  config: Config;
  edit: Edit;
  saving: boolean;
  setSaving: (value: boolean) => void;
  cancel: () => void;
  saved: (next: Config) => void;
  onSecret: () => Promise<void>;
  onDirty: (dirty: boolean) => void;
}

function special(id: string, label: string, target?: ModelRef | null): PickerItem {
  return { id, label, brand: target ? describe(target) : '', special: true,
    icon: id === 'off' || id === 'none' || id === 'unbound' ? 'none' : 'link' };
}

export function DistributionEditor({ edit, config, onDirty, onSecret, ...props }: Props) {
  const routes = config.model_routing;
  const role = edit.kind === 'role' ? edit.role : speech;
  const scope = edit.kind === 'group' ? edit : undefined;
  const groupIndex = scope?.index;
  const group = groupIndex !== undefined ? routes.groups[groupIndex] : undefined;
  const existingScene = scope?.scene;
  const creating = scope && groupIndex === undefined && !existingScene;
  const existing = existingScene ? routes.scenes[existingScene] : group;
  const binding = own(config, role);
  const row = routeOf(config, role);
  const roleRef = binding?.model_id ? binding : row?.effective;
  const ref = scope ? existing : edit.kind === 'default' ? routes.default_model : roleRef;
  const initialBackup = edit.kind === 'role' ? configuredFallback(config.profiles, role, row) : backupOf(ref);
  const isSpeech = edit.kind === 'role' && role === speech;
  const reflection = edit.kind === 'role' && role === 'reflection';
  const original = edit.kind === 'role' && (
    (isSpeech && routes.paused) || binding?.enabled === false ? 'off'
      : reflection && (!binding || binding.mode === 'slot') ? 'slot'
      : binding?.mode === 'default' || binding?.mode === 'action' ? binding.mode
        : binding?.mode === 'fixed' ? modelKey(binding) : row?.effective || binding ? 'old' : '');
  const [primary, setPrimary] = useState(original || modelKey(ref));
  const [limit, setLimit] = useState(String(routes.reflection_daily_limit ?? 0));
  const showLimit = reflection && primary !== 'off';
  const invalidLimit = showLimit && (!/^\d+$/.test(limit) || !Number.isSafeInteger(Number(limit)));
  const [secondary, setSecondary] = useState(modelKey(initialBackup) || 'none');
  const [addBackup, setAddBackup] = useState(Boolean(initialBackup || (edit.kind === 'default' && edit.addBackup)));
  const [scene, setScene] = useState<Scene | 'custom'>(existingScene ?? 'custom');
  const [members, setMembers] = useState(group?.endpoints ?? []);
  const [picking, setPicking] = useState(false);
  const [query, setQuery] = useState('');
  const [remove, setRemove] = useState(false);
  const [connection, setConnection] = useState<'primary' | 'backup' | 'manage' | null>(
    edit.kind === 'connections' ? 'manage' : null);
  const [staged, setStaged] = useState<ProviderDraftInput[]>([]);
  function stage(id: string, provider?: ProviderDraftInput) {
    setStaged(list => [...list.filter(p => id !== p.provider_id), ...(provider ? [provider] : [])]);
  }
  const [test, setTest] = useState(config.test_mode);
  const [logDenials, setLogDenials] = useState(config.log_access_denials);
  const [preserve, setPreserve] = useState<string[]>([]);
  const fresh = !config.profiles.length && !config.slots.some(s => s.configured);
  const [follow, setFollow] = useState(() => fresh ? defaultRoles.filter(r => config.known_profiles.includes(r)) : []);
  const providers = [...config.providers.map(toProviderDraft).filter(
    p => !staged.some(change => change.provider_id === p.provider_id)), ...staged];
  const { items, refs } = modelOptions(config, role, providers, ref);
  const current = refs.get(primary);
  const backup = refs.get(secondary);
  const direct = (item: SpeechChoice) => profile(role, 'fixed', item);
  const hasBackup = !!current && !!roleMeta(role)?.fallback;
  const eligible = items.filter(item => item.id !== primary &&
    (!isMedia(role) || refs.get(item.id)?.provider_id === current?.provider_id));
  const validBackup = eligible.some(i => i.id === secondary);
  const badBackup = hasBackup && secondary !== 'none' && !validBackup;
  const selectedBackup = hasBackup && validBackup ? backup : null;
  const options: PickerItem[] = [];
  if (edit.kind === 'role') {
    if (original === 'old' || (!reflection && original === 'off' && binding?.mode !== 'fixed')) {
      options.push(special('old', original === 'off' ? '恢复原设置' : source(config, role) + '（原设置）', roleRef));
    }
    if (role === 'dialogue.group') options.push(special('action', '跟随行动判断', routeOf(config, 'life.action')?.effective));
    if (reflection) options.push(special('slot', '跟随记忆提炼', row?.follows ? row.effective :
      routeOf(config, 'memory.extract')?.source === 'legacy_fallback' ? null : routeOf(config, 'memory.extract')?.effective));
    if (defaultRoles.includes(role) && routes.default_model) options.push(special('default', '跟随默认', routes.default_model));
    if (textRoles.includes(role) || isMedia(role))
      options.push(special('off', isSpeech ? '暂停所有发言' : '停用'));
    else if (binding) options.push(special('unbound', '解除网页绑定'));
  }
  const locked = new Set(routes.groups.flatMap((g, i) => i === groupIndex ? [] : g.endpoints));
  const choices = config.speech_endpoints.filter(e => matches(query, e.label, scenes[e.scene]));
  const selected = current && choice(current, selectedBackup);
  const changed = (): ModelPatch | null => {
    let patch: ModelPatch = {};
    if (edit.kind === 'advanced') {
      if (test !== config.test_mode) patch.test_mode = test;
      if (logDenials !== config.log_access_denials) patch.log_access_denials = logDenials;
    } else if (edit.kind === 'connections') {
      if (!staged.length) return null;
    } else if (edit.kind === 'default') {
      const defaultModel = selectedBackup ? selected : current;
      if (!defaultModel) return null;
      patch.model_routing = { ...routes, default_model: defaultModel };
      if (!routes.default_model) patch.profiles = follow.map(r => profile(r, r === 'dialogue.group'
        && fresh && follow.includes('life.action') ? 'action' : 'default'));
    } else if (edit.kind === 'role') {
      if (!primary || invalidLimit) return null;
      if (showLimit && Number(limit) !== (routes.reflection_daily_limit ?? 0))
        patch.model_routing = { ...routes, reflection_daily_limit: Number(limit) };
      if (isSpeech && routes.paused !== (primary === 'off'))
        patch.model_routing = { ...routes, paused: primary === 'off' };
      if (selected) patch.profiles = [direct(selected)];
      else if (reflection && primary === 'slot' && original !== 'slot') patch.profiles = [profile(role, 'slot')];
      else if (reflection && primary === 'off' && original !== 'off')
        patch.profiles = [{ ...profile(role, 'slot'), enabled: false }];
      else if (primary === 'action' || primary === 'default' || primary === 'unbound')
        patch.profiles = [profile(role, primary)];
      else if (!isSpeech && primary === 'off') patch.profiles = [{ ...(binding ?? profile(role, 'slot')), enabled: false }];
      else if (primary === 'old' && binding && !binding.enabled) patch.profiles = [{ ...binding, enabled: true }];
    } else {
      const groups = [...routes.groups];
      const next = { ...routes.scenes };
      if (remove && !creating) {
        if (existingScene) delete next[existingScene];
        else if (groupIndex !== undefined) groups.splice(groupIndex, 1);
      } else if (!selected) return null;
      else if (scene === 'custom') {
        if (!members.length) return null;
        groups[groupIndex ?? groups.length] = { ...selected, endpoints: members };
      } else next[scene] = selected;
      patch.model_routing = { ...routes, groups, scenes: next };
    }
    const used = staged.filter(p => edit.kind === 'connections' || (!remove &&
      (p.provider_id === current?.provider_id || p.provider_id === selectedBackup?.provider_id)));
    if (used.length) patch.providers = used;
    for (const key of preserve) {
      const old = routeOf(config, key)?.effective;
      if (old && !patch.profiles?.some(p => p.profile === key))
        patch.profiles = [...(patch.profiles ?? []), profile(key, 'fixed', choice(old, configuredFallback(
          config.profiles, key, routeOf(config, key))))];
    }
    return readMatches(config, patch) ? null : patch;
  };
  const patch = changed();
  const defaultUnselected = !routes.default_model && edit.kind === 'default' &&
    !follow.includes(speech) && !routeOf(config, speech)?.effective && !config.test_mode;
  const dirty = Boolean(invalidLimit || patch || staged.length || (group && JSON.stringify(group.endpoints) !== JSON.stringify(members))
    || (creating && (members.length || primary || scene !== 'custom'))
    || (edit.kind === 'default' && !routes.default_model && !fresh && follow.length));
  useEffect(() => { onDirty(dirty); }, [dirty, onDirty]);

  function pick(value: string) {
    setPrimary(value);
    setPreserve([]);
    if (value === secondary || (isMedia(role) && refs.get(value)?.provider_id !== backup?.provider_id)) {
      setSecondary('none');
    }
  }
  const title = edit.kind === 'role' ? roleName(role) : edit.kind === 'default' ? '默认模型'
    : edit.kind === 'connections' ? '管理连接' : edit.kind === 'advanced' ? '测试与日志'
      : existingScene ? scenes[existingScene] : group ? '编辑分组' : '添加分组';
  const connect = (target: 'primary' | 'backup') => setConnection(target);
  const back = () => {
    if (edit.kind === 'connections' && !staged.length) props.cancel();
    else setConnection(null);
  };
  const selectedId = connection === 'backup' ? backup?.provider_id ?? current?.provider_id : connection === 'manage'
    ? staged.at(-1)?.provider_id : current?.provider_id ?? ref?.provider_id;
  return <>
    <div className="lx-between lx-head">
      <h2>{title}</h2>
      <button type="button" aria-label="取消编辑" disabled={props.saving} onClick={props.cancel}><CloseIcon /></button>
    </div>
    {connection ? <ConnectionPicker config={config} initialId={selectedId} providers={providers}
      primary={connection === 'backup' ? current : undefined} sameProvider={isMedia(role)}
      onSecret={onSecret} onClose={back} capability={config.profile_capabilities?.[role] ?? 'chat'}
      onReview={draft => {
        stage(draft.provider_id, draft);
        if (connection === 'manage') setConnection(null);
      }}
      onUse={connection === 'manage' ? undefined : (ref, draft) => {
        stage(ref.provider_id, draft);
        if (connection === 'primary') pick(modelKey(ref)); else setSecondary(modelKey(ref));
        setConnection(null);
      }}
    /> : <fieldset className="lx-fields" disabled={props.saving}>
      {edit.kind === 'connections' ? <>
        <b>{staged.map(p => p.provider_id).join('、')}</b>
        <button className="lx-btn" onClick={() => setConnection('manage')}>继续编辑连接</button>
      </> : edit.kind === 'advanced' ? <>
        <label className="lx-toggle"><input type="checkbox" checked={test} onChange={e => setTest(e.target.checked)} />测试模式</label>
        <label className="lx-toggle"><input type="checkbox" checked={logDenials} onChange={e => setLogDenials(e.target.checked)} />记录被拒绝的接入请求</label>
      </> : <>
        {scope && !remove && <>
          {creating && <div className="lx-segments">
            <button aria-pressed={scene === 'custom'} onClick={() => setScene('custom')}>自选渠道</button>
            {sceneKeys.filter(k => !routes.scenes[k]).map(k =>
              <button key={k} aria-pressed={scene === k} onClick={() => setScene(k)}>{scenes[k]}</button>)}
          </div>}
          {scene === 'custom' ? <>
            <button className="lx-select-key" aria-expanded={picking} onClick={() => setPicking(!picking)}>
              <RelationshipsIcon /><span className="lx-label">{members.length ? groupLabel(config, members) : '选择渠道（可多选）'}</span>
              <ChevronIcon className={picking ? 'lx-up' : ''} />
            </button>
            {picking && <div className="lx-channel-list">
              <input className="lx-input" type="search" placeholder="搜索渠道或场景" aria-label="搜索渠道或场景"
                value={query} onChange={e => setQuery(e.target.value)} />
              {choices.map(e => <label key={e.key} className="lx-toggle">
                <input type="checkbox" checked={members.includes(e.key)}
                  disabled={locked.has(e.key) || (!e.available && !members.includes(e.key))}
                  onChange={ev => setMembers(ev.target.checked ? [...members, e.key] : members.filter(m => m !== e.key))} />
                {e.label}<small>{locked.has(e.key) ? '已在其他组' : !e.available ? e.reason || '不可分配' : scenes[e.scene]}</small>
              </label>)}
              {!choices.length && <p>没有匹配的渠道</p>}
              <button className="lx-link" onClick={() => setPicking(false)}>完成选择</button>
            </div>}
          </> : <p className="lx-note">
            {config.speech_endpoints.filter(e => e.available && e.scene === scene && !locked.has(e.key)).map(e => e.label).join('、') || '当前入口均已单独分配'}。新接入的同类渠道也会跟随。
          </p>}
          {(scene === 'live' || members.some(k => k.startsWith('live:'))) &&
            <p className="lx-note">直播发言模型同时决定是否跳过本轮弹幕。</p>}
          {(scene === 'realtime' || members.includes('realtime:embodiment')) &&
            <p className="lx-note">具身交谈模型也负责选择当下可用的设备动作。</p>}
        </>}
        {!remove && <>
          <ModelPicker label={edit.kind === 'default' && !addBackup ? '文本模型' : '首选模型'}
            items={[...options, ...items]} value={primary} onSelect={pick} onConnect={() => connect('primary')} />
          <div className="lx-between lx-wrap">
            <button className="lx-link" onClick={() => connect('primary')}>
              {current || ref ? '连接详情' : <><PlusIcon />接入模型</>}
            </button>
            {hasBackup && !addBackup &&
              <button className="lx-link" onClick={() => setAddBackup(true)}><PlusIcon />备用模型</button>}
          </div>
          {hasBackup && addBackup && <>
            <ModelPicker label="备用模型" value={badBackup ? 'none' : secondary} onSelect={setSecondary}
              items={[special('none', '不使用备用'), ...eligible]} onConnect={() => connect('backup')} />
            <div className="lx-note">{isMedia(role) ? '原始媒体仅允许同一供应商的备用模型。'
              : edit.kind === 'default' ? '首选失败时，跟随默认且允许重试的请求可切换到备用模型。自主反思只用首选。'
                : '首选失败且允许重试时使用。'}</div>
          </>}
          {edit.kind === 'default' && !routes.default_model && <div>
            <h3>一起使用默认模型</h3>
            {defaultRoles.filter(k => config.known_profiles.includes(k)).map(k => <label key={k} className="lx-toggle">
              <input type="checkbox" checked={follow.includes(k)} onChange={e => {
                setPreserve([]);
                setFollow(e.target.checked ? [...follow, k] : follow.filter(r => r !== k));
              }} />{roleName(k)}
              <small>{fresh && k === 'dialogue.group' && follow.includes('life.action') ? '跟随行动判断' : source(config, k)}</small>
            </label>)}
          </div>}
          {edit.kind === 'default' && routes.default_model && !addBackup &&
            <p className="lx-note">仅跟随默认的职责会一起更换。独立分配和已停用项保留原设置。</p>}
          {reflection && (showLimit ? <>
            <label>每天额外的事后反思请求上限
              <input className="lx-input" type="number" inputMode="numeric" min={0} step={1} value={limit}
                aria-invalid={invalidLimit} onChange={e => setLimit(e.target.value)} />
            </label>
            {invalidLimit && <p role="alert" className="lx-warn">请输入 0 或正整数。</p>}
            <p className="lx-note">设为 0 时，聊天结束后不额外请求模型。独处时仍可回看获准的经历。</p>
            <p className="lx-note">{primary === 'slot'
              ? '只跟随记忆提炼的首选模型，不沿用备用模型。符合条件时，可从已送达的私聊回复中摘录自述。'
              : '单独指定后，仍可形成新的看法，但不再从私聊回复中自动摘录自述。已有自述保留。'}</p>
          </> : <p className="lx-note">停用后不再自动形成新的看法，同时停止摘录自述。已有认识、自述和事实记忆保留。</p>)}
          {edit.kind === 'role' && !reflection && <p className="lx-note">
            {isSpeech ? '已有场景分配保持不变。暂停发言会同时暂停所有场景。'
              : role === 'dialogue.group' ? '仅决定是否接话、接哪条消息。' : roleMeta(role)?.hint}
          </p>}
          {primary === 'old' && !!initialBackup && <p className="lx-note">沿用备用 · {describe(initialBackup)}。重新选择首选可调整备用。</p>}
          {primary === 'old' && row?.fell_back && <p className="lx-warn">原选择不可用，当前使用 {describe(row.effective)}</p>}
          {badBackup && <p className="lx-warn">该备用与首选不兼容，保存会移除原备用。</p>}
        </>}
        {group && !members.length && !remove && <div className="lx-warn">至少选择一个渠道，或解除分组。</div>}
        {scope && !creating && <button className="lx-link" onClick={() => setRemove(!remove)}>
          {remove ? '保留分配' : existingScene ? '恢复跟随说话模型' : '解除分组'}
        </button>}
      </>}
      {patch?.providers?.map(p => <div key={p.provider_id} className="lx-note">
        {connectionUses(config, p.provider_id).map(line => <div key={line}>{line}</div>)}
        「{p.provider_id}」的连接与模型清单会在本次保存时一起生效。
      </div>)}
      {defaultUnselected && <div className="lx-warn">首次使用请勾选说话模型，或先为它单独指定模型。</div>}
      <ModelSave {...props} config={config} patch={defaultUnselected ? null : patch} preserve={preserve} setPreserve={setPreserve} />
    </fieldset>}
  </>;
}
