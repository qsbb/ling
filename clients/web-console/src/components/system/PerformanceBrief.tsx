import { useEffect, useRef, useState } from 'react';
import { ChevronIcon } from '../Icons';
import { system, type Check, type DatabaseTiming, type Timing } from './client';
import { Filters, Link, performancePath, type useRead } from './common';
import { channels, duration, inChannel, quantile, valid } from './Performance';
import './performance-brief.css';

type Channel = keyof typeof channels;
type Metric = { name: string; count: number; middle: string; high: string; trend: number[] };

function metric(name: string, values: (number | null | undefined)[]): Metric {
  const trend = values.filter(valid);
  const sorted = [...trend].sort((a, b) => a - b);
  return {
    name, trend, count: sorted.length,
    middle: sorted.length ? quantile(sorted, .5) : '—',
    high: sorted.length ? quantile(sorted, .95) : '—',
  };
}

function databaseMetric(name: string, summary: DatabaseTiming['query']): Metric {
  return {
    name, count: summary.count, trend: summary.trend_ms,
    middle: valid(summary.median_ms) ? duration(summary.median_ms) : '—',
    high: valid(summary.p95_ms) ? duration(summary.p95_ms) : '—',
  };
}

function Spark({ values, scale }: { values: number[]; scale?: number }) {
  if (values.length < 2) return null;
  const height = scale || Math.max(...values) || 1;
  const points = values.map((value, i) => [3 + i * 116 / (values.length - 1), 37 - 31 * value / height]);
  const path = 'M' + points.map(pt => pt.join(' ')).join(' L');
  return <svg viewBox="0 0 122 42" width="122" height="42" className="perf-spark" aria-hidden="true">
    <path d={path + ' L119 38 L3 38 Z'} fill="currentColor" opacity=".10" />
    <path d={path} stroke="currentColor" strokeWidth="1.8" fill="none" strokeLinejoin="round" strokeLinecap="round" />
    <circle cx="119" cy={points.at(-1)?.[1]} r="2.6" fill="currentColor" />
  </svg>;
}

function Summary({ row, caption, scale }: { row: Metric; caption: string; scale: number }) {
  const [amount, unit] = row.middle.split(' ');
  return <div className="perf-cell">
    <span>{row.name}</span>
    <strong>{amount} <small>{unit}</small></strong>
    <Spark values={row.trend} scale={scale} />
    <small>{row.count ? caption : '无有效样本'}</small>
  </div>;
}

function Table({ rows, total, label }: { rows: Metric[]; total?: number; label: string }) {
  return <table aria-label={label} className="perf-table">
    <thead><tr>
      <th scope="col">指标</th><th scope="col" className="perf-viz">从早到晚</th>
      <th scope="col">中位数</th><th scope="col">P95</th><th scope="col">有效样本</th>
    </tr></thead>
    <tbody>{rows.map(row => <tr key={row.name}>
      <th scope="row">{row.name}</th>
      <td className="perf-viz"><Spark values={row.trend} /></td>
      <td>{row.middle}</td><td>{row.high}</td>
      <td>{row.count}{total != null && ' / ' + total}</td>
    </tr>)}</tbody>
  </table>;
}

type Read<T> = ReturnType<typeof useRead<T>>;

export function PerformanceBrief({ data, readiness, database, checks, expanded }: {
  data: Read<{ items: Timing[] }>;
  readiness: Read<Awaited<ReturnType<typeof system.readiness>>>;
  database?: DatabaseTiming;
  checks: Check[];
  expanded: boolean;
}) {
  // 返回概览时恢复明细，历史状态只保存两个界面选项。
  const saved = typeof window === 'undefined' ? undefined : window.history.state?.perfBrief;
  const [channel, choose] = useState<Channel>(Object.hasOwn(channels, saved?.channel) ? saved.channel : 'all');
  const [open, toggle] = useState<boolean>(typeof saved?.open === 'boolean' ? saved.open : expanded);
  const root = useRef<HTMLElement>(null);
  const focusTable = useRef(open);
  useEffect(() => {
    window.history.replaceState({ ...window.history.state, perfBrief: { open, channel } }, '');
  }, [open, channel]);
  useEffect(() => {
    if (!focusTable.current || data.loading || readiness.loading) return;
    const id = requestAnimationFrame(() => {
      root.current?.scrollIntoView?.({ block: 'start' });
      focusTable.current = false;
    });
    return () => cancelAnimationFrame(id);
  }, [open, data.loading, readiness.loading]);

  const rows = (data.error ? [] : data.value?.items ?? []).filter(row => inChannel(row, channel))
    .sort((a, b) => Date.parse(a.created_at) - Date.parse(b.created_at));
  const wait = metric('等到回复', rows.map(row => row.reply_wait_ms));
  const first = metric('首次投递', rows.map(row => row.first_delivery_ms));
  const total = metric('整轮耗时', rows.map(row => row.total_ms));
  const model = metric('模型首正文', rows.map(row => row.ttft_ms));
  const web = channel === 'web' || (rows.length > 0 && rows.every(row => row.channel === 'web'));
  const metrics = [
    ...(web ? [] : [wait, first]), total, model,
    metric('记忆召回', rows.map(row => row.recall_ms)),
    metric('模型取流', rows.map(row => row.llm_ms)),
    ...(web ? [] : [metric('平台投递', rows.map(row => row.delivery_ms))]),
  ];
  const lead = web ? model : (wait.count || !first.count ? wait : first);
  const second = lead === wait ? first : total;
  const scale = Math.max(...lead.trend, ...second.trend, 1);
  const measure = lead === wait ? 'reply_wait_ms' : web ? 'ttft_ms' : 'first_delivery_ms';
  const note = data.error ? '耗时读取失败' : !data.value ? '读取中…' : !rows.length ? '暂无耗时样本'
    : (channel === 'all' ? '最近 ' : channels[channel] + ' · ') + rows.length + ' 条记录' + (open ? '' : ' · 中位数');

  const db = readiness.error ? undefined : readiness.value;
  const dbName = db?.pgsql ? 'PostgreSQL 数据库' : '数据库';
  const dbState = db?.db ? '可访问' : readiness.loading ? '检查中' : '未确认';
  const query = database && databaseMetric('查询耗时', database.query);
  const disk = checks.find(x => x.id === 'disk_free_gb')?.detail;
  const queue = checks.find(x => x.id === 'outbox_pending')?.detail;

  return <section ref={root} aria-label="近期性能" className={'panel perf-brief' + (open ? ' is-open' : '')}>
    <header>
      <h2>近期性能</h2>
      <span className="perf-meta">{note}</span>
      <button type="button" aria-expanded={open} aria-controls="perf-body" onClick={() => {
        focusTable.current = !open;
        toggle(!open);
      }}>
        {open ? '收起明细' : '查看明细'}<ChevronIcon size={14} />
      </button>
    </header>
    <div id="perf-body">
      {!open ? <div className="perf-cells">
        <Summary row={lead} scale={scale} caption={lead === wait ? '收到消息至首段确认'
          : lead === first ? '开始生成至首段确认' : '模型返回第一段正文'} />
        <Summary row={second} scale={scale} caption={second === first ? '开始生成至首段确认' : '本轮处理总用时'} />
        <div className="perf-cell perf-db">
          <span>{dbName}</span>
          <strong data-ok={db?.db ? 'yes' : 'no'}><i />{dbState}</strong>
          <small>{!db?.db ? (readiness.loading ? '正在检查' : '就绪检查未通过或信息不足')
            : query?.count ? '查询中位数 ' + query.middle : '暂无查询耗时'}</small>
        </div>
      </div> : <>
        <div className="perf-controls">
          <Filters label="性能表渠道" choices={channels} value={channel} set={choose} />
          {rows.length > 0 && <Link to={performancePath + '&channel=' + channel + '&measure=' + measure}>查看轮次趋势 →</Link>}
        </div>
        {rows.length ? <>
          <Table rows={metrics} total={rows.length} label="回复阶段耗时" />
          <div className="perf-hint">
            {web ? <p>Web 对话没有平台分段回执。模型首正文表示模型开始输出。</p> : <>
              <p>等到回复从收到消息算到平台确认首段，包含生成前的等待。首次投递从开始生成算起，首段确认不代表对方已读。</p>
              <p>只统计能对应来信和回执的等待时间。Web 对话、合并来信和未确认的投递不计入这一项。</p>
            </>}
            <p>P95 表示约 95% 的样本在这个时间内完成。少于 20 条时取最慢一次。各阶段可能重叠。</p>
          </div>
        </> : <p className="perf-hint">{data.error ? '暂时无法读取耗时记录，可用页面顶部的刷新重试。'
          : data.loading ? '正在读取耗时…' : '当前没有匹配的耗时记录。'}</p>}
        <div className="perf-db-head">
          <h3>{dbName}</h3><span data-ok={db?.db ? 'yes' : 'no'}><i />{dbState}</span>
          <small>当前 API 进程 · 全部渠道</small>
        </div>
        {!db?.db ? <p className="perf-hint">{readiness.loading ? '正在检查数据库…'
          : '未取得明确的数据库检查结果，请刷新后重试。仅凭就绪检查失败无法确定故障原因。'}</p>
          : database && query ? <>
            <Table rows={[query, databaseMetric('获取连接', database.acquire)]} label="数据库耗时" />
            <p className="perf-hint">各取最近 200 次成功操作，折线为分组中位数。获取连接含排队、建连和可用性检查，查询耗时包含读写语句。独立后台进程不计入。</p>
          </> : <p className="perf-hint">数据库可访问，暂未取得独立的耗时统计。</p>}
        {(disk || queue) && <div className="perf-sys">
          {disk && <span>数据盘可用空间 <strong>{disk}</strong></span>}
          {queue && <span>后台处理积压 <strong>{queue}</strong></span>}
          <Link to="/settings/maintenance">系统检查 →</Link>
        </div>}
      </>}
    </div>
  </section>;
}
