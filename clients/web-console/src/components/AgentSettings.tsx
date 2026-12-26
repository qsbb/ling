import { useEffect, useState } from 'react';
import { explainError } from '../errors';
import { work, type Probe, type Runners } from '../work';
import '../work.css';

const toolLabels = { http: 'HTTP 插件', mcp: 'MCP 工具', desktop: '记事本写入', computer: '固定编辑区写入与电脑委托', video: '视频读取' };
const runners = ['codex', 'dsh', 'pi'] as const;
const titles = { codex: 'Codex', dsh: 'DeepSeek Harness', pi: 'Pi Coding Agent' };

const failures: Record<string, string> = {
  workspace_unavailable: '助手工作目录不可用，请检查工作进程的路径和权限',
  engine_missing: '找不到容器运行时，请检查工作进程的安装和权限',
  credentials_unavailable: '凭据文件不可用，请检查工作进程的文件挂载',
  binding_changed: '工作进程与服务端的绑定不一致，请核对配置',
  unbound: '工作进程未绑定此助手',
  invalid: '工作进程配置无效',
  probe_failed: '探测未通过，请核对本地镜像和协议版本',
};

function pending(probe?: Probe) {
  return probe?.state === 'queued' || probe?.state === 'running';
}

function observed(probe: Probe) {
  if (probe.state === 'queued') return '正在等待工作进程';
  if (probe.state === 'running') return '工作进程正在探测';
  if (probe.state === 'expired') return '探测超时，请检查工作进程并重新探测';
  const result = probe.available
    ? probe.version + (probe.handshake ? ' · 握手成功' : ' · 仅版本')
    : failures[probe.reason ?? ''] ?? '未能确认连接';
  return [probe.via === 'worker' ? '工作进程' : '服务端', result,
    probe.checked_at && new Date(probe.checked_at).toLocaleString()].filter(Boolean).join(' · ');
}

function Settings() {
  const [data, setData] = useState<Runners>();
  const [message, setMessage] = useState('');
  const [busy, setBusy] = useState(false);
  const load = () => work.runners().then(setData).catch(e => setMessage(explainError(e).reason));
  useEffect(() => { void load(); }, []);
  useEffect(() => {
    if (!Object.values(data?.probes ?? {}).some(pending)) return;
    let active = true;
    const timer = setTimeout(async () => {
      try {
        const update = await work.runners();
        if (!active) return;
        if (data?.revision !== update.revision) {
          setData(draft => draft && { ...draft, probes: {} });
          setMessage('设置已更新，请重新读取');
          return;
        }
        setData(draft => draft && { ...update, options: draft.options });
      } catch (e) {
        if (active) {
          setData(draft => draft && { ...draft, probes: {} });
          setMessage(explainError(e).reason);
        }
      }
    }, 1200);
    return () => { active = false; clearTimeout(timer); };
  }, [data?.probes, data?.revision]);
  const probe = async (name: string) => {
    if (!data) return;
    setMessage('');
    setBusy(true);
    try {
      const info = await work.probe(name, data.revision);
      setData(draft => draft && { ...draft, probes: { ...draft.probes, [name]: info } });
    } catch (e) { setMessage(explainError(e).reason); }
    finally { setBusy(false); }
  };
  if (!data) return <p>{message || '正在读取设置…'}</p>;
  const { options, bindings } = data;
  const enabledTools = options.background_tools ?? [];
  const update = (values: Partial<typeof options>) => {
    setMessage('');
    setData({ ...data, options: { ...options, ...values } });
  };
  const save = async () => {
    setBusy(true);
    try {
      const result = await work.save(options, data.revision);
      setData({ ...data, probes: {}, ...result }); setMessage('设置已保存');
    } catch (e) { setMessage(explainError(e).reason); }
    finally { setBusy(false); }
  };
  return <fieldset className="work-fields" disabled={busy}>
    <label><input type="checkbox" checked={options.enabled} onChange={e => update({ enabled: e.target.checked })} />启用持续事项</label>
    <label>每份新事项的调用额度<input type="number" min="1" max="512" value={options.budget || ''}
      onChange={e => update({ budget: Number(e.target.value) })} /></label>
    <details open={enabledTools.length > 0 || undefined}>
      <summary>允许申请调用外部工具</summary>
      <div className="work-actions">
        {(['http', 'mcp', 'desktop', 'computer', 'video'] as const).map(kind => <label key={kind}>
          <input type="checkbox" checked={enabledTools.includes(kind)} onChange={e => update({
            background_tools: e.target.checked ? [...enabledTools, kind] : enabledTools.filter(k => k !== kind),
          })} />{toolLabels[kind]}
        </label>)}
      </div>
      <small>插件、MCP 和视频仅限本人私聊。电脑范围需在桌面页授权。每次委托在原事项中确认稿件或操作目标。</small>
    </details>
    <label><input type="checkbox" checked={options.internal} onChange={e => update({ internal: e.target.checked })} />允许内部助手</label>
    {runners.map(name => {
      const spec = bindings[name];
      const selected = options.runners.includes(name);
      const check = data.probes?.[name];
      const needsProbe = !check && data.binding_issues?.[name] === 'probe_required';
      const blocked = needsProbe || (check?.via === 'worker' && !check.available);
      return <div key={name} className="work-branch">
        <label><input type="checkbox" checked={selected} disabled={!spec && !selected}
          onChange={e => update({ runners: e.target.checked ? [...options.runners, name] : options.runners.filter(n => n !== name) })} />
          {titles[name]}{!spec && (data.binding_issues?.[name] === 'invalid' ? ' · 配置无效' : ' · 未绑定')}</label>
        {spec && <>
          <p>{spec.provider} / {spec.model} · {spec.protocol} · 网络 {spec.network}</p>
          <details><summary>运行限制</summary>
            <small>{spec.engine} {spec.image}</small>
            <p>每次使用独立目录。可接收 /work/result.txt 和最终文字。探测时断网，不带凭据或任务资料，无法确认模型额度。</p>
          </details>
          <div className="work-actions">
            <button className="button button--small" disabled={pending(check)} onClick={() => void probe(name)}>探测连接</button>
            {(check || needsProbe) && <small role="status">
              {blocked && '新委派已暂停 · '}{check ? observed(check) : '配置已变化，请重新探测'}
            </small>}
          </div>
        </>}
      </div>;
    })}
    <small>助手共用事项额度。每次外送都需在「持续事项」中核对并授权。更改设置会使旧的委派授权失效。探测会暂停该助手的新委派，未执行的申请需重新授权。</small>
    <div className="work-actions">
      <button className="button button--small" onClick={() => void save()}
        disabled={!Number.isInteger(options.budget) || options.budget < 1 || options.budget > 512}>保存设置</button>
      <button className="button button--small" onClick={() => void load()}>重新读取</button>
      {message && <span role="status">{message}</span>}
    </div>
  </fieldset>;
}

export function AgentSettings() {
  const [open, setOpen] = useState(false);
  return <details className="work-settings" onToggle={e => setOpen(e.currentTarget.open)}>
    <summary>持续事项与助手</summary>
    {open && <Settings />}
  </details>;
}
