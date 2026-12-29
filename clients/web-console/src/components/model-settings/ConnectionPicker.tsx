import { useRef, useState } from 'react';
import { api } from '../../api';
import { inheritPolicy, requestIssues } from './requestPolicy';
import { explainError } from '../../errors';
import type { ModelRef, ProviderDraftInput, ProbeResult, SecretStatus } from '../../types';
import { PlusIcon } from '../Icons';
import { ModelPicker } from './ModelPicker';
import { ProviderDrawer } from './ProviderDrawer';
import { connectionUses, providerUses, type Config } from './distribution';
import {
  capabilityLabel, kindLabel, providerEquals, providerHasCapability, providerShapeIssues, toProviderDraft,
} from './shared';

type Props = {
  config: Config;
  initialId?: string;
  capability?: string | null;
  primary?: ModelRef;
  sameProvider?: boolean;
  providers: ProviderDraftInput[];
  onUse?: (selection: ModelRef, draft?: ProviderDraftInput) => void;
  onClose: () => void;
  onSecret: () => Promise<void>;
  onReview: (draft: ProviderDraftInput) => void;
};

export function ConnectionPicker({ config, initialId, capability, primary, sameProvider, providers, onUse, onClose, onSecret, onReview }: Props) {
  const [id, setId] = useState(initialId ?? '');
  const [modelId, setModelId] = useState('');
  const [editor, setEditor] = useState<ProviderDraftInput | 'new' | null>(null);
  const [feedback, setFeedback] = useState('');
  const [status, setStatus] = useState<SecretStatus>();
  const [probe, setProbe] = useState<ProbeResult | null>();
  const [busy, setBusy] = useState(false);
  const run = useRef(0);
  const current = providers.find(p => p.provider_id === id);
  const saved = config.providers.find(p => p.provider_id === id);
  const draft = editor === 'new' ? undefined : editor ?? undefined;
  const dirty = !!draft && (!current || !providerEquals(draft, current));
  const impact = connectionUses(config, id);
  const wrongProvider = sameProvider && primary && primary.provider_id !== id;
  const available = !wrongProvider && current && current.enabled && providerHasCapability(current, capability) &&
    (current.kind !== 'fake' || config.test_mode);

  function change(id: string) {
    setId(id);
    setModelId('');
    setProbe(undefined);
    setFeedback('');
    setStatus(undefined);
    run.current++;
  }

  async function test(id: string) {
    const gen = ++run.current;
    setProbe(null);
    try {
      const result = await api.probeProvider(id);
      if (gen === run.current) setProbe(result);
    } catch (err) {
      if (gen === run.current) setProbe({ provider_id: id, status: 'inconclusive', ok: false, models: [],
        latency_ms: 0, detail: explainError(err).reason });
    }
  }

  return <div className="lx-fields">
    <div className="lx-between"><h3>{onUse ? '接入模型' : '连接详情'}</h3>
      <button type="button" onClick={onClose}>返回</button></div>
    <ModelPicker label="连接" search="搜索连接" placeholder="选择已有连接"
      items={providers.map(p => ({ id: p.provider_id, label: p.provider_id,
        brand: p.enabled ? kindLabel(p.kind) : '已停用', icon: p.kind === 'local' ? 'local' : 'cloud',
        disabled: Boolean(primary && sameProvider && primary.provider_id !== p.provider_id) }))}
      value={id} onSelect={change} />
    <div className="lx-between lx-wrap">
      {primary && sameProvider ? <small>媒体备用须与首选使用同一连接</small> :
        <button type="button" className="lx-link" onClick={() => { change(''); setEditor('new'); }}>
          <PlusIcon />新建连接
        </button>}
      {current && <button type="button" className="lx-btn" onClick={() => setEditor(current)}>连接设置与测试</button>}
    </div>
    {current && <>
      <div className="lx-note">
        <b>{current.provider_id}</b> · {(current.capabilities ?? []).map(capabilityLabel).join('、') || kindLabel(current.kind)}
        {impact.length ? impact.map(line => <div key={line}>{line}</div>) : <div>暂未分配</div>}
      </div>
      {onUse && (available ? <>
        <ModelPicker label="选择型号" value={modelId}
          items={(current.models ?? []).map(item => ({ id: item.model_id, label: item.model_id,
            brand: current.provider_id, disabled: !item.enabled || (primary?.provider_id === id && primary.model_id === item.model_id) }))}
          onSelect={setModelId} />
        <label className="lx-chooser"><span className="lx-caption">或填写模型 ID</span>
          <input className="lx-input" value={modelId} maxLength={200} onChange={e => setModelId(e.target.value)} />
        </label>
        <div className="lx-actions">
          <button className="lx-solid" disabled={!modelId.trim() || (primary?.provider_id === id && primary.model_id === modelId.trim()) || current.models?.some(
            item => item.model_id === modelId.trim() && !item.enabled)} onClick={() => {
              const model_id = modelId.trim();
              const model = { model_id, note: '', enabled: true };
              const exists = current.models?.some(item => item.model_id === model_id);
              const next = exists ? current : { ...current, models: [...(current.models ?? []), model] };
              onUse({ provider_id: id, model_id }, saved && providerEquals(next, toProviderDraft(saved)) ? undefined : next);
            }}>选用此模型</button>
        </div>
      </> : <div className="lx-note">{wrongProvider ? '媒体备用模型须与首选使用同一条连接。' : '此连接已停用或不支持当前职责，可进入连接设置检查。'}</div>)}
    </>}
    {editor && <ProviderDrawer
      policy={config.request_policy} knownKinds={config.known_kinds} providers={providers} provider={draft} saved={saved}
      resolutions={config.profile_resolutions} profiles={config.profiles} secretStatus={status}
      supportsCatalog={!!saved?.capabilities?.some(c => c === 'chat' || c === 'asr')}
      saving={busy} probe={probe} dirtyCount={dirty ? 1 : 0} onProbe={id => void test(id)}
      sharedUses={impact} feedback={feedback} reviewLabel={onUse ? '返回选用' : '预览连接改动'}
      assignedModels={new Set(providerUses(config, id).map(use => use.model))}
      onCreate={provider => {
        change(provider.provider_id);
        setEditor({ ...provider, enabled: true, capabilities: config.kind_capabilities?.[provider.kind],
          ...(config.request_policy && inheritPolicy(config.request_policy)) });
      }}
      onPatch={(_, patch) => {
        if (!draft) return;
        setFeedback('');
        setEditor({ ...draft, ...patch,
          capabilities: patch.kind ? config.kind_capabilities?.[patch.kind] : draft.capabilities });
      }}
      onReview={() => {
        if (!draft) return;
        const errors = draft.request_mode ? requestIssues(draft) : [];
        if (errors.length) { setFeedback(errors.join('。')); return; }
        const issues = providerShapeIssues(draft);
        if (issues.length) { setFeedback(issues.map(i => i.message).join('。')); return; }
        setEditor(null);
        onReview(draft);
      }}
      onSecretsChanged={async result => {
        setStatus(result);
        setProbe(undefined);
        run.current++;
        setBusy(true);
        try { await onSecret(); } catch { setFeedback('密钥已修改，配置回读失败。请刷新后检查。'); }
        finally { setBusy(false); }
      }}
      onClose={() => {
        if (dirty && !window.confirm('放弃这次连接改动？已保存的密钥会保留。')) return;
        setEditor(null);
        setFeedback('');
      }}
    />}
  </div>;
}
