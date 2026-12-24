import { system, type AssemblyCatalog } from './client';
import { dateText, DiagnosticNotice, useRead } from './common';
import { label, modelName, platformName, toolName, topicName } from './assemblyLabels';
import './assembly.css';

const processes = { api: 'API', worker: '后台服务', 'worker.main': '主队列', 'worker.media': '媒体队列' };
const evidence = { serving: '本次请求已响应', recent_poll: '近期有轮询', unobserved: '未观测到轮询' };
const queues = { stalled: '队列停滞', progressing: '有处理进展', processing: '有任务已领取', due: '有任务到期', idle: '队列空闲' };
const sources = {
  periodic: '周期任务', outbox: '事务发件箱', media: '媒体任务', legacy: '历史任务', manual: '手动',
  default: '内置', turn: '按轮次', matrix: '能力清单', connector: '接入器',
  'speech.message': '消息发言', 'speech.live': '直播发言', 'speech.realtime': '实时交谈',
  explicit: '单独指定', slot: '原有槽位', inherited: '跟随默认', legacy_fallback: '沿用原分配',
  unavailable: '无可用分配', reserved: '预留职责',
};
const bindings = {
  bound: '已装配', conditional: '按需装配', missing: '装配缺失', conflict: '登记冲突',
  native: '内置入口', factory: '已登记工厂', instance: '按实例装配', settings: '设置项', declared: '仅声明',
};
const states = {
  registered: '已登记', manual_only: '仅手动', drain_only: '仅清理旧任务', unavailable: '不可用',
  enabled: '已启用', disabled: '已停用', stopped: '已急停', configured: '已配置', reserved: '预留',
  pending: '待接入', attached: '本地已挂载', settings_only: '仅提供设置', serving: '已响应', unobserved: '未观测到',
};
const problems = {
  missing_manifest: '未取得任务清单', invalid_dispatch: '任务派发校验失败',
  tool_missing: '工具装配缺失', tool_conflict: '工具登记冲突', missing_factory: '缺少接入器工厂',
  invalid_speech_registration: '发言用途登记无效', missing_capability: '缺少模型能力声明',
};

function issueText({ component, id, code }: AssemblyCatalog['issues'][number]) {
  const name = component === 'tool' && id ? toolName(id) : component === 'platform' && id ? platformName(id)
    : component === 'model' && id ? modelName(id)
    : label({ worker: '后台任务', platform: '平台', tool: '工具', model: '模型职责' }, component, '其他组件');
  return name + ' · ' + label(problems, code, '原因未知');
}

function Runtime({ data }: { data: AssemblyCatalog }) {
  const minutes = data.observation_minutes;
  return <section className="panel sys-detail" aria-label="运行证据">
    <header className="sys-header">
      <h2>运行证据</h2>
      <small>{Number.isSafeInteger(minutes) && minutes > 0 && '近 ' + minutes + ' 分钟 · '}轮询不能证明当前仍在运行</small>
    </header>
    <dl className="assembly-runtime">
      {data.processes.map((item, i) => <div key={i}>
        <dt>{label(processes, item.id, '其他进程')}</dt>
        <dd>{label(evidence, item.evidence)}</dd>
        {item.queue_state != null && <dd><span className="sys-tag" data-state={item.queue_state === 'stalled' ? 'warning' : undefined}>
          {label(queues, item.queue_state, '队列状态未知')}
        </span></dd>}
        {item.evidence === 'recent_poll' && <dd><small>{dateText(item.observed_at ?? '')}</small></dd>}
      </div>)}
    </dl>
    {!data.processes.length && <p>暂无运行记录。</p>}
  </section>;
}

function describeMany(names: Record<string, string>, keys: string[]) {
  return Array.isArray(keys) && keys.length ? keys.map(key => label(names, key)).join('、') : '未知';
}
function expected(keys: string[]) {
  return Array.isArray(keys) && !keys.length ? '' : '预期 ' + describeMany(processes, keys);
}

interface Row { name: string; state: string; facts: string[] }

function Group({ title, rows, failed }: { title: string; rows: Row[]; failed?: boolean }) {
  const unavailable = rows.filter(row => row.state === 'unavailable').length;
  return <details className="assembly-group">
    <summary>
      <strong>{title}</strong>
      <small>{failed ? '装配失败' : rows.length ? rows.length + ' 项' : '暂无登记'}</small>
      {!!unavailable && <span className="sys-tag" data-state="warning">{unavailable} 项不可用</span>}
    </summary>
    {!rows.length ? <p>{failed ? '无法核对任务登记，请检查后台装配异常。' : '本次清单未返回登记项。'}</p>
      : <ul className="assembly-rows">{rows.map(({ name, state, facts }, i) =>
        <li key={i}>
          <strong>{name}</strong>
          <small>{facts.filter(Boolean).join(' · ')}</small>
          <span className="sys-tag" data-state={state === 'unavailable' || state === 'stopped' ? 'warning' : undefined}>
            {label(states, state)}
          </span>
        </li>)}</ul>}
  </details>;
}

function Registrations({ data }: { data: AssemblyCatalog }) {
  return <section className="panel sys-detail" aria-label="登记与装配">
    <h2>登记与装配</h2>
    {!!data.issues.length && <ul className="sys-alert assembly-issues" aria-label="装配异常">
      {data.issues.map((issue, i) => <li key={i}>{issueText(issue)}</li>)}
    </ul>}
    <Group title="任务主题" failed={data.issues.some(issue => issue.component === 'worker')}
      rows={data.topics.map(row => ({
        name: topicName(row.id), state: row.state, facts: [
          describeMany(sources, row.sources), row.consumer ? '分派至' + label(processes, row.consumer) : '',
        ],
      }))} />
    <Group title="工具" rows={data.tools.map(row => ({
      name: toolName(row.id), state: row.state,
      facts: [label(sources, row.source), label(bindings, row.binding), expected(row.expected_processes)],
    }))} />
    <Group title="平台" rows={data.platforms.map(row => ({
      name: platformName(row.id), state: row.state, facts: [
        describeMany(sources, row.sources), label(bindings, row.binding), expected(row.expected_processes),
        row.local_instances != null && Number.isSafeInteger(row.local_instances) ? '本地挂载 ' + row.local_instances + ' 个实例' : '',
      ],
    }))} />
    <Group title="模型职责" rows={data.models.map(row => ({
      name: modelName(row.id), state: row.state,
      facts: [label(sources, row.source), row.fell_back === true ? '已回退' : '', expected(row.expected_processes)],
    }))} />
  </section>;
}

export function Assembly() {
  const { value, loading, error, refresh } = useRead(system.assembly);
  const data = !loading && !error && value;
  return <>
    <div className="sys-header">
      <small>{data && '检查于 ' + dateText(data.checked_at ?? '')}</small>
      <button className="button button--small" type="button" onClick={refresh} disabled={loading}>刷新清单</button>
    </div>
    <DiagnosticNotice loading={loading} error={error} />
    {data && <><Runtime data={data} /><Registrations data={data} /></>}
  </>;
}
