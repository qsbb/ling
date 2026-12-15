import { useLayoutEffect, useRef, useState } from 'react';
import { api } from '../../api';
import type { ProbeResult, ProviderDraftInput, ProviderView } from '../../types';
import { catalogCapabilities, providerEquals } from './shared';

type Result = ProbeResult | null | undefined;
const probeKey = (id: string, model?: string) => JSON.stringify([id, model]);

export function supportsProbe(p: ProviderDraftInput) {
  return catalogCapabilities(p).some(c => c === 'chat' || c === 'asr');
}

export function probeOutcome(probe: ProbeResult) {
  if (probe.status) return probe.status;
  if (probe.ok) return 'available';
  return /timeout|超时/i.test(probe.detail) ? 'inconclusive' : 'unavailable';
}

// 上游文本可能含请求头、凭据或整段回包。只展示可识别的原因。
export function probeAdvice(probe: ProbeResult) {
  if (/上下文窗口不足/.test(probe.detail)) return '上下文窗口不足，请检查型号设置';
  if (/401|403|鉴权|密钥|认证|unauthorized|forbidden/i.test(probe.detail)) return '请检查密钥和访问权限';
  if (/429|限流|额度/.test(probe.detail)) return '请检查额度或稍后重试';
  if (/timeout|超时/i.test(probe.detail)) return '请求超时，请检查网络';
  if (/404|不存在/.test(probe.detail)) return '请检查服务地址和型号';
  return '请检查连接、协议和授权后重试';
}

export function ProbeStatus({ probe, model = false }: { probe: Result; model?: boolean }) {
  if (!probe) return <small>{probe === null ? '检查中…' : '未探测'}</small>;
  const ok = probeOutcome(probe) === 'available';
  const stamp = probe.checked_at ? new Date(probe.checked_at).toLocaleTimeString('zh-CN', { hour12: false }) : '';
  return <small className={ok ? 'pm-ok' : 'lx-warn'} role="status">
    {ok ? (model ? '可用' : '已连通') : (probeOutcome(probe) === 'inconclusive' ? '未确认' : model ? '不可用' : '连接失败')}
    {stamp && ' · ' + stamp} · {probe.latency_ms} ms{!ok && ' · ' + probeAdvice(probe)}
  </small>;
}

export function useProviderProbes(providers: ProviderView[]) {
  const [results, setResults] = useState(new Map<string, ProbeResult | null>());
  const [running, setRunning] = useState(false);
  const [summary, setSummary] = useState('');
  const previous = useRef(providers);
  const generation = useRef(0);
  const requests = useRef(new Set<string>());

  // 结果跟随保存的目标。换密钥或改连接时连同排队中的旧批次一并作废。
  function invalidate(id: string) {
    generation.current++;
    setRunning(false);
    setSummary('');
    setResults(old => new Map([...old].filter(([key, value]) => JSON.parse(key)[0] !== id && value !== null)));
    requests.current.clear();
  }
  useLayoutEffect(() => {
    for (const p of previous.current) {
      const next = providers.find(n => n.provider_id === p.provider_id);
      if (!next || !providerEquals(p, next) || p.secret_fingerprint !== next.secret_fingerprint) invalidate(p.provider_id);
    }
    previous.current = providers;
  }, [providers]);
  useLayoutEffect(() => () => { generation.current++; }, []);

  const result = (id: string, model?: string) => results.get(probeKey(id, model));
  async function run(id: string, model?: string) {
    const key = probeKey(id, model);
    if (requests.current.has(key)) return;
    if (!model) setSummary('');
    const token = generation.current;
    requests.current.add(key);
    setResults(old => new Map(old).set(key, null));
    const start = performance.now();
    let data: ProbeResult;
    try {
      data = model ? await api.probeProviderModel(id, model) : await api.probeProvider(id);
      if (data.provider_id !== id || (model && data.model_id && data.model_id !== model)) throw new Error();
    } catch {
      data = { provider_id: id, status: 'inconclusive', ok: false, models: [], detail: '',
        latency_ms: Math.round(performance.now() - start) };
    }
    if (token !== generation.current) return;
    requests.current.delete(key);
    const safe = { ...data, checked_at: data.checked_at || new Date().toISOString() };
    setResults(old => new Map(old).set(key, safe));
    return safe;
  }

  const targets = providers.filter(p => p.enabled && supportsProbe(p));
  const disabled = providers.filter(p => !p.enabled).length;
  const skipped = '跳过 ' + disabled + ' 家已停用、' + (providers.length - disabled - targets.length) + ' 家协议不支持';
  async function batch() {
    if (running || requests.current.size || !targets.length || !window.confirm(
      '探测全部 ' + targets.length + ' 家已保存且启用的连接，包含搜索结果外的供应商。' + skipped + '。请求可能计费，继续吗？')) return;
    const token = generation.current;
    const counts = { available: 0, unavailable: 0, inconclusive: 0 };
    setRunning(true);
    setSummary('');
    const queue = [...targets];
    async function worker() {
      while (token === generation.current && queue.length) {
        const data = await run(queue.shift()!.provider_id);
        if (data) counts[probeOutcome(data)]++;
      }
    }
    await Promise.all(Array.from({ length: Math.min(3, targets.length) }, worker));
    if (token !== generation.current) return;
    setRunning(false);
    setSummary('可达 ' + counts.available + ' · 失败 ' + counts.unavailable + ' · 未确认 ' + counts.inconclusive + ' · ' + skipped);
  }
  return { run, result, invalidate, batch, running, summary, skipped, eligible: targets.length > 0,
    busy: running || [...results.values()].includes(null) };
}

export type Probes = ReturnType<typeof useProviderProbes>;
