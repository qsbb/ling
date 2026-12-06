import type { ExplainedError } from '../../errors';
import {
  ACCOUNT_GATE_COPY,
  ACCOUNT_SETTINGS_HREF,
  memoryErrorCopy,
  type MemoryErrorCopy,
  type MemoryResource,
} from '../../memory/memoryHelpers';
import { navigate } from '../../route';
import { AlertIcon, RefreshIcon } from '../Icons';

export function ErrorHint({
  copy,
  error,
}: {
  copy: MemoryErrorCopy;
  error: ExplainedError | null;
}): React.ReactElement | null {
  if (!copy.hint) return null;
  if (error?.code === 'forbidden' && error.detail === 'must_change_password') {
    return (
      <p>
        {ACCOUNT_GATE_COPY.prefix}
        <a
          className="mem-error__link"
          href={ACCOUNT_SETTINGS_HREF}
          onClick={(event) => {
            event.preventDefault();
            navigate(ACCOUNT_SETTINGS_HREF);
          }}
        >
          {ACCOUNT_GATE_COPY.link}
        </a>
        {ACCOUNT_GATE_COPY.suffix}
      </p>
    );
  }
  return <p>{copy.hint}</p>;
}

export function SectionError({
  title,
  resource,
  error,
  onRetry,
}: {
  title: string;
  resource: MemoryResource;
  error: ExplainedError | null;
  onRetry: () => void;
}): React.ReactElement {
  const copy = memoryErrorCopy(resource, error);
  return (
    <div
      className="mem-error"
      role="alert"
      data-testid="mem-section-error"
      data-error-code={error?.code ?? 'unknown'}
      data-retriable={copy.retryable ? 'true' : 'false'}
    >
      <AlertIcon size={14} />
      <div>
        <strong>
          {title}读不到：{copy.reason}
        </strong>
        <ErrorHint copy={copy} error={error} />
        {error?.traceId ? <p className="mem-error__trace">trace：{error.traceId}</p> : null}
        <p className="mem-error__scope">这一块失败不影响页面其它分段；其余数据仍按各自状态显示。</p>
        {copy.retryable ? null : (
          <p className="mem-error__scope" data-testid="mem-section-no-retry">
            这类错误重试不会有不同结果：先按上面的说明处理，再回来重新读取。
          </p>
        )}
      </div>
      {copy.retryable ? (
        <button type="button" className="button button--small" onClick={onRetry}>
          <RefreshIcon /> 重试
        </button>
      ) : null}
    </div>
  );
}

export function InlineError({
  error,
  resource,
}: {
  error: ExplainedError | null;
  resource: MemoryResource;
}): React.ReactElement | null {
  if (!error) return null;
  const copy = memoryErrorCopy(resource, error);
  return (
    <div className="mem-error mem-error--inline" role="alert" data-error-code={error.code}>
      <AlertIcon size={13} />
      <div>
        <strong>{copy.reason}</strong>
        <ErrorHint copy={copy} error={error} />
      </div>
    </div>
  );
}

export function LoadingLines({ label }: { label: string }): React.ReactElement {
  return (
    <div className="mem-loading" role="status" data-testid="mem-section-loading">
      <span className="spinner" aria-hidden="true" />
      <span>{label}</span>
    </div>
  );
}
