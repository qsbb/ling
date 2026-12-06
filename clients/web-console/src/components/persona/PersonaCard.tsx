import { personaId } from '../../api';
import type { PersonaSummary } from '../../types';
import { CheckIcon, PencilIcon, PlusIcon } from '../Icons';
import {
  formatPersonaTime,
  personaBadges,
  personaHasContent,
  personaSummary,
  personaTitle,
} from './helpers';

function KebabDots() {
  return (
    <span className="persona-kebab__dots" aria-hidden="true">
      <i />
      <i />
      <i />
    </span>
  );
}

interface PersonaCardProps {
  persona: PersonaSummary;
  active: boolean;
  busy: boolean;
  menuOpen: boolean;
  onOpen: () => void;
  onToggleMenu: () => void;
  onActivate: () => void;
  onDelete: () => void;
}

export function PersonaCard({
  persona,
  active,
  busy,
  menuOpen,
  onOpen,
  onToggleMenu,
  onActivate,
  onDelete,
}: PersonaCardProps) {
  const id = personaId(persona);
  const title = personaTitle(persona);
  const summary = personaSummary(persona.system_prompt);
  const pendingSummary =
    summary === '' && personaHasContent(persona)
      ? typeof persona.system_prompt_chars === 'number' && persona.system_prompt_chars > 0
        ? `已写 ${persona.system_prompt_chars} 字，点开查看`
        : '点开查看人设内容'
      : '';
  const created = formatPersonaTime(persona.created_at);
  const badges = personaBadges(persona);
  const className = [
    'persona-card',
    active ? 'persona-card--active' : '',
    menuOpen ? 'persona-card--menu-open' : '',
  ]
    .filter(Boolean)
    .join(' ');

  return (
    <article
      className={className}
      data-testid={`persona-card-${id}`}
      data-active={active ? 'true' : 'false'}
      aria-busy={busy ? 'true' : undefined}
      onClick={(event) => {
        if (menuOpen) return;
        if ((event.target as HTMLElement).closest('.persona-card__menu')) return;
        onOpen();
      }}
    >
      <div className="persona-card__head">
        <button
          type="button"
          className="persona-card__title"
          onClick={(event) => {
            event.stopPropagation();
            if (menuOpen) return;
            onOpen();
          }}
          data-testid={`persona-edit-${id}`}
        >
          {title}
        </button>

        {active ? (
          <span className="persona-card__active" data-testid={`persona-active-${id}`}>
            <CheckIcon size={12} /> 当前使用
          </span>
        ) : null}

        <div className={`persona-card__menu${menuOpen ? ' persona-card__menu--open' : ''}`}>
          <button
            type="button"
            className="persona-card__kebab"
            aria-haspopup="menu"
            aria-expanded={menuOpen}
            aria-label={`${title} 的更多操作`}
            disabled={busy}
            onClick={(event) => {
              event.stopPropagation();
              onToggleMenu();
            }}
            data-testid={`persona-menu-${id}`}
          >
            <KebabDots />
          </button>
          {menuOpen ? (
            <div className="persona-card__dropdown" role="menu">
              <button
                type="button"
                role="menuitem"
                className="persona-card__menu-item"
                onClick={(event) => {
                  event.stopPropagation();
                  onOpen();
                }}
              >
                <PencilIcon size={14} /> 编辑
              </button>
              <button
                type="button"
                role="menuitem"
                className="persona-card__menu-item"
                disabled={active}
                title={active ? '这套人格正在生效' : undefined}
                onClick={(event) => {
                  event.stopPropagation();
                  onActivate();
                }}
                data-testid={`persona-activate-${id}`}
              >
                <CheckIcon size={14} /> {active ? '正在使用' : '设为当前'}
              </button>
              <button
                type="button"
                role="menuitem"
                className="persona-card__menu-item persona-card__menu-item--danger"
                onClick={(event) => {
                  event.stopPropagation();
                  onDelete();
                }}
                data-testid={`persona-delete-${id}`}
              >
                删除
              </button>
            </div>
          ) : null}
        </div>
      </div>

      {summary || pendingSummary ? (
        <p
          className={`persona-card__summary${summary ? '' : ' persona-card__summary--pending'}`}
          data-testid={`persona-summary-${id}`}
        >
          {summary || pendingSummary}
        </p>
      ) : (
        <p
          className="persona-card__summary persona-card__summary--empty"
          data-testid={`persona-summary-${id}`}
        >
          （未设置人设：不会注入任何角色设定）
        </p>
      )}

      {badges.length > 0 ? (
        <ul className="persona-card__badges">
          {badges.map((badge) => (
            <li className="persona-badge" key={badge}>
              {badge}
            </li>
          ))}
        </ul>
      ) : null}

      {created || persona.published === false ? (
        <div className="persona-card__foot">
          <span className="persona-card__time">
            {created ? `创建时间：${created}` : ''}
          </span>
          {persona.published === false ? (
            <span className="persona-badge persona-badge--muted">未发布</span>
          ) : null}
        </div>
      ) : null}
    </article>
  );
}

interface PersonaEmptyStateProps {
  onCreate: () => void;
  disabled?: boolean;
}

export function PersonaEmptyState({ onCreate, disabled = false }: PersonaEmptyStateProps) {
  return (
    <div className="persona-empty" data-testid="persona-empty">
      <h3 className="persona-empty__title">暂无人设</h3>
      <p className="persona-empty__text">
        还没有创建人格。没有人设时，模型只会收到功能提示词，不会注入任何角色设定。
      </p>
      <button
        type="button"
        className="button button--primary persona-empty__action"
        onClick={onCreate}
        disabled={disabled}
        data-testid="persona-empty-create"
      >
        <PlusIcon size={16} /> 新建人设
      </button>
    </div>
  );
}

interface DeleteConfirmProps {
  persona: PersonaSummary;
  isActive: boolean;
  busy: boolean;
  error: string | null;
  onCancel: () => void;
  onConfirm: () => void;
}

export function DeleteConfirm({
  persona,
  isActive,
  busy,
  error,
  onCancel,
  onConfirm,
}: DeleteConfirmProps) {
  const title = personaTitle(persona);
  return (
    <dialog
      className="persona-dialog"
      open
      data-testid="persona-delete-confirm"
      onCancel={(event) => {
        event.preventDefault();
        if (!busy) onCancel();
      }}
    >
      <h3 className="persona-dialog__title">删除「{title}」？</h3>
      <p className="persona-dialog__text">
        删除后这套人格的设定无法恢复。
        {isActive
          ? '它正在生效：如果服务端要求先切换到别的人格，这次删除会被拒绝并给出原因。'
          : '当前生效的不是这一套，删除不影响她现在的设定。'}
      </p>
      {error ? (
        <div className="banner banner--error" role="alert" data-testid="persona-delete-error">
          {error}
        </div>
      ) : null}
      <div className="persona-dialog__actions">
        <button type="button" className="button button--small" onClick={onCancel} disabled={busy}>
          取消
        </button>
        <button
          type="button"
          className="button button--small button--danger"
          onClick={onConfirm}
          disabled={busy}
          data-testid="persona-delete-confirm-ok"
        >
          {busy ? '删除中…' : '确认删除'}
        </button>
      </div>
    </dialog>
  );
}
