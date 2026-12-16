import type { ProfileUsage, ProviderUsage } from '../../types';
import { roleName } from './distribution';

type Row = ProviderUsage | ProfileUsage;
const format = (n: number) => n.toLocaleString('zh-CN');
const percent = new Intl.NumberFormat('zh-CN', { style: 'percent', maximumFractionDigits: 2 });
export const cacheRate = (ratio: number | null | undefined) => ratio == null ? '—' : percent.format(ratio);
const tokens = (row: Row) => 'used_tokens' in row ? row.used_tokens : row.tokens;

export function usageTotal(rows: Row[]) {
  // 供应商和职责是同一批请求的两种分组。只合并同一组的原始计数，避免平均百分比。
  const inputs = rows.reduce((sum, row) => sum + (row.cache_input_tokens ?? 0), 0);
  const cached = rows.reduce((sum, row) => sum + (row.cached_tokens ?? 0), 0);
  return {
    calls: rows.some(row => row.calls != null) ? rows.reduce((sum, row) => sum + (row.calls ?? 0), 0) : null,
    tokens: rows.reduce((sum, row) => sum + tokens(row), 0),
    estimated: rows.some(row => row.estimated),
    cache_hit_ratio: inputs > 0 ? cached / inputs : null,
  };
}

export function UsageSummary({ rows }: { rows: Row[] }) {
  if (!rows.length) return <>今日用量</>;
  const total = usageTotal(rows);
  return <span className="lx-usage-summary">
    <span>今日{total.calls != null && ` ${format(total.calls)} 次`}</span>
    <span>{total.estimated && '约 '}{format(total.tokens)} tokens</span>
    {total.calls != null && <span>缓存命中率 {cacheRate(total.cache_hit_ratio)}</span>}
  </span>;
}

function UsageTable({ label, rows }: { label: string; rows: [string, Row][] }) {
  return <table className="lx-usage" aria-label={label}>
    <thead><tr>
      <th scope="col">{label}</th><th scope="col">调用次数</th>
      <th scope="col">Tokens</th><th scope="col">缓存命中率</th>
    </tr></thead>
    <tbody>{rows.map(([name, row]) => <tr key={name}>
      <th scope="row">{'profile' in row ? roleName(row.profile) : name}</th>
      <td>{row.calls == null ? '—' : format(row.calls)}</td>
      <td>{row.estimated && '约 '}{format(tokens(row))}</td>
      <td>{cacheRate(row.cache_hit_ratio)}</td>
    </tr>)}</tbody>
  </table>;
}

export function UsageDetails({ usage, profiles }: {
  usage: Record<string, ProviderUsage>;
  profiles: ProfileUsage[] | null;
}) {
  const providers = Object.entries(usage);
  if (!providers.length && !profiles?.length) {
    return <p className="lx-empty">{profiles == null ? '暂时无法读取今日用量' : '暂无用量记录'}</p>;
  }
  return <>
    {!!providers.length && <UsageTable label="供应商" rows={providers} />}
    {!!profiles?.length && <UsageTable label="职责" rows={profiles.map(row => [row.profile, row])} />}
    <small>命中率只统计有缓存回执的输入，缺少数据时显示「—」。</small>
  </>;
}
