import { useCallback, useEffect, useRef, useState } from 'react';
import { explainError } from '../errors';
import { work, type Options, type Probe, type Runners } from '../work';
import { ChoiceRow } from './EditorControls';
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

function sameTools(a: string[] = [], b: string[] = []) {
  return a.length === b.length && a.every(item => b.includes(item));
}

function changed(initial: Options, draft: Options) {
  return initial.enabled !== draft.enabled || initial.internal !== draft.internal || initial.budget !== draft.budget ||
    !sameTools(initial.runners, draft.runners) || !sameTools(initial.background_tools, draft.background_tools);
}

export function AgentSettings({ onDirtyChange }: { onDirtyChange: (dirty: boolean) => void }) {
  const [data, setData] = useState<Runners>();
  const [draft, setDraft] = useState<Options>();
  const [message, setMessage] = useState('');
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const request = useRef(0);
  const dirty = !!(data && draft && changed(data.options, draft));
  useEffect(() => { onDirtyChange(dirty); }, [dirty, onDirtyChange]);

  const load = useCallback(async () => {
    const current = ++request.current;
    setBusy(true);
    setError('');
    setMessage('');
    try {
      const next = await work.runners();
      if (current !== request.current) return;
      setData(next);
      setDraft(undefined);
    } catch (e) {
      if (current === request.current) setError(explainError(e).reason);
    } finally {
      if (current === request.current) setBusy(false);
    }
  }, []);
  useEffect(() => {
    void load();
    return () => { request.current++; };
  }, [load]);

  // 只同步探测回执，不能用轮询结果替换未保存的选项。
  useEffect(() => {
    if (busy || !Object.values(data?.probes ?? {}).some(pending)) return;
    let active = true;
    const timer = setTimeout(async () => {
      try {
        const next = await work.runners();
        if (!active) return;
        if (data?.revision === next.revision) {
          setData(next);
          return;
        }
        setError('设置已更新，请重新读取。');
      } catch (e) {
        if (active) setError(explainError(e).reason);
      }
      if (active) setData(prev => prev && { ...prev, probes: {} });
    }, 1200);
    return () => { active = false; clearTimeout(timer); };
  }, [busy, data?.probes, data?.revision]);

  if (!data) return (
    <div className="editor-panel">
      {error ? <>
        <p role="alert">{error}</p>
        <button type="button" className="button" onClick={() => void load()}>重试</button>
      </> : <p role="status">正在读取设置…</p>}
    </div>
  );
  const options = draft ?? data.options;
  const enabledTools = options.background_tools ?? [];
  const valid = Number.isInteger(options.budget) && options.budget >= 1 && options.budget <= 512;
  const update = (values: Partial<Options>) => {
    setMessage('');
    setDraft({ ...options, ...values });
  };
  const reset = () => {
    setMessage('');
    setError('');
    setDraft(undefined);
  };
  const probe = async (name: string) => {
    setMessage('');
    setError('');
    setBusy(true);
    try {
      const info = await work.probe(name, data.revision);
      setData(prev => prev && { ...prev, probes: { ...prev.probes, [name]: info } });
    } catch (e) { setError(explainError(e).reason); }
    finally { setBusy(false); }
  };
  const save = async () => {
    setBusy(true);
    setMessage('');
    setError('');
    try {
      const result = await work.save(options, data.revision);
      setData({ ...data, probes: {}, ...result });
      setDraft(undefined);
      setMessage('设置已保存');
    } catch (e) { setError(explainError(e).reason); }
    finally { setBusy(false); }
  };

  return (
    <div className="work-settings">
      <fieldset className="editor-panel" aria-label="持续事项与助手" disabled={busy}>
        <h2>持续事项与助手</h2>
        <ChoiceRow label="持续事项" options={['停用', '启用']} value={options.enabled}
          onChange={enabled => update({ enabled })} />
        <label className="work-budget">
          每份新事项的调用额度
          <input type="number" inputMode="numeric" min="1" max="512" value={options.budget || ''}
            aria-invalid={!valid} aria-describedby="work-budget-help"
            onChange={event => update({ budget: Number(event.target.value) })} />
          <small id="work-budget-help" role={valid ? undefined : 'alert'}>
            {valid ? '助手共用这份额度。' : '请输入 1 到 512 之间的整数。'}
          </small>
        </label>
        <ChoiceRow label="内部助手" options={['不允许', '允许']} value={options.internal}
          onChange={internal => update({ internal })} />
        <section className="work-tools">
          <h3>允许申请调用外部工具</h3>
          <p>插件、MCP 和视频仅限本人私聊。电脑权限在桌面页设置。每次委托都需在原事项中确认稿件或操作目标。</p>
          <div>
            {(['http', 'mcp', 'desktop', 'computer', 'video'] as const).map(kind => (
              <label key={kind}>
                <input type="checkbox" checked={enabledTools.includes(kind)} onChange={event => update({
                  background_tools: event.target.checked ? [...enabledTools, kind] : enabledTools.filter(k => k !== kind),
                })} />
                {toolLabels[kind]}
              </label>
            ))}
          </div>
        </section>
        <section className="work-runners">
          <h3>外部助手</h3>
          <p>每次外送前需在持续事项中授权。更改设置会使旧的委派授权失效。</p>
          {runners.some(name => data.bindings[name]) && (
            <p>探测连接会立即暂停该助手的新委派，未执行的申请需重新授权。</p>
          )}
          {runners.map(name => {
            const spec = data.bindings[name];
            const selected = options.runners.includes(name);
            const check = data.probes?.[name];
            const needsProbe = !check && data.binding_issues?.[name] === 'probe_required';
            const blocked = needsProbe || (check?.via === 'worker' && !check.available);
            return (
              <div key={name} className="work-runner">
                <label>
                  <input type="checkbox" checked={selected} disabled={!spec && !selected}
                    onChange={event => update({
                      runners: event.target.checked ? [...options.runners, name] : options.runners.filter(n => n !== name),
                    })} />
                  {titles[name]}{!spec && (data.binding_issues?.[name] === 'invalid' ? ' · 配置无效' : ' · 未绑定')}
                </label>
                {spec && <>
                  <button type="button" className="button button--small" disabled={pending(check)}
                    onClick={() => void probe(name)}>探测连接</button>
                  <small>{spec.provider} / {spec.model} · {spec.protocol} · 网络 {spec.network}</small>
                  {(check || needsProbe) && <small role="status" data-blocked={blocked}>
                    {blocked && '新委派已暂停 · '}{check ? observed(check) : '配置已变化，请重新探测'}
                  </small>}
                  <details><summary>运行限制</summary>
                    <small>{spec.engine} {spec.image}</small>
                    <p>每次使用独立目录。可接收 /work/result.txt 和最终文字。探测时断网，不带凭据或任务资料，无法确认模型额度。</p>
                  </details>
                </>}
              </div>
            );
          })}
        </section>
      </fieldset>
      <div className="work-settings__actions">
        {error ? <small role="alert">{error}</small> : <small role="status">{message || (dirty && '有未保存修改')}</small>}
        {dirty ? <button type="button" className="button" disabled={busy} onClick={reset}>放弃修改</button>
          : <button type="button" className="button" disabled={busy} onClick={() => void load()}>重新读取</button>}
        <button type="button" className="button button--primary" disabled={busy || !valid} onClick={() => void save()}>保存设置</button>
      </div>
    </div>
  );
}
