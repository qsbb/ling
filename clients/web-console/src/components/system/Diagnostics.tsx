import { Fragment, useCallback, useEffect, useRef, useState } from 'react';
import { ChevronIcon } from '../Icons';
import { copyPlainText } from '../../clipboard';
import { navigate } from '../../route';
import { system, type Diagnostic, type DiagnosticPage, type DiagnosticView } from './client';
import {
  dateText, failure, Header, historyPath, incidentsPath, jobsPath, Link,
  messagesPath, Notice, performancePath, requestsPath, shortId, RecordTabs, Split, useRead,
} from './common';
import { callsPath } from './ModelCalls';

const paths = { calls: requestsPath, tasks: jobsPath, incidents: incidentsPath, events: historyPath };
const titles = { calls: '调用记录', tasks: '后台运行记录', incidents: '事件日志', events: '事件日志' };
const domains: Record<string, string> = {
  model: '模型', tool: '工具', speech: '语音', media: '多媒体', memory: '记忆与检索', platform: '平台',
  task: '任务', service: '服务运行', maintenance: '维护更新', activity: '自主活动', dialogue: '对话', api: '接口',
};
const outcomes: Record<string, string> = {
  observed: '已记录', failed: '失败', unknown: '结果未知', denied: '未获准', skipped: '已跳过', degraded: '已降级',
  retrying: '等待重试', recovered: '已恢复', partial: '部分完成', cancelled: '已取消',
  waiting: '等待中', queued: '已排队', started: '已开始', running: '运行中', succeeded: '成功',
};
const levels: Record<string, string> = { info: '信息', warning: '警告', error: '错误' };
const ids = {
  operation_id: '操作编号', run_id: '运行编号', call_id: '调用编号',
  turn_id: '轮次编号', entry_id: '消息记录编号', trace_id: '追踪编号', media_id: '媒体编号',
};
const advanced = {
  http_status: 'HTTP 状态码', stage: '阶段', profile: '配置', service_instance_id: '进程实例',
  event_id: '事件编号', request_id: '请求编号', attempt_id: '尝试编号', connection_id: '连接编号',
  code: '错误码', action: '操作名称', task: '任务名称', instance_id: '实例编号',
  model_id: '模型编号', provider_id: '供应商编号', ...ids,
};
const filterKeys = ['since', 'until', 'service', 'domain', 'outcome', 'level', 'q', ...Object.keys(advanced), 'group'];
const filterNames: Record<string, string> = { group:'异常组', level: '最低级别', service:'服务', domain:'能力', since:'从', until:'至', ...advanced };
const service = (row: Diagnostic) => row.process === 'api' ? 'API' : row.process === 'worker' ? 'Worker' : row.process;
const domain = (row: Diagnostic) => domains[row.domain] ?? row.domain;
const outcome = (row: Diagnostic) => outcomes[row.outcome] ?? row.outcome;
const scope = (row: Diagnostic) => [row.model_id, row.provider_id, row.task, row.instance_id].filter(Boolean).join(' · ');
function duration(ms: number) {
  return ms < 1000 ? ms.toLocaleString() + ' ms' : (ms / 1000).toLocaleString() + ' 秒';
}

function tag(row: Diagnostic) {
  if (row.outcome === 'recovered' || row.outcome === 'succeeded') return 'ok';
  if (row.outcome === 'failed' || row.level === 'error') return 'failed';
  if (['denied', 'degraded', 'partial', 'retrying', 'unknown'].includes(row.outcome) || row.level === 'warning') return 'warning';
}

function destination(path: string, params: Record<string, string>) {
  const search = new URLSearchParams(Object.entries(params).filter(([, value]) => value));
  return path + (search.size ? '&' + search : '');
}

function useRecords(query: Record<string, string>) {
  const signature = new URLSearchParams(query).toString();
  return useRead(useCallback((signal) =>
    system.diagnostics(signal, Object.fromEntries(new URLSearchParams(signature))), [signature]));
}

function localTime(input?: string) {
  if (!input || isNaN(Date.parse(input))) return '';
  const date = new Date(input);
  return new Date(date.getTime() - date.getTimezoneOffset() * 60000).toISOString().slice(0, 19);
}

function Select({ name, label, values, selected }: {
  name: string; label: string; values: Record<string, string>; selected?: string;
}) {
  return <select name={name} aria-label={label} defaultValue={selected}>
    <option value="">全部{label}</option>
    {Object.entries(values).map(([key, value]) => <option key={key} value={key}>{value}</option>)}
  </select>;
}

function Search({ path, filters }: { path: string; filters: Record<string, string> }) {
  const [invalid, setInvalid] = useState(false);
  const [more, show] = useState(false);
  const active = Object.entries(filters).filter(([key]) => key in filterNames);
  const [used, changeKeys] = useState(() => Object.keys(filters).filter(key => key in advanced));
  const [draft, setDraft] = useState(false);
  const field = (key: string) => advanced[key as keyof typeof advanced];
  const label = (key: string, value: string) => key === 'domain' ? domains[value] : key === 'level' ? levels[value] :
    key === 'since' || key === 'until' ? dateText(value) : shortId(value);
  return <form className="sys-controls diag-query" autoComplete="off" onChange={()=>setDraft(true)} onSubmit={e => {
    e.preventDefault();
    const query: Record<string, string> = {};
    for (const [key, input] of new FormData(e.currentTarget)) {
      const value = String(input).trim();
      if (value) query[key] = ['since', 'until'].includes(key) ? new Date(value).toISOString() : value;
    }
    const preset = (e.nativeEvent as SubmitEvent).submitter?.getAttribute('data-hours');
    if (preset) {
      query.since = new Date(Date.now() - Number(preset) * 3600000).toISOString();
      delete query.until;
    }
    if (query.since && query.until && query.since >= query.until) {
      show(true); setInvalid(true);
      return;
    }
    setInvalid(false);
    navigate(destination(path, query));
  }}>
    {filters.group && <input type="hidden" name="group" value={filters.group}/>}
    <div className="diag-quick">
      <input type="search" aria-label="关键词" name="q" maxLength={128} defaultValue={filters.q} placeholder="搜索事件、任务或编号" />
      <Select name="outcome" label="结果" values={outcomes} selected={filters.outcome} />
      <button type="button" className="btn" aria-expanded={more} onClick={()=>show(!more)}>{more?'收起筛选':'更多筛选'}</button>
      <button type="submit" className="btn sys-submit">查询</button>
      {(draft || !!Object.keys(filters).length || !!used.length) && <button className="ghost-button" type="reset" onClick={()=>{
        if (Object.keys(filters).length) navigate(path);
        show(false);changeKeys([]);setDraft(false);setInvalid(false);
      }}>重置</button>}
    </div>
    {!more && !!active.length && <div className="sys-actions diag-active">
      {active.map(([key,value])=><Link key={key} to={destination(path,{...filters,[key]:''})}>
        {filterNames[key]} · {label(key,value)} ×
      </Link>)}
    </div>}
    <div className="diag-more" hidden={!more}>
      <div className="sys-actions">
        <Select name="service" label="服务" values={{api:'API',worker:'Worker'}} selected={filters.service}/>
        <Select name="domain" label="能力" values={domains} selected={filters.domain}/>
        <Select name="level" label="级别" values={{info:'信息及以上',warning:'警告及以上',error:'错误'}} selected={filters.level}/>
      </div>
      <div className="sys-actions diag-time">
        {(['since','until'] as const).map(name=><label key={name}>{name==='since'?'从':'至'}
          <input type="datetime-local" name={name} step="1" defaultValue={localTime(filters[name])}/>
        </label>)}
        {[[1,'近 1 小时'],[24,'近 24 小时'],[168,'近 7 天']].map(([hours,text])=>
          <button key={hours} type="submit" data-hours={hours} className="sys-link">{text}</button>)}
      </div>
      <div className="sys-actions">
        {used.map(key=><label className="sys-pair" key={key}>
          <input type="search" name={key} defaultValue={filters[key]} aria-label={field(key)} maxLength={128} placeholder={field(key)}/>
          <button type="button" className="ghost-button" aria-label={'去掉'+field(key)}
            onClick={()=>{setDraft(true);changeKeys(used.filter(item=>item!==key));}}>×</button>
        </label>)}
        {used.length<Object.keys(advanced).length && <select value="" aria-label="添加精确条件"
          onChange={e=>changeKeys([...used,e.target.value])}>
          <option value="" disabled>＋ 编号或其他条件</option>
          {Object.entries({
            '关联编号': Object.keys(ids), '请求与进程': ['event_id','request_id','attempt_id','connection_id','service_instance_id','instance_id'],
            '状态与阶段': ['http_status','stage','action','task','code'], '模型与供应商': ['provider_id','model_id','profile'],
          }).map(([group,fields]) => fields.every(key=>used.includes(key)) ? null :
            <optgroup key={group} label={group}>{fields.filter(key=>!used.includes(key)).map(key=>
              <option key={key} value={key}>{field(key)}</option>)}</optgroup>)}
        </select>}
      </div>
    </div>
    {draft && !more && <small>筛选已修改，点击查询后生效。</small>}
    {more && filters.group && <Link to={destination(path,{...filters,group:''})}>仅看同类异常 · {shortId(filters.group)} ×</Link>}
    {invalid && <p className="sys-alert" role="alert">结束时间应晚于开始时间。</p>}
  </form>;
}

function facts(row: Diagnostic) {
  const entries: [string, string][] = [];
  const add = (label: string, value: string | number | boolean | undefined, unit = '') => {
    if (value != null && value !== '') entries.push([label, typeof value === 'boolean' ? value ? '是' : '否' : value + unit]);
  };
  add('阶段', row.stage);
  add('错误码', row.code);
  add('HTTP 状态', row.http_status);
  add('任务', row.task);
  add('供应商', row.provider_id);
  add('模型', row.model_id);
  add('配置', row.profile);
  add('实例', row.instance_id);
  add('会话类型', row.is_group == null ? undefined : row.is_group ? '群聊' : '私聊');
  add('已调用', row.called);
  add('已执行', row.executed);
  if (row.duration_ms != null) add('耗时', duration(row.duration_ms));
  if (row.timeout_ms != null) add('超时上限', duration(row.timeout_ms));
  add('输出', row.output_chars, ' 字');
  add('已发分段', row.parts_sent);
  add('分段总数', row.parts_total);
  add('数量', row.count);
  add('尝试序号', row.attempt);
  add('使用备用', row.fallback);
  if (row.download_recovered_at) add('重新下载成功', dateText(row.download_recovered_at));
  else {
    add('允许重试', row.retryable);
    if (row.next_retry_at) add('下次重试', dateText(row.next_retry_at));
  }
  return entries;
}

// Only copy display facts. Never serialize an event, a raw response or the browser URL to the clipboard.
function Summary({ row }: { row: Diagnostic }) {
  const [result, setResult] = useState('');
  const copy = async () => {
    const { timestamp, message, advice, http_status, code, duration_ms, output_chars, parts_sent, next_retry_at } = row;
    const status = row.download_recovered_at ? '重新下载成功 ' + row.download_recovered_at
      : next_retry_at && '下次重试 ' + next_retry_at;
    const text = [timestamp, [service(row), domain(row), outcome(row)].join(' · '), message,
      code, http_status != null && 'HTTP ' + http_status, duration_ms != null && duration(duration_ms),
      output_chars != null && output_chars + ' 字', parts_sent != null && '已发送 ' + parts_sent + ' 段',
      status, advice].filter(Boolean).join('\n');
    setResult(await copyPlainText(text) ? '已复制' : '未能复制，请手动选择摘要。');
  };
  return <div className="sys-actions"><button type="button" className="button button--small" onClick={copy}>复制脱敏摘要</button>
    {result && <small role="status">{result}</small>}</div>;
}

function Detail({ row, filters }: { row: Diagnostic; filters: Record<string, string> }) {
  const technical = { ...ids, action: '操作名称', event_id: '事件编号', request_id: '请求编号',
    attempt_id: '尝试编号', service_instance_id: '进程实例', connection_id: '连接编号', revision: '修订号' };
  return <>
    <header className="sys-header">
      <h2>{domain(row)} · {service(row)}</h2>
      <span className="sys-tag" data-state={tag(row)}>{outcome(row)}</span>
    </header>
    {row.group && <div className="sys-plan">
      <h3>共 {row.occurrences} 次 · 涉及 {row.affected} 个操作</h3>
      {row.first_at && <small>首次 {dateText(row.first_at)}</small>}
      <Link to={destination(historyPath, { ...filters, group: row.group })}>逐次查看证据 →</Link>
    </div>}
    <small>{row.group ? '最近一次 · ' : ''}{dateText(row.timestamp)} · {levels[row.level] ?? row.level}</small>
    <strong>{row.message}</strong>
    {row.advice && <div className="sys-plan"><h3>下一步</h3><p>{row.advice}</p></div>}
    <dl className="sys-facts">
      {facts(row).map(([label, value]) => <Fragment key={label}><dt>{label}</dt><dd>{value}</dd></Fragment>)}
    </dl>
    {row.action !== 'http' && row.http_status != null && row.http_status >= 400 &&
      <small>这是 Ling 收到的响应。请求编号仅在本地有效，请按时间和调用目标向网关核对。</small>}
    <div className="sys-actions sys-divider">
      {row.operation_id && !filters.operation_id && <Link to={destination(historyPath, { operation_id: row.operation_id })}>本次操作记录 →</Link>}
      {row.run_id && !filters.run_id && <Link to={destination(historyPath, { run_id: row.run_id })}>同次运行 →</Link>}
      {row.call_id && !filters.call_id && <Link to={destination(historyPath, { call_id: row.call_id })}>同次调用 →</Link>}
      {row.media_id && !filters.media_id && <Link to={destination(historyPath, { media_id: row.media_id })}>同一媒体 →</Link>}
      {row.entry_id && <Link to={destination(messagesPath, { entry: row.entry_id })}>消息排查 →</Link>}
      {row.turn_id && <Link to={destination(performancePath, { turn_id: row.turn_id })}>回复耗时 →</Link>}
      {row.turn_id && row.domain === 'model' && <Link to={destination(callsPath, { reference: row.turn_id })}>查看模型选择 →</Link>}
    </div>
    <details className="diag-technical">
      <summary>技术编号</summary>
      <dl className="sys-facts">
        {Object.entries(technical).map(([key, label]) => {
          const value = row[key as keyof Diagnostic];
          return value == null ? null : <Fragment key={key}><dt>{label}</dt><dd><code>{String(value)}</code></dd></Fragment>;
        })}
      </dl>
    </details>
    <Summary row={row} />
  </>;
}

// Preserve per-export aliases so that several events can still be joined. Never append the source page.
const exportFields = new Set([
  ...Object.keys(ids), 'event_id', 'attempt_id', 'request_id', 'connection_id', 'service_instance_id', 'provider_id',
  'model_id', 'instance_id', 'group', 'timestamp', 'process', 'domain', 'action', 'level', 'message', 'outcome',
  'stage', 'code', 'http_status', 'duration_ms', 'timeout_ms', 'output_chars', 'attempt', 'retryable', 'fallback',
  'called', 'executed', 'revision', 'count', 'parts_total', 'parts_sent', 'first_at', 'occurrences', 'affected',
  'next_retry_at', 'download_recovered_at', 'advice',
]);

function Download({ query }: { query: Record<string, string> }) {
  const controller = useRef<AbortController | null>(null);
  const [state, setState] = useState('');
  useEffect(() => () => controller.current?.abort(), []);
  async function download() {
    if (controller.current) return;
    const active = controller.current = new AbortController();
    setState('正在导出…');
    try {
      const response = await system.exportDiagnostics(active.signal, query);
      if (active.signal.aborted) return;
      const { gap, before, oldest, latest } = response;
      const items = response.items.map(row => Object.fromEntries(Object.entries(row)
        .filter(([key]) => !row.download_recovered_at || (key !== 'next_retry_at' && key !== 'retryable'))
        .filter(([key, value]) => exportFields.has(key) && ['string', 'number', 'boolean'].includes(typeof value))));
      const file = new Blob([JSON.stringify({ gap, before, oldest, latest, items }, null, 2)], { type: 'application/json' });
      const anchor = document.createElement('a');
      anchor.href = URL.createObjectURL(file);
      anchor.download = 'ling-diagnostics.json';
      anchor.click();
      setTimeout(() => URL.revokeObjectURL(anchor.href), 1000);
      setState('已生成 ' + items.length + ' 条');
    } catch (error) {
      if (!active.signal.aborted) setState(failure(error));
    } finally {
      controller.current = null;
    }
  }
  return <>{state && <small role="status">{state}</small>}
    <button className="button button--small" disabled={!!controller.current} onClick={download}>导出本页脱敏记录</button></>;
}

function Gap({ page }: { page: DiagnosticPage }) {
  return page.gap ? <p role="alert" className="sys-alert">记录存在缺口。未找到结束记录时，无法判断是否恢复。</p> : null;
}

function recentRows(items: Diagnostic[]) {
  // Each row represents the latest occurrence of one historical group. Join
  // only its latest run, preserving independent counts and both drill-downs.
  const paired = new Map<Diagnostic, Diagnostic>();
  const hidden = new Set<Diagnostic>();
  for (const batch of items) {
    if (batch.domain !== 'media' || batch.action !== 'media_describe' || !batch.run_id ||
        batch.outcome !== 'failed' || batch.code) continue;
    const download = items.find(row => row.domain === 'media' && row.action === 'download' &&
      row.outcome === 'failed' && row.run_id === batch.run_id && row.process === batch.process &&
      row.service_instance_id === batch.service_instance_id);
    if (download) {
      hidden.add(batch);
      paired.set(download, batch);
    }
  }
  return items.filter(row => !hidden.has(row)).slice(0, 3).map(row => ({ row, batch: paired.get(row) }));
}

export function RecentIncidents() {
  const [since] = useState(() => new Date(Date.now() - 86400000).toISOString());
  const source = useRecords({ view: 'incidents', since, limit: '4' });
  return <details className="sys-incidents">
    <summary><span>近 24 小时异常记录</span>
      <small>{source.error ? '读取失败' : source.value?.gap ? '记录有缺口' : !source.value ? '读取中…' :
        !source.value.items.length ? '暂无匹配' : [...new Set(source.value.items.map(domain))].join('、') + (source.value.before != null ? '等' : '')}</small>
      <ChevronIcon size={16}/></summary>
    <div className="sys-group">
    <div className="sys-header"><small>历史记录可能包含已经恢复的异常。</small><Link to={destination(incidentsPath, { since })}>查看全部 →</Link></div>
    <Notice {...source} />
    {source.value && <>
      <Gap page={source.value} />
      {!source.value.items.length && <small>可查记录中没有匹配的异常。</small>}
      {recentRows(source.value.items).map(({ row, batch }) => <div key={row.group ?? row.cursor} className="sys-row">
        <span><Link to={destination(historyPath, { since, group: row.group ?? '', operation_id: row.group ? '' : row.operation_id })}>
          {domain(row)} · {row.message}</Link><small>{row.occurrences} 次</small></span>
        {(batch || row.download_recovered_at) && <span>
          {batch?.run_id && <Link to={destination(historyPath, { run_id: batch.run_id })}>同批描述失败 →</Link>}
          {row.download_recovered_at && <small>最近一项已重新下载</small>}
        </span>}
      </div>)}
    </>}
    </div>
  </details>;
}

export function Diagnostics({ view, params, owner }: { view: DiagnosticView; params: URLSearchParams; owner: boolean }) {
  const [picked, pick] = useState<number>();
  const filters = Object.fromEntries([...params].filter(([key, value]) => value && filterKeys.includes(key)));
  const before = params.get('before') || '';
  const query = { view, ...filters, limit: '100', before };
  const source = useRecords(query);
  const page = source.value;
  const rows = page?.items ?? [];
  const selected = rows.find(row => row.cursor === picked) ?? rows[0];
  const path = paths[view];
  const operation = filters.operation_id;
  const linked = !!(filters.operation_id || filters.call_id || filters.run_id || filters.media_id);
  return <>
    <Header title={titles[view]} source={source} />
    {view !== 'tasks' && <RecordTabs current={view} />}
    <Search path={path} filters={filters} />
    {linked && rows[0] && ['started', 'running', 'queued', 'retrying', 'waiting'].includes(rows[0].outcome) &&
      <small>本页最近一条记录仍是中间状态。请刷新核对后续结果。</small>}
    {view === 'incidents' && <small>同一次操作可在不同环节留下异常。每组展示最近一条，恢复情况请查看对应操作记录。</small>}
    <Notice {...source} />
    {page && <>
      <Gap page={page} />
      <div className="sys-header">
        <small>{operation && '本次操作 · ' + shortId(operation) + ' · '}本页 {rows.length} {view === 'incidents' ? '组' : '条'} · 按发生时间倒序
          {page.oldest && ' · 最早可查 ' + dateText(page.oldest)}</small>
        <div className="sys-actions">
          {before && <Link to={destination(path, filters)}>返回最新</Link>}
          {page.before != null && <Link to={destination(path, { ...filters, before: String(page.before) })}>更早记录 →</Link>}
          {owner && !!rows.length && !source.error && <Download query={query} />}
        </div>
      </div>
      {rows.length ? <Split focused={picked != null} back={() => pick(undefined)}
        list={rows.map(row => <button key={row.cursor} className="sys-row diag-row" aria-pressed={selected === row}
          onClick={() => pick(row.cursor)}>
          <span><strong>{row.message}</strong>
            <span className="sys-tag" data-state={tag(row)}>{row.group ? row.occurrences + ' 次' : outcome(row)}</span>
          </span>
          <small>{[domain(row), scope(row), row.code, row.attempt != null && '第 ' + row.attempt + ' 次'].filter(Boolean).join(' · ')}</small>
          <span><time dateTime={row.timestamp}>{dateText(row.timestamp)}</time>
            <small>{service(row)}{row.duration_ms != null && ' · ' + duration(row.duration_ms)}</small></span>
        </button>)}
        detail={selected && <Detail key={selected.cursor} row={selected} filters={filters} />} /> :
        <p>当前条件下没有可见记录。请调整时间或筛选条件，早期版本可能未记录该操作。</p>}
    </>}
  </>;
}
