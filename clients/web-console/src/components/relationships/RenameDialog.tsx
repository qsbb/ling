import type { FormEvent } from 'react';
import type { ExplainedError } from '../../errors';
import { AlertIcon } from '../Icons';

interface RenameDialogProps {
  name: string;
  busy: boolean;
  error: ExplainedError | null;
  onNameChange: (name: string) => void;
  onCancel: () => void;
  onSubmit: (event: FormEvent) => void;
}

export function RenameDialog({
  name,
  busy,
  error,
  onNameChange,
  onCancel,
  onSubmit,
}: RenameDialogProps) {
  return (
    <dialog
      className="rename-dialog"
      open
      data-testid="rename-dialog"
      aria-labelledby="rename-dialog-title"
      onCancel={(event) => {
        event.preventDefault();
        if (!busy) onCancel();
      }}
    >
      <form onSubmit={onSubmit}>
        <h3 className="rename-dialog__title" id="rename-dialog-title">改姓名</h3>
        <label className="rename-dialog__label" htmlFor="rename-input">自然人姓名</label>
        <input
          id="rename-input"
          className="input"
          aria-label="自然人姓名"
          value={name}
          maxLength={128}
          autoFocus
          disabled={busy}
          onChange={(event) => onNameChange(event.target.value)}
          data-testid="rename-input"
        />
        <p className="page__hint">
          姓名只是标签；合并与拆开依据的是账号，不是名字。
        </p>
        {error ? (
          <div className="banner banner--error" role="alert" data-testid="rename-error">
            <AlertIcon />
            <div>
              <strong>{error.reason}</strong>
              {error.hint ? <div className="banner__detail">{error.hint}</div> : null}
            </div>
          </div>
        ) : null}
        <div className="rename-dialog__actions">
          <button
            type="button"
            className="btn"
            disabled={busy}
            onClick={onCancel}
          >
            取消
          </button>
          <button
            type="submit"
            className="btn btn--primary"
            disabled={busy || !name.trim()}
            data-testid="rename-save"
          >
            {busy ? '保存中…' : '保存'}
          </button>
        </div>
      </form>
    </dialog>
  );
}
