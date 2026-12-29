import { useEffect, useRef, useState } from 'react';
import type { api } from '../../api';
import type { ModelRequestPolicy } from '../../types';
import type { Config } from './distribution';
import { CheckIcon, RefreshIcon } from '../Icons';
import { useModelGuard } from './useModelGuard';
import { ModelSave } from './ModelSave';
import { RequestFields } from './RequestFields';
import { displayCap, outputCeiling, requestIssues, samePolicy } from './requestPolicy';
import './requests.css';

type Props = {
  config: Config;
  policy: ModelRequestPolicy;
  daily: Awaited<ReturnType<typeof api.settingsUsage>> | null;
  owner: boolean;
  onConfig: (value: Config) => void;
  refresh: () => Promise<void>;
  refreshUsage: () => Promise<void>;
};

export function RequestSettings({ config, policy, owner, daily, refresh, refreshUsage, onConfig }: Props) {
  const [edit, setEdit] = useState<ModelRequestPolicy>();
  const [review, setReview] = useState(false);
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState('');
  const root = useRef<HTMLElement>(null);
  const draft = edit ?? policy;
  const changed = !samePolicy(draft, policy);
  const errors = requestIssues(draft);
  const { pending, setPending, guard } = useModelGuard(changed, busy);
  const used = daily?.total_tokens;
  const limit = policy.daily_token_limit;
  const exhausted = used != null && limit != null && limit > 0 && used >= limit;
  const inherited = config.providers.filter(p => p.request_mode === 'inherit');
  const overrides = config.providers.filter(p => p.request_mode === 'custom');
  useEffect(() => {
    if (pending) root.current?.querySelector<HTMLButtonElement>('.lx-alert button')?.focus();
  }, [pending]);

  function reset() {
    setPending(null);
    setEdit(undefined);
    setReview(false);
    setNotice('');
  }

  async function reload() {
    setBusy(true);
    try {
      await Promise.all([refresh(), refreshUsage()]);
      reset();
      setNotice('已重新读取');
    } catch {
      setNotice('暂时无法读取配置，请稍后重试。');
    } finally {
      setBusy(false);
    }
  }

  return <section className="rp-settings" ref={root} aria-label="模型请求设置">
    {pending && <div className="lx-alert" role="alert">
      请求设置尚未保存。
      <button onClick={() => setPending(null)}>继续编辑</button>
      <button onClick={() => { reset(); pending(); }}>放弃改动</button>
    </div>}
    <div className="rp-layout">
      <div className="pm-panel rp-main">
        <div className="lx-between">
          <h2>全局请求设置</h2>
          <button title="重新读取" aria-label="重新读取请求设置" disabled={busy}
            onClick={() => guard(reload)}><RefreshIcon /></button>
        </div>
        {!owner && <p>仅所有者可以修改请求设置。</p>}
        <fieldset disabled={!owner || busy || review}>
          <RequestFields value={draft} change={change => {
            setEdit({ ...draft, ...change });
            setNotice('');
          }} />
        </fieldset>
        {errors.length > 0 && <p className="lx-warn" role="alert">{errors.join('。')}</p>}
        {owner && (review ? <>
          {used != null && draft.daily_token_limit != null && draft.daily_token_limit > 0 &&
            used >= draft.daily_token_limit && <p className="lx-warn">
            今日已达到拟设额度，保存后会暂停新的模型请求。</p>}
          <ModelSave config={config} patch={{ request_policy: draft }} saving={busy} setSaving={setBusy}
            cancel={() => setReview(false)} saved={next => {
              onConfig(next);
              reset();
              setNotice('已保存');
              void refreshUsage();
            }} preserve={[]} setPreserve={() => {}} />
        </> : <div className="lx-actions">
          {changed && <small className="lx-grow">有未保存的改动</small>}
          {changed && <button disabled={busy} onClick={reset}>还原</button>}
          <button className="lx-solid" disabled={!changed || busy || errors.length > 0}
            onClick={() => setReview(true)}>预览改动</button>
        </div>)}
        {notice && <div className="lx-flex" role="status">{notice === '已保存' && <CheckIcon />}{notice}</div>}
      </div>
      <aside className="rp-summary" aria-label="用量与生效范围">
        <div className="pm-panel">
          <h3>今日共享用量</h3>
          {used == null ? <p>暂时读不到用量。</p> :
            <div className="rp-count">{daily?.total_estimated && '约 '}<strong>{used.toLocaleString('zh-CN')}</strong>
              <span> / {displayCap(limit)} tokens</span></div>}
          {limit != null && limit > 0 && used != null &&
            <progress max={limit} value={Math.min(limit, used)} aria-label="今日共享用量" />}
          {exhausted && <p className="lx-warn">今日额度已用完。</p>}
          <p>含今天已移除的供应商。按请求开始时的用量判断，进行中的请求结束后可能超出额度。</p>
        </div>
        <div className="pm-panel">
          <h3>{inherited.length} 家跟随全局</h3>
          {!!inherited.length && <p>{inherited.map(p => p.provider_id).join('、')}</p>}
          {overrides.length > 0 && <h3>{overrides.length} 家单独设置</h3>}
          {overrides.map(p => <div className="rp-row" key={p.provider_id}>
            <b>{p.provider_id}</b>
            <small>首次 {p.first_response_seconds} 秒 · 整体 {p.timeout_seconds} 秒</small>
            <small>输出 {displayCap(outputCeiling(p, errors.length ? policy : draft))} · 本供应商每日 {displayCap(p.daily_token_limit)}</small>
          </div>)}
          <p>可在供应商的连接设置中单独调整。{changed && !errors.length ? '这里显示保存后的生效值。' : ''}</p>
        </div>
      </aside>
    </div>
  </section>;
}
