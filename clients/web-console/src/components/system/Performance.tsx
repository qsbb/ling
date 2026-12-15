import { useCallback, useState } from 'react';
import { formatLogTime } from '../../logs/model';
import { callsPath } from './ModelCalls';
import { system, type Timing } from './client';
import { channelText, dateText, eventsPath, Filters, Header, Link, requestsPath, Notice, performancePath, shortId, Split, useRead } from './common';

const channels = { all: '全部渠道', qq: 'QQ', web: 'Web 对话' };
const measures = { first_delivery_ms: '首次投递', total_ms: '整轮耗时', ttft_ms: '模型首正文' };
const components = {
  recall_ms: '记忆召回', compile_ms: '上下文（含召回）', llm_ms: '模型取流',
  floor_wait_ms: '等待发言权', delivery_ms: '平台投递',
};

function valid(ms: number | null): ms is number {
  return ms !== null && Number.isFinite(ms) && ms >= 0;
}

function duration(ms: number | null) {
  if (!valid(ms)) return '未记录';
  return ms < 1000 ? ms.toLocaleString() + ' ms' : (ms / 1000).toLocaleString(undefined, { maximumFractionDigits: 2 }) + ' 秒';
}

function quantile(sorted: number[], portion: number) {
  return duration(sorted[Math.ceil(sorted.length * portion) - 1] ?? null);
}

function sampleId(sample: Timing) {
  return JSON.stringify([sample.turn_id, sample.attempt, sample.created_at]);
}

function Breakdown({ sample }: { sample: Timing }) {
  const phases = (Object.keys(components) as (keyof typeof components)[]).map((key) => ({
    key, name: components[key], amount: sample[key],
  }));
  const max = Math.max(0, ...phases.map(({ amount }) => valid(amount) ? amount : 0));
  return <>
    <h2>{channelText(sample.channel)} · {dateText(sample.created_at)}</h2>
    <code>{sample.turn_id}</code>
    <div className="sys-measures">
      {(Object.keys(measures) as (keyof typeof measures)[]).map((key) =>
        <div key={key}>{measures[key]}<strong>{duration(sample[key])}</strong></div>)}
    </div>
    <h3>各阶段耗时</h3>
    <dl className="sys-bars">{phases.map(({ key, name, amount }) =>
      <div key={key}><dt>{name}</dt>
        <dd>{valid(amount) && <i style={{ width: (max > 0 ? amount * 100 / max : 0) + '%' }} />}</dd>
        <dd>{duration(amount)}</dd></div>)}
    </dl>
    <small>阶段可能重叠，不能直接相加。首次投递、最近成功回执均从生成开始计时。</small>
    <dl className="sys-facts">
      <dt>尝试序号</dt><dd>{sample.attempt ?? '未记录'}</dd>
      <dt>首正文入队</dt><dd>{duration(sample.first_delta_ms)}</dd>
      <dt>最近成功回执</dt><dd>{duration(sample.last_delivery_ms)}</dd>
      <dt>确认分段</dt><dd>{sample.parts_sent ?? '未知'} / {sample.parts_total ?? '未知'}</dd>
      <dt>模型</dt><dd>{sample.model_id || '未记录'}</dd>
      <dt>召回状态</dt><dd>{sample.recall_status || '未记录'}</dd>
      <dt>投递状态</dt><dd>{sample.delivery_status || '未记录'}</dd>
    </dl>
    <Link to={callsPath + '&reference=' + encodeURIComponent(sample.turn_id) +
      (sample.attempt == null ? '' : '&attempt=' + sample.attempt)}>查看本次模型调用 →</Link>
    <Link to={requestsPath + '&turn_id=' + encodeURIComponent(sample.turn_id)}>本轮调用记录 →</Link>
    <Link to={eventsPath + '&turn_id=' + encodeURIComponent(sample.turn_id)}>关联日志 →</Link>
  </>;
}

export function Performance({ turn }: { turn: string }) {
  const read = useCallback((signal: AbortSignal) => system.performance(signal, turn), [turn]);
  const source = useRead(read);
  const [channel, setChannel] = useState<keyof typeof channels>('all');
  const [measure, setMeasure] = useState<keyof typeof measures>('total_ms');
  const [picked, pick] = useState('');
  const samples = (source.value?.items ?? []).filter((sample) => (!turn || sample.turn_id === turn) &&
    (channel === 'all' || (channel === 'qq' ? ['onebot', 'qqbot', 'qq'].includes(sample.channel) : sample.channel === 'web')))
    .sort((a, b) => Date.parse(b.created_at) - Date.parse(a.created_at));
  const amounts = samples.map((item) => item[measure]).filter(valid).sort((a, b) => a - b);
  const max = Math.max(1, ...amounts);
  const active = samples.find((item) => sampleId(item) === picked) ?? samples[0];
  return <>
    <Header title="回复性能" source={source}>{turn && <Link to={performancePath}>全部轮次</Link>}</Header>
    <Notice {...source} />
    {!turn && source.value && <>
      <div className="sys-controls">
        <Filters label="渠道" choices={channels} value={channel} set={(key) => { setChannel(key); pick(''); }} />
        <Filters label="趋势指标" choices={measures} value={measure} set={setMeasure} />
      </div>
      <section className="panel sys-trend">
        <div className="sys-header">
          <h2>{measures[measure]}趋势</h2>
          <div className="sys-actions">
            <span>中位数 <strong>{quantile(amounts, 0.5)}</strong></span>
            <span>P95 <strong>{quantile(amounts, 0.95)}</strong></span>
          </div>
        </div>
        {!!samples.length && <div className="sys-chart" role="group" aria-label="按时间选择轮次">
          {samples.slice().reverse().map((item) => {
            const ms = item[measure];
            const label = formatLogTime(item.created_at) + ' · ' + duration(ms);
            return <button key={sampleId(item)} aria-label={label} title={label} aria-pressed={item === active}
              onClick={() => pick(sampleId(item))}>
              <i style={{ height: (valid(ms) ? Math.max(1, ms * 100 / max) : 0) + '%' }} />
            </button>;
          })}
        </div>}
        <small>从早到晚 · 有效样本 {amounts.length} / {samples.length} · 未记录的数值不计入统计</small>
      </section>
    </>}
    {active ? turn && samples.length === 1 ? <section className="panel sys-detail"><Breakdown sample={active} /></section> :
      <Split focused={!!picked} back={() => pick('')} list={<>
        <small>最近轮次 · {measures[measure]}</small>
        {samples.map((item) => <button className="sys-row" key={sampleId(item)} aria-pressed={active === item}
          onClick={() => pick(sampleId(item))}>
          <span><strong>{channelText(item.channel)}</strong><time>{formatLogTime(item.created_at)}</time></span>
          <span><code>{shortId(item.turn_id)}{item.attempt == null ? '' : ' · #' + item.attempt}</code><span>{duration(item[measure])}</span></span>
        </button>)}
      </>} detail={<Breakdown sample={active} />} />
      : source.value && <p>没有匹配的轮次样本。</p>}
  </>;
}
