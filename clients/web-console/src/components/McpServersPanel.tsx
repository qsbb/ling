import React, { useCallback, useEffect, useState } from 'react';
import { api } from '../api';
import { explainError, type ExplainedError } from '../errors';
import type { McpServerRecord, McpToolGrant } from '../types';

export function McpServersPanel(): React.ReactElement {
  const [servers, setServers] = useState<McpServerRecord[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<ExplainedError | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  const [formOpen, setFormOpen] = useState(false);
  const [name, setName] = useState('');
  const [endpoint, setEndpoint] = useState('');
  const [authHeader, setAuthHeader] = useState('');
  const [authToken, setAuthToken] = useState('');
  const [probing, setProbing] = useState(false);
  const [probedTools, setProbedTools] = useState<McpToolGrant[]>([]);
  const [saving, setSaving] = useState(false);

  const load = useCallback(async (signal?: AbortSignal) => {
    setLoading(true);
    setError(null);
    try {
      const res = await api.listMcpServers(signal);
      if (!signal?.aborted) setServers(res.servers);
    } catch (err) {
      if (!signal?.aborted) setError(explainError(err));
    } finally {
      if (!signal?.aborted) setLoading(false);
    }
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    void load(controller.signal);
    return () => controller.abort();
  }, [load]);

  async function handleProbe(): Promise<void> {
    if (!endpoint.trim()) return;
    setProbing(true);
    setError(null);
    setNotice(null);
    try {
      const res = await api.probeMcpServer({
        endpoint: endpoint.trim(),
        auth_header_name: authHeader.trim() || null,
        auth_token: authToken.trim() || null,
      });
      if (!name.trim() && res.server_name) setName(res.server_name);
      // 探测出的工具默认全部关闭（fail-closed），由用户逐项勾选授权
      setProbedTools(
        res.tools.map((tool) => ({
          name: tool.name,
          description: tool.description,
          input_schema: tool.input_schema ?? {},
          enabled: false,
          requires_confirmation: false,
        })),
      );
      setNotice(`探测成功（${res.server_name || 'MCP 服务'}）：发现 ${res.tools.length} 个工具，默认关闭。`);
    } catch (err) {
      setError(explainError(err));
    } finally {
      setProbing(false);
    }
  }

  async function handleRegister(event: React.FormEvent): Promise<void> {
    event.preventDefault();
    if (!name.trim() || !endpoint.trim()) return;
    setSaving(true);
    setError(null);
    setNotice(null);
    try {
      await api.registerMcpServer({
        name: name.trim(),
        endpoint: endpoint.trim(),
        auth_header_name: authHeader.trim() || null,
        auth_token: authToken.trim() || null,
        tools: probedTools,
      });
      setName('');
      setEndpoint('');
      setAuthHeader('');
      setAuthToken('');
      setProbedTools([]);
      setFormOpen(false);
      setNotice('已登记 MCP 服务。');
      await load();
    } catch (err) {
      setError(explainError(err));
    } finally {
      setSaving(false);
    }
  }

  async function handleToggleTool(
    server: McpServerRecord,
    toolName: string,
    patch: Partial<Pick<McpToolGrant, 'enabled' | 'requires_confirmation'>>,
  ): Promise<void> {
    setError(null);
    const nextTools = server.tools.filter(t => t.name === toolName).map(({name, description, enabled, requires_confirmation}) =>
      ({ name, description, enabled, requires_confirmation, ...patch }));
    try {
      const updated = await api.updateMcpServer(server.id, { tools: nextTools });
      setServers((prev) => prev.map((s) => (s.id === server.id ? updated : s)));
    } catch (err) {
      setError(explainError(err));
    }
  }

  async function handleToggleServer(server: McpServerRecord): Promise<void> {
    setError(null);
    try {
      const updated = await api.updateMcpServer(server.id, { enabled: !server.enabled });
      setServers((prev) => prev.map((s) => (s.id === server.id ? updated : s)));
    } catch (err) {
      setError(explainError(err));
    }
  }

  async function handleDelete(server: McpServerRecord): Promise<void> {
    setError(null);
    try {
      await api.deleteMcpServer(server.id);
      setServers((prev) => prev.filter((s) => s.id !== server.id));
      setNotice(`已移除 MCP 服务「${server.name}」。`);
    } catch (err) {
      setError(explainError(err));
    }
  }

  return (
    <section className="ep-list mcp-section" aria-labelledby="mcp-list-title" data-testid="mcp-servers-panel">
      <div className="mcp-head">
        <div>
          <h2 className="ep-list__title" id="mcp-list-title">
            标准 MCP 服务
            <span className="ep-list__count">{servers.length}</span>
          </h2>
          <p className="page__hint">
            只启用你信任的工具。勾选「需确认」后，所有者可在「工具活动 → 最近活动」核对参数再执行。
          </p>
        </div>
        <button
          type="button"
          className="button button--primary"
          data-testid="mcp-toggle-form"
          onClick={() => setFormOpen((v) => !v)}
        >
          {formOpen ? '收起' : '添加 MCP 服务'}
        </button>
      </div>

      {notice ? (
        <div className="ep-notice" data-tone="ok" role="status">
          <strong>{notice}</strong>
        </div>
      ) : null}

      {error ? (
        <div className="ep-notice" data-tone="error" role="alert">
          <strong>{error.reason}</strong>
          {error.hint ? <p>{error.hint}</p> : null}
        </div>
      ) : null}

      {formOpen ? (
        <form className="panel mcp-form" onSubmit={(e) => void handleRegister(e)} data-testid="mcp-register-form">
          <div className="mcp-form__grid">
            <label className="mem-field">
              <span>服务名称</span>
              <input
                type="text"
                value={name}
                placeholder="例如：天气与日历 MCP"
                onChange={(e) => setName(e.target.value)}
              />
            </label>
            <label className="mem-field">
              <span>Streamable HTTP 端点</span>
              <input
                type="url"
                value={endpoint}
                placeholder="https://example.com/mcp"
                disabled={probing || saving}
                onChange={(e) => { setEndpoint(e.target.value); setProbedTools([]); setNotice(null); }}
              />
            </label>
            <label className="mem-field">
              <span>鉴权 Header（可选）</span>
              <input
                type="text"
                value={authHeader}
                placeholder="Authorization"
                disabled={probing || saving}
                onChange={(e) => { setAuthHeader(e.target.value); setProbedTools([]); setNotice(null); }}
              />
            </label>
            <label className="mem-field">
              <span>鉴权 Token（可选，保存后不回显）</span>
              <input
                type="password"
                value={authToken}
                placeholder="Bearer …"
                disabled={probing || saving}
                onChange={(e) => { setAuthToken(e.target.value); setProbedTools([]); setNotice(null); }}
              />
            </label>
          </div>

          <div className="mem-form-actions">
            <button
              type="button"
              className="button"
              disabled={probing || !endpoint.trim()}
              onClick={() => void handleProbe()}
            >
              {probing ? '探测中…' : '探测工具清单'}
            </button>
            <button
              type="submit"
              className="button button--primary"
              disabled={probing || saving || !name.trim() || !endpoint.trim()}
            >
              {saving ? '保存中…' : '登记服务'}
            </button>
          </div>

          {probedTools.length > 0 ? (
            <div className="mcp-tools-preview">
              <strong>探测到的工具（勾选后启用）：</strong>
              <ul className="mcp-tool-list">
                {probedTools.map((tool) => (
                  <li key={tool.name} className="mcp-tool-row">
                    <label className="mcp-tool-check">
                      <input
                        type="checkbox"
                        checked={tool.enabled}
                        onChange={(e) =>
                          setProbedTools((prev) =>
                            prev.map((x) => (x.name === tool.name ? { ...x, enabled: e.target.checked } : x)),
                          )
                        }
                      />
                      <span>
                        <strong>{tool.name}</strong>
                        {tool.description ? ` — ${tool.description}` : ''}
                      </span>
                    </label>
                    <label className="mcp-tool-confirm">
                      <input
                        type="checkbox"
                        checked={tool.requires_confirmation}
                        onChange={(e) =>
                          setProbedTools((prev) =>
                            prev.map((x) =>
                              x.name === tool.name ? { ...x, requires_confirmation: e.target.checked } : x,
                            ),
                          )
                        }
                      />
                      <span>需确认</span>
                    </label>
                  </li>
                ))}
              </ul>
            </div>
          ) : null}
        </form>
      ) : null}

      {!loading && servers.length === 0 ? (
        <p className="ep-empty">还没有登记标准 MCP 服务。</p>
      ) : (
        <ul className="ep-rows">
          {servers.map((server) => (
            <li key={server.id} className="panel mcp-card">
              <div className="mcp-card__head">
                <div>
                  <strong>{server.name}</strong>
                  <div className="mcp-card__meta">
                    <span>{server.endpoint}</span>
                    {server.has_auth_token ? <span>已配置凭据</span> : null}
                  </div>
                </div>
                <div className="mem-form-actions">
                  <button type="button" className="button button--small" onClick={() => void handleToggleServer(server)}>
                    {server.enabled ? '已启用' : '已停用'}
                  </button>
                  <button type="button" className="button button--small" onClick={() => void handleDelete(server)}>
                    移除
                  </button>
                </div>
              </div>

              {server.tools.length > 0 ? (
                <ul className="mcp-tool-list">
                  {server.tools.map((tool) => (
                    <li key={tool.name} className="mcp-tool-row">
                      <label className="mcp-tool-check">
                        <input
                          type="checkbox"
                          checked={tool.enabled}
                          onChange={(e) => void handleToggleTool(server, tool.name, { enabled: e.target.checked })}
                        />
                        <span>
                          <strong>{tool.name}</strong>
                          {tool.description ? ` — ${tool.description}` : ''}
                        </span>
                      </label>
                      <label className="mcp-tool-confirm">
                        <input
                          type="checkbox"
                          checked={tool.requires_confirmation}
                          onChange={(e) =>
                            void handleToggleTool(server, tool.name, { requires_confirmation: e.target.checked })
                          }
                        />
                        <span>执行前需确认</span>
                      </label>
                    </li>
                  ))}
                </ul>
              ) : null}
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}
