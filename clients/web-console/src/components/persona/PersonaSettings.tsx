import { useCallback, useEffect, useRef, useState } from 'react';
import { navigate } from '../../route';
import { api, personaId } from '../../api';
import { explainError, type ExplainedError } from '../../errors';
import { invalidatePersonaName } from '../../personaName';
import type { Persona, PersonaSummary } from '../../types';
import { AlertIcon, AttachIcon, PlusIcon, RefreshIcon } from '../Icons';
import { RoleInheritancePanel } from '../RoleInheritancePanel';
import { DeleteConfirm, PersonaCard, PersonaEmptyState } from './PersonaCard';
import { PersonaForm } from './PersonaForm';
import { PersonaProfileEditor } from './PersonaProfileEditor';
import { activePersonaId, personaErrorMessage, personaTitle } from './helpers';

type PersonaView = { kind: 'list' } | { kind: 'detail'; personaId: string };

export function PersonaSettings({ owner = false }: { owner?: boolean } = {}) {
  const [personas, setPersonas] = useState<PersonaSummary[]>([]);
  const [total, setTotal] = useState<number | null>(null);
  const [turnActiveId, setTurnActiveId] = useState<string | null>(null);
  const [current, setCurrent] = useState<Persona | null>(null);
  const [profileEditor, setProfileEditor] = useState<{ id: string | null; label: string; revision: number | null } | null>(null);
  const [view, setView] = useState<PersonaView>({ kind: 'list' });
  const [creating, setCreating] = useState(false);
  const [menuFor, setMenuFor] = useState<string | null>(null);
  const [pendingDelete, setPendingDelete] = useState<PersonaSummary | null>(null);
  const [busyId, setBusyId] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [loadError, setLoadError] = useState<ExplainedError | null>(null);
  const [formError, setFormError] = useState<string | null>(null);
  const [message, setMessage] = useState<string | null>(null);
  const loadId = useRef(0);
  const alive = useRef(true);

  useEffect(() => {
    alive.current = true;
    return () => {
      alive.current = false;
    };
  }, []);

  const load = useCallback(async () => {
    const requestId = ++loadId.current;
    setLoading(true);
    setLoadError(null);
    try {
      const list = await api.listPersonas();
      const [currentResult] = await Promise.allSettled([api.persona()]);
      if (!alive.current || requestId !== loadId.current) return;
      const fallbackActive =
        currentResult.status === 'fulfilled' ? currentResult.value : null;
      setTurnActiveId(list.activePersonaId);
      setTotal(list.total);
      setCurrent(fallbackActive);

      const details = await Promise.allSettled(
        list.items.map((item) => {
          const id = personaId(item);
          return id
            ? api.getPersona(id)
            : Promise.reject(new Error(`人格没有 id：${personaTitle(item)}`));
        }),
      );
      if (!alive.current || requestId !== loadId.current) return;
      setPersonas(
        list.items.map((item, index) => {
          const detail = details[index];
          if (!detail || detail.status !== 'fulfilled' || personaId(detail.value) !== personaId(item)) return item;
          return { ...item, ...detail.value };
        }),
      );
      return list.activePersonaId;
    } catch (error) {
      if (!alive.current || requestId !== loadId.current) return;
      setLoadError(explainError(error));
    } finally {
      if (alive.current && requestId === loadId.current) setLoading(false);
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  const activeId = activePersonaId(personas, current, turnActiveId);
  const hasAny = (total ?? personas.length) > 0;

  const openCreate = () => {
    setMenuFor(null);
    setMessage(null);
    setFormError(null);
    setCreating(true);
  };

  const backToList = async () => {
    setView({ kind: 'list' });
    setMessage(null);
    setFormError(null);
    await load();
  };

  const activate = async (persona: PersonaSummary) => {
    const id = personaId(persona);
    if (!id || busyId) return;
    setMenuFor(null);
    setMessage(null);
    setFormError(null);
    setBusyId(id);
    try {
      await api.activatePersona(id);
      invalidatePersonaName();
      if (!alive.current) return;
      await load();
      if (!alive.current) return;
      setMessage(`已切换到「${personaTitle(persona)}」，已单独绑定人设的会话和接入实例仍沿用原设置`);
    } catch (error) {
      if (alive.current) setFormError(personaErrorMessage(error));
    } finally {
      if (alive.current) setBusyId(null);
    }
  };

  const requestDelete = (persona: PersonaSummary) => {
    setMenuFor(null);
    setMessage(null);
    setFormError(null);
    setPendingDelete(persona);
  };

  const confirmDelete = async () => {
    const target = pendingDelete;
    if (!target || busyId) return;
    const id = personaId(target);
    if (!id) return;
    setBusyId(id);
    try {
      await api.deletePersona(id);
      if (!alive.current) return;
      setPendingDelete(null);
      setView((prev) => (prev.kind === 'detail' && prev.personaId === id ? { kind: 'list' } : prev));
      await load();
      if (alive.current) setMessage(`已删除「${personaTitle(target)}」`);
    } catch (error) {
      if (alive.current) setFormError(personaErrorMessage(error));
    } finally {
      if (alive.current) setBusyId(null);
    }
  };

  if ((loading || total === null) && personas.length === 0 && !loadError) {
    return (
      <div className="page__loading">
        <span className="spinner" aria-hidden="true" /> 正在读取角色设定…
      </div>
    );
  }

  if (loadError) {
    return (
      <div className="load-error" role="alert">
        <div className="load-error__head">
          <AlertIcon />
          <strong>{loadError.reason}</strong>
        </div>
        {loadError.hint ? <p>{loadError.hint}</p> : null}
        <button type="button" className="button button--small" onClick={() => void load()}>
          重新读取
        </button>
      </div>
    );
  }

  if (profileEditor) {
    return <PersonaProfileEditor
      personaId={profileEditor.id}
      label={profileEditor.label}
      revision={profileEditor.revision}
      onBack={() => setProfileEditor(null)}
      onChanged={async (notice) => {
        setProfileEditor(null);
        setView({ kind: 'list' });
        invalidatePersonaName();
        await load();
        if (alive.current) setMessage(notice);
      }}
    />;
  }

  if (creating) {
    return (
      <PersonaForm
        key="create"
        persona={null}
        current={current}
        busy={saving}
        error={formError}
        onBusyChange={setSaving}
        onError={setFormError}
        onCancel={() => {
          setCreating(false);
          setFormError(null);
        }}
        onSaved={async (saved) => {
          setCreating(false);
          invalidatePersonaName();
          const active = await load();
          if (alive.current) {
            setMessage(
              `已创建「${personaTitle(saved)}」（修订 #${saved.revision}）` +
                (active === personaId(saved) ? '，当前默认人设' : active ? '，未切换默认人设' : ''),
            );
          }
        }}
      />
    );
  }

  if (view.kind === 'detail') {
    const target =
      personas.find((persona) => personaId(persona) === view.personaId) ??
      (personaId(current ?? {}) === view.personaId ? current : null);
    if (!target) {
      return (
        <div className="domain-body">
          <div className="load-error" role="alert">
            <div className="load-error__head">
              <AlertIcon />
              <strong>这套人格已经不存在了</strong>
            </div>
            <p>它可能已被删除。回到列表可以重新选择。</p>
            <button type="button" className="button button--small" onClick={() => void backToList()}>
              返回人格列表
            </button>
          </div>
        </div>
      );
    }
    if (typeof target.system_prompt !== 'string' || !target.traits || !Array.isArray(target.boundaries)
        || !target.scenario_prompts || !Array.isArray(target.scenarios) || !Number.isInteger(target.revision)) {
      return (
        <div className="load-error" role="alert">
          <strong>未能读取「{personaTitle(target)}」的完整设定</strong>
          <p>列表里只有摘要。请重新读取后再编辑，原有内容会保留。</p>
          <button type="button" className="button button--small" disabled={loading} onClick={() => void load()}>
            {loading ? '正在读取…' : '重新读取'}
          </button>
          <button type="button" className="button button--small" onClick={() => setView({ kind: 'list' })}>返回人格列表</button>
        </div>
      );
    }
    return (
      <>
      <div className="panel__actions">
        <button className="button button--small" type="button" onClick={() => setProfileEditor({
          id: view.personaId, label: personaTitle(target), revision: target.revision ?? null,
        })}>编辑人设档案</button>
      </div>
      <PersonaForm
        key={personaId(target) || 'detail'}
        persona={target}
        current={current}
        busy={saving}
        error={formError}
        onBusyChange={setSaving}
        onError={setFormError}
        onCancel={() => void backToList()}
        onSaved={async (saved) => {
          setView({ kind: 'list' });
          invalidatePersonaName();
          const active = await load();
          if (alive.current) {
            setMessage(
              `已保存「${personaTitle(saved)}」（修订 #${saved.revision}）` +
                (active === personaId(saved) ? '，当前默认人设' : active ? '，未切换默认人设' : ''),
            );
          }
        }}
      />
      </>
    );
  }

  return (
    <div className="domain-body" data-testid="persona-list">
      <div className="persona-list__bar">
        <button className="button button--small" type="button"
          onClick={() => setProfileEditor({ id: null, label: '', revision: null })}>
          <AttachIcon /> 新建或导入档案
        </button>
        {owner && <button className="button button--small" type="button"
          onClick={() => navigate('/persona?tab=appearance')}>外观与衣柜</button>}
        <RoleInheritancePanel
          bases={personas.flatMap((p) => {
            const id = personaId(p);
            return id ? [{ id, label: personaTitle(p) }] : [];
          })}
          defaultBase={activeId}
          onCommitted={() => { void load(); }}
        />
        <div className="persona-list__actions">
          <button
            type="button"
            className="button button--small"
            aria-label="刷新人设"
            title="刷新人设"
            onClick={() => void load()}
            disabled={loading}
          >
            <RefreshIcon />
          </button>
          {hasAny ? (
            <button
              type="button"
              className="button button--primary button--small"
              onClick={openCreate}
              data-testid="persona-create"
            >
              <PlusIcon size={16} /> 新建人设
            </button>
          ) : null}
        </div>
      </div>

      {message ? (
        <div className="banner banner--ok" role="status">
          {message}
        </div>
      ) : null}

      {formError && !pendingDelete ? (
        <div className="banner banner--error" role="alert">
          {formError}
        </div>
      ) : null}

      {!hasAny || personas.length === 0 ? (
        <PersonaEmptyState onCreate={openCreate} />
      ) : (
        <div className="persona-grid" data-testid="persona-grid">
          {personas.map((persona) => {
            const id = personaId(persona);
            return (
              <PersonaCard
                key={id || personaTitle(persona)}
                persona={persona}
                active={id !== '' && id === activeId}
                busy={busyId === id}
                menuOpen={menuFor === id}
                onOpen={() => {
                  setMenuFor(null);
                  setMessage(null);
                  setFormError(null);
                  setView({ kind: 'detail', personaId: id });
                }}
                onToggleMenu={() => setMenuFor((prev) => (prev === id ? null : id))}
                onActivate={() => void activate(persona)}
                onDelete={() => requestDelete(persona)}
              />
            );
          })}
        </div>
      )}

      {pendingDelete ? (
        <DeleteConfirm
          persona={pendingDelete}
          isActive={personaId(pendingDelete) === activeId}
          busy={busyId !== null}
          error={formError}
          onCancel={() => {
            setPendingDelete(null);
            setFormError(null);
          }}
          onConfirm={() => void confirmDelete()}
        />
      ) : null}
    </div>
  );
}
