import type { ModelRequestPolicy } from '../../types';
import { LimitField } from './shared';

type Props = {
  value: ModelRequestPolicy;
  change: (patch: Partial<ModelRequestPolicy>) => void;
  local?: boolean;
};

export function RequestFields({ value, change, local }: Props) {
  function wait(key: 'first_response_seconds' | 'timeout_seconds', label: string) {
    const seconds = value[key];
    return <label className="ms-field">
      <span className="ms-field__label">{label}（秒）</span>
      <input className="ms-input" type="number" min={1} max={600} step="any" inputMode="decimal"
        value={Number.isFinite(seconds) ? seconds : ''}
        onChange={e => change({ [key]: e.target.valueAsNumber })} />
    </label>;
  }
  return <div className="rp-fields">
    <div className="rp-pair">
      {wait('first_response_seconds', '首次有效响应')}
      {wait('timeout_seconds', '整体请求')}
    </div>
    {!local && <p>正文、有效推理进度或工具调用都算响应。空包和心跳不算。重试和备用模型共用整体时间。</p>}
    <div className="rp-pair">
      <LimitField placeholder="不限" label="单次输出上限（tokens）" value={value.max_output_tokens}
        onChange={n => change({ max_output_tokens: n === -1 ? null : n })} />
      <LimitField placeholder="不限" label={local ? '本供应商每日额度（tokens）' : '每日共享额度（tokens）'}
        value={value.daily_token_limit}
        onChange={n => change({ daily_token_limit: n === -1 ? null : n })} />
    </div>
    <p>{local ? '留空不额外限制。仍遵守全局额度和模型上限。' :
      'Token 留空表示不加全局限制。模型能力、可用上下文和单家供应商的限制仍然生效。'}</p>
  </div>;
}
