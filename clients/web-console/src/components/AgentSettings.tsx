import { useEffect, useState } from 'react';
import { explainError } from '../errors';
import { work, type Runners } from '../work';
import '../work.css';

const toolLabels = { http: 'HTTP 插件', mcp: 'MCP 工具', desktop: '记事本写入', video: '视频读取' };
const runners = ['codex', 'dsh', 'pi'] as const;
const titles = { codex: 'Codex', dsh: 'DeepSeek Harness', pi: 'Pi Coding Agent' };

function Settings() {
  const [data, setData] = useState<Runners>();
  const [message, setMessage] = useState('');
  const [busy, setBusy] = useState(false);
  const [probes, setProbes] = useState<Record<string, string>>({});
  const load = () => work.runners().then(setData).catch(e => setMessage(explainError(e).reason));
  useEffect(() => { void load(); }, []);
  const probe = async (name: string) => {
    setBusy(true);
    try {
      const info = await work.probe(name);
      const status = info.available ? info.version + (info.handshake ? ' · 握手成功' : ' · 仅版本') : '未连接，请检查运行环境';
      setProbes(prev => ({ ...prev, [name]: status + ' · ' + new Date().toLocaleTimeString() }));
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
      setData({ ...data, ...result }); setMessage('设置已保存');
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
        {(['http', 'mcp', 'desktop', 'video'] as const).map(kind => <label key={kind}>
          <input type="checkbox" checked={enabledTools.includes(kind)} onChange={e => update({
            background_tools: e.target.checked ? [...enabledTools, kind] : enabledTools.filter(k => k !== kind),
          })} />{toolLabels[kind]}
        </label>)}
      </div>
      <small>插件、MCP 和视频仅限本人私聊。写入只限已配对的电脑。每次调用都需在事项中核对。</small>
    </details>
    <label><input type="checkbox" checked={options.internal} onChange={e => update({ internal: e.target.checked })} />允许内部助手</label>
    {runners.map(name => {
      const spec = bindings[name];
      const selected = options.runners.includes(name);
      return <div key={name} className="work-branch">
        <label><input type="checkbox" checked={selected} disabled={!spec && !selected}
          onChange={e => update({ runners: e.target.checked ? [...options.runners, name] : options.runners.filter(n => n !== name) })} />
          {titles[name]}{!spec && ' · 未绑定'}</label>
        {spec && <>
          <p>{spec.provider} / {spec.model} · {spec.protocol} · 网络 {spec.network}</p>
          <details><summary>隔离镜像</summary><small>{spec.image}</small></details>
          <button className="button button--small" onClick={() => void probe(name)}>探测连接</button>
          <small>{probes[name]}</small>
        </>}
      </div>;
    })}
    <small>助手共用事项额度。每次外送都需在「持续事项」中核对并授权。更改设置会使旧的委派授权失效。</small>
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
