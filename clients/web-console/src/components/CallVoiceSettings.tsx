import { useCallback, useEffect, useRef, useState } from 'react';
import { api } from '../api';
import { callApi, type CallVoice, type CallVoices, type Sample, type VoiceSource } from '../calls/api';
import { CallLink } from '../calls/link';
import { navigate } from '../route';
import type { ProviderView } from '../types';
import '../voice-call.css';

const names = { clone: '克隆音色', design: '设计音色', system: '系统声线' };
const sampleLabels = { warm: '日常问候', quiet: '轻声回应', long: '连续说话' };

interface Props {
  providers: ProviderView[];
  bindings: Record<string, string>;
  onBindings: (next: Record<string, string>) => void;
  saving: boolean;
  onBusy: (busy: boolean) => void;
  issue?: string;
}

function label(row: CallVoice) {
  return row.alias + ' · ' + names[row.source_kind] + ' · ' + row.provider_id;
}

export function CallVoiceSettings({ providers, bindings, onBindings, saving, issue, onBusy }: Props) {
  const connections = providers.filter(p => p.kind === 'dashscope_call' && p.enabled && p.has_secret);
  const [voices, setVoices] = useState<CallVoices>();
  const [people, setPeople] = useState<{ id: string; name: string }[]>([]);
  const [persona, setPersona] = useState('');
  const [provider, setProvider] = useState('');
  const [source, setSource] = useState<VoiceSource>('system');
  const [alias, setAlias] = useState('');
  const [identifier, setIdentifier] = useState('');
  const [consent, setConsent] = useState(false);
  const [sample, setSample] = useState<Sample>('warm');
  const [selected, select] = useState('');
  const [confirm, setConfirm] = useState('');
  const [working, setWorking] = useState(false);
  const [note, setNote] = useState('');
  const [failure, setFailure] = useState('');
  const [adding, add] = useState(false);
  const [playing, play] = useState('');
  const link = useRef<CallLink | null>(null);
  const hasConfig = !!connections.length || !!Object.keys(bindings).length ||
    providers.some(p => p.kind === 'dashscope_call');
  const busy = saving || working || !!playing;

  const load = useCallback(async (signal?: AbortSignal) => {
    try {
      const [list, roles] = await Promise.all([callApi.voices(signal), api.listPersonas(signal)]);
      if (signal?.aborted) return;
      const options = roles.items.filter(p => p.published !== false).map(p => ({
        id: p.id || p.persona_id, name: p.display_name || p.name,
      }));
      setPeople(options);
      setPersona(old => options.some(p => p.id === old) ? old :
        (options.find(p => p.id === roles.activePersonaId)?.id ?? options[0]?.id ?? ''));
      setVoices(list);
      setFailure('');
    } catch (error) {
      if (!signal?.aborted) setFailure(error instanceof Error ? error.message : '读取声线失败。');
    }
  }, []);

  useEffect(() => {
    if (!hasConfig) return;
    const controller = new AbortController();
    void load(controller.signal);
    return () => controller.abort();
  }, [hasConfig, load]);
  useEffect(() => {
    onBusy(working || !!playing);
    return () => onBusy(false);
  }, [onBusy, working, playing]);
  useEffect(() => () => {
    const current = link.current;
    link.current = null;
    current?.hangup();
  }, []);

  const providerId = connections.find(p => p.provider_id === provider)?.provider_id ?? connections[0]?.provider_id ?? '';
  const system = voices?.system_voices.find(s => s.id === identifier) ?? voices?.system_voices[0];
  const id = source === 'system' ? system?.id ?? '' : identifier.trim();
  const title = alias.trim() || (source === 'system' ? system?.name ?? '' : '');
  const items = voices?.voices.filter(v => !v.revoked) ?? [];
  const bound = bindings[persona];
  const current = items.find(v => v.id === selected) ?? items.find(v => v.id === bound) ?? items[0];
  const selectedPerson = people.find(p => p.id === persona);
  const boundName = items.find(v => v.id === bound)?.alias;
  const showForm = !!connections.length && !!voices && (adding || !items.length);

  function bind(value: string) {
    const next = { ...bindings };
    if (value) next[persona] = value;
    else delete next[persona];
    onBindings(next);
    setNote('保存并发布语音设置后，下次拨号生效。');
  }

  async function importVoice() {
    if (busy || !consent || !id || !title || !providerId) return;
    setWorking(true);
    setFailure('');
    setNote('');
    try {
      const row = await callApi.add({ provider_id: providerId, alias: title,
        source_kind: source, voice_id: id, authorized: consent });
      select(row.id);
      setAlias('');
      setIdentifier('');
      setConsent(false);
      add(false);
      setNote('已添加声线。完整试听一次后，就能选给人设使用。');
      await load();
    } catch (e) {
      setFailure(e instanceof Error ? e.message : '添加声线失败。');
    } finally { setWorking(false); }
  }

  function preview(row: CallVoice) {
    if (link.current || busy) return;
    setFailure('');
    setNote('正在准备试听…');
    play(row.id);
    const player = new CallLink({
      preview: true, mic: false, captions: false,
      invite: signal => callApi.preview(row.id, sample, signal),
      update: state => {
        if (link.current !== player) return;
        if (state.stage === 'connected') setNote(state.playing ? '正在试听…' : '等待播放确认…');
        if (state.stage !== 'ended') return;
        link.current = null;
        play('');
        if (state.result === 'completed') {
          setNote('试听已完成，可以为人设选用这副声线。');
          void load();
        } else if (state.result === 'hangup') setNote('已停止试听。');
        else { setNote(''); setFailure(state.note); }
      },
    });
    link.current = player;
    void player.start();
  }

  async function revoke(row: CallVoice) {
    setWorking(true);
    setFailure('');
    try {
      await callApi.revoke(row.id);
      if (Object.values(bindings).includes(row.id)) {
        onBindings(Object.fromEntries(Object.entries(bindings).filter(([, v]) => v !== row.id)));
      }
      setConfirm('');
      select('');
      setNote('声线已立即停用。发布语音设置可清除人设绑定。');
      await load();
    } catch (e) {
      setFailure(e instanceof Error ? e.message : '停用失败。');
    } finally { setWorking(false); }
  }

  return <section className="voice-form__block call-settings" data-testid="call-voices">
    <header>
      <h2 className="voice-form__title">实时通话声线</h2>
      {connections.length > 0 && items.length > 0 && <button type="button" className="btn" disabled={busy}
        onClick={() => { add(!adding); setConsent(false); setIdentifier(''); setConfirm(''); }}>
        {adding ? '返回声线列表' : '添加声线'}</button>}
    </header>
    {!connections.length && <>
      <p className="voice-form__intro">先在供应商管理中添加「实时通话（百炼北京）」，保存密钥并启用连接。
        发布后，可使用系统声线或导入自己的克隆、设计音色。</p>
      <div><button className="btn" type="button" disabled={busy}
        onClick={() => navigate('/settings/model?tab=providers')}>前往供应商管理</button></div>
    </>}
    {showForm && <div className="call-editor">
      <p className="voice-form__intro">音色由百炼提供，合成使用 {voices.tts_model}，识别使用 {voices.asr_model}。
        试听不打开麦克风，按上游实际用量计费。</p>
      <div className="call-fields">
        <label>通话连接<select value={providerId} disabled={busy}
          onChange={e => { setProvider(e.target.value); setConsent(false); setIdentifier(''); }}>
          {connections.map(p => <option value={p.provider_id} key={p.provider_id}>{p.provider_id}</option>)}
        </select></label>
        <label>声线来源<select value={source} disabled={busy}
          onChange={e => { setSource(e.target.value as VoiceSource); setIdentifier(''); setConsent(false); setAlias(''); }}>
          {Object.entries(names).map(([key, value]) => <option value={key} key={key}>{value}</option>)}
        </select></label>
        {source === 'system' ? <label>系统声线<select value={id} disabled={busy}
          onChange={e => { setIdentifier(e.target.value); setConsent(false); }}>
          {voices.system_voices.map(row => <option key={row.id} value={row.id}>{row.name}</option>)}
        </select></label> : <label>百炼音色 ID
          <input autoComplete="off" placeholder="对应工作空间的 voice_id" maxLength={256} disabled={busy}
            value={identifier} onChange={e => { setIdentifier(e.target.value); setConsent(false); }} /></label>}
        <label>本地名称<input placeholder={source === 'system' ? system?.name : '在通话界面展示'} maxLength={64}
          disabled={busy} value={alias} onChange={e => setAlias(e.target.value)} /></label>
      </div>
      {source !== 'system' && <p className="voice-form__intro">请使用已在同一工作空间创建、与上述合成模型匹配的音色。Ling 只需要音色 ID。</p>}
      <label className="vcall-check"><input type="checkbox" checked={consent} disabled={busy}
        onChange={e => setConsent(e.target.checked)} />我已确认有权使用所选声线</label>
      <div><button type="button" className="btn btn--primary" onClick={() => void importVoice()}
        disabled={busy || !consent || !title || !id}>{working ? '正在核验…' : '核验并添加'}</button></div>
    </div>}
    {!showForm && current && <div className="call-editor">
      <div className="call-fields">
        <label>通话人设<select value={persona} disabled={busy} onChange={e => {
          setPersona(e.target.value); select(''); setConfirm(''); setNote('');
        }}>{people.map(p => <option key={p.id} value={p.id}>{p.name}</option>)}</select></label>
        <label>备选声线<select disabled={busy} value={current.id} onChange={e => {
          select(e.target.value); setConfirm(''); setNote(''); setFailure('');
        }}>{items.map(v => <option key={v.id} value={v.id}>{label(v)}</option>)}</select></label>
      </div>
      <p className="voice-form__intro">{selectedPerson?.name ?? '此人设'} · {bound ? boundName || '原声线已不可用' : '尚未选用通话声线'}。
        {current.problem || (current.previewed ? '此声线已试听。' : '完整试听一次后可选用。')}</p>
      <div className="call-settings-row">
        <select aria-label="试听内容" value={sample} disabled={busy} onChange={e => setSample(e.target.value as Sample)}>
          {Object.entries(sampleLabels).map(([key, value]) => <option key={key} value={key}>{value}</option>)}
        </select>
        {playing ? <button className="btn" type="button" onClick={() => link.current?.hangup()}>停止试听</button> :
          <button type="button" className="btn" disabled={busy || !!current.problem} onClick={() => preview(current)}>试听</button>}
        {bound !== current.id && <button type="button" className="btn btn--primary"
          disabled={busy || !current.previewed || !!current.problem || !persona}
          onClick={() => bind(current.id)}>选用此声线</button>}
        {bound && <button type="button" className="btn" disabled={busy} onClick={() => bind('')}>解除绑定</button>}
        <button type="button" className="btn" disabled={busy} onClick={() => setConfirm(current.id)}>停用声线</button>
      </div>
      {confirm === current.id && <div className="voice-form__warn">
        <p>停用「{current.alias}」会立即挂断正在使用它的通话，并清除 Ling 保存的音色 ID。上游音色仍然保留。</p>
        <div className="call-settings-row">
          <button type="button" className="btn button--danger" disabled={busy} onClick={() => void revoke(current)}>确认停用</button>
          <button type="button" className="btn" disabled={busy} onClick={() => setConfirm('')}>取消</button>
        </div>
      </div>}
    </div>}
    {note && <p className="voice-form__note" role="status">{note}</p>}
    {(failure || issue) && <p role="alert" className="voice-form__warn">{failure || issue} {failure &&
      <button type="button" disabled={busy} className="btn" onClick={() => void load()}>刷新</button>}</p>}
  </section>;
}
