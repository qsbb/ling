import React, { useEffect, useState } from 'react';
import { api } from '../api';
import type { TurnTelemetryResponse } from '../types';

export function TurnTelemetryPanel(): React.ReactElement | null {
  const [data, setData] = useState<TurnTelemetryResponse | null>(null);

  useEffect(() => {
    const controller = new AbortController();
    api.turnTelemetry(20, controller.signal).then(setData).catch(() => undefined);
    return () => controller.abort();
  }, []);

  if (!data) return null;
  const s = data.summary;

  return (
    <section className="panel mem-section" data-testid="turn-telemetry-panel" style={{ marginBottom: 14 }}>
      <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: 8 }}>
        <h2>轮次耗时与 Prompt Cache 观测</h2>
        <span className="mem-core-item__meta">最近 {s.total_turns} 轮</span>
      </div>
      <div className="mem-debug__funnel">
        <div className="mem-debug__metric-group">
          <div className="mem-debug__metric-title">平均阶段耗时</div>
          <div className="mem-debug__metric-row">
            <span>总计 <strong>{s.avg_total_ms.toFixed(0)}ms</strong></span>
            <span>召回 <strong>{s.avg_recall_ms.toFixed(0)}ms</strong></span>
            <span>LLM <strong>{s.avg_llm_ms.toFixed(0)}ms</strong></span>
          </div>
        </div>
        <div className="mem-debug__metric-group">
          <div className="mem-debug__metric-title">Token 与缓存命中</div>
          <div className="mem-debug__metric-row">
            <span>输入 <strong>{s.total_prompt_tokens}</strong></span>
            <span>输出 <strong>{s.total_completion_tokens}</strong></span>
            <span>Prompt Cache 命中 <strong>{(s.avg_cache_hit_ratio * 100).toFixed(1)}%</strong></span>
          </div>
        </div>
      </div>
    </section>
  );
}
