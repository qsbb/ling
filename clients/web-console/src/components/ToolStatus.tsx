import { useCallback, useEffect, useRef, useState } from 'react';
import { api } from '../api';
import { LogsIcon } from './Icons';

type ConfiguredToolStatus = Awaited<ReturnType<typeof api.toolStatus>>;

const PROFILES: Record<string, string> = {
  'dialogue.fast': '快速对话',
  'dialogue.deep': '深入对话',
  'dialogue.group': '群聊对话',
};

const STATES: Record<string, string> = {
  ready: '旧版能力声明',
  unverified: '有协议编码，尚无工具请求证据', attempted: '已尝试，结果未确认',
  response: '已带工具收到响应（不等于已执行）', upstream_rejected: '上游明确拒绝本次工具能力',
  http_error: '收到 HTTP 错误（不等于不支持工具）', stream_error: '响应流返回错误',
  option_rejected:'端点不接受本次可选参数', invalid_tool_schema:'本次工具参数结构被拒', tool_catalog_limit:'超出端点目录容量，未裁剪工具',
  unbound: '未绑定模型',
  unsupported_protocol: '此协议未接入工具',
  instance_not_enabled: '未启用原生工具',
};

export function ToolStatus({ canGrant = false, revision = 0 }: { canGrant?: boolean; revision?: number }) {
  const [opened, setOpened] = useState(false);
  const request = useRef(0);
  const [status, setStatus] = useState<ConfiguredToolStatus | null>(null);
  const [loading, setLoading] = useState(false);
  const [failed, setFailed] = useState(false);
  const [grantError,setGrantError]=useState('');

  const load = useCallback(async () => {
    const current = ++request.current;
    setLoading(true);
    setFailed(false);
    try {
      const next = await api.toolStatus();
      if (current === request.current) setStatus(next);
    } catch {
      if (current === request.current) setFailed(true);
    } finally {
      if (current === request.current) setLoading(false);
    }
  }, []);

  useEffect(() => {
    if (opened) void load();
  }, [opened, revision, load]);

  return (
    <details className="tool-disclosure" onToggle={event => setOpened(event.currentTarget.open)}>
      <summary><LogsIcon /><span>工具状态与自定义插件</span></summary>
      <div className="page__hint">
        {loading ? <p role="status">正在读取生效配置…</p> : null}
        {failed ? <p role="status">暂时读不到工具状态。</p> : null}
        {!loading && !failed && status ? (
          <>
            <p>已发布的对话工具开关：{status.tools_enabled ? '开启' : '关闭'}</p>
            <ul>
              {Object.entries(status.profiles).map(([profile, state]) => (
                <li key={profile}>{PROFILES[profile] ?? profile}：{STATES[state] ?? '未知'}</li>
              ))}
            </ul>
            {status.search_configured ? <p>公开网页搜索已配置 Brave Search 密钥。</p> : (
              <p className="connector-card__guidance">
                Brave 未配置。查询本地知识库不会访问互联网。如需启用 Brave，请向 API 和 Worker
                传入 <code>LING_BRAVE_SEARCH_API_KEY</code> 并重建容器。
              </p>
            )}
            <p>网页浏览（必应）{status.browser_search_enabled ? '已授权' : '未授权'} · B 站搜索{status.bilibili_search_enabled ? '已授权' : '未授权'}</p>
            {grantError&&<p role="status">{grantError}</p>}
            {status.manifest_valid ? (
              status.plugins.length ? (
                <ul>
                  {status.plugins.map((plugin) => (
                    <li key={plugin.id}>
                      {plugin.name}：{plugin.enabled ? <span>{plugin.model_callable ? '普通私聊可选；' : '仅手动：'}<code>/plugin {plugin.id} 输入</code></span> : '已停用'}
                      {canGrant && plugin.enabled && status.manifest_revision && <button type="button" className="button button--small" disabled={loading} onClick={async()=>{
                        const version=status.manifest_revision;
                        if(!version)return;
                        setLoading(true);setGrantError('');
                        try{await api.setNaturalGrant(plugin.id,version,!plugin.model_callable);await load();}
                        catch{setGrantError('没有更改：请以所有者身份核对清单并刷新。');setLoading(false);}
                      }}>{plugin.model_callable?'撤销普通私聊授权':'授权普通私聊发送本轮原文片段给此插件'}</button>}
                    </li>
                  ))}
                </ul>
              ) : <p>还没有安装自定义插件（由部署管理员配置）。</p>
            ) : <p role="status">插件清单格式错误或无法读取。</p>}
          </>
        ) : null}
        <button type="button" className="button button--small" disabled={loading} onClick={() => void load()}>
          刷新工具状态
        </button>
      </div>
    </details>
  );
}
