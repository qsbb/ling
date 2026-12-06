import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from 'react';
import { api } from '../../api';
import { explainError, type ExplainedError } from '../../errors';
import { accountTail, platformLabel, summarizePlatforms } from '../../relationshipSummary';
import type { AccountRow, SubjectRow } from '../../types';
import { AlertIcon } from '../Icons';

export const MERGE_CANDIDATE_LIMIT = 20;
const SEARCH_DEBOUNCE_MS = 250;

export interface MergeParty {
  subjectId: string;
  displayName: string;
  accounts: AccountRow[];
  trustLevel?: string;
}

function partyOf(subject: SubjectRow): MergeParty {
  return {
    subjectId: subject.subject_id,
    displayName: (subject.display_name ?? '').trim(),
    accounts: subject.accounts ?? [],
    trustLevel: subject.trust_level,
  };
}

function PartyAccounts({ party }: { party: MergeParty }) {
  const platforms = summarizePlatforms(party.accounts);
  if (party.accounts.length === 0) {
    return <p className="merge-dialog__empty">没有绑定账号</p>;
  }
  return (
    <ul className="merge-dialog__accounts">
      {party.accounts.map((account) => (
        <li key={account.account_id} className="merge-dialog__account">
          <span className="merge-dialog__platform">{platformLabel(account.connector_instance)}</span>
          <code className="merge-dialog__id">{account.external_account_id}</code>
          <span
            className={
              account.proof === 'proven' || account.proof === 'admin'
                ? 'badge badge--ok'
                : 'badge badge--muted'
            }
          >
            {account.proof === 'proven' || account.proof === 'admin' ? '已验证' : '未验证'}
          </span>
          {account.revoked ? <span className="badge badge--muted">已解绑</span> : null}
        </li>
      ))}
      {platforms.length > 1 ? (
        <li className="merge-dialog__platforms">
          {platforms.map((row) => `${row.platform} ${row.accounts}`).join(' · ')}
        </li>
      ) : null}
    </ul>
  );
}

interface MergeConfirmDialogProps {
  source: MergeParty;
  target: MergeParty | null;
  busy: boolean;
  error: ExplainedError | null;
  children: ReactNode;
  onCancel: () => void;
  onConfirm: () => void;
}

export function MergeConfirmDialog({
  source,
  target,
  busy,
  error,
  children,
  onCancel,
  onConfirm,
}: MergeConfirmDialogProps) {
  return (
    <dialog
      className="merge-dialog"
      open
      data-testid="merge-confirm"
      aria-labelledby="merge-confirm-title"
      onCancel={(event) => {
        event.preventDefault();
        if (!busy) onCancel();
      }}
    >
      <h3 className="merge-dialog__title" id="merge-confirm-title">
        {target
          ? `把「${source.displayName || '未命名'}」认成「${target.displayName || '未命名'}」？`
          : '确认这两个账号属于同一个人'}
      </h3>

      <div className="merge-dialog__parties">
        <section className="merge-dialog__party" data-testid="merge-confirm-source">
          <header>
            <span className="merge-dialog__role">并入的一方</span>
            <strong>{source.displayName || '未命名'}</strong>
          </header>
          <PartyAccounts party={source} />
        </section>
        <section className="merge-dialog__party merge-dialog__party--target" data-testid="merge-confirm-target">
          <header>
            <span className="merge-dialog__role">保留的一方</span>
            <strong>{target ? target.displayName || '未命名' : '还没选'}</strong>
          </header>
          {target ? <PartyAccounts party={target} /> : <p className="merge-dialog__empty">在下面选一个目标</p>}
        </section>
      </div>

      {children}

      <p className="merge-dialog__note">
        合并后，并入一方的账号与记忆仍留在原处，只是解析身份时跟随到保留的一方。随时可以拆开。
      </p>

      {error ? (
        <div className="banner banner--error" role="alert" data-testid="merge-confirm-error">
          <AlertIcon />
          <div>
            <strong>{error.reason}</strong>
            {error.hint ? <div className="banner__detail">{error.hint}</div> : null}
          </div>
        </div>
      ) : null}

      <div className="merge-dialog__actions">
        <button type="button" className="button button--small" onClick={onCancel} disabled={busy}>
          取消
        </button>
        <button
          type="button"
          className="button button--small"
          onClick={onConfirm}
          disabled={busy || !target}
          data-testid="merge-confirm-ok"
        >
          {busy ? '合并中…' : '确认合并'}
        </button>
      </div>
    </dialog>
  );
}

interface CandidateSearchProps {
  sourceId: string;
  selected: MergeParty | null;
  onSelect: (party: MergeParty | null) => void;
  initialCandidates: readonly SubjectRow[];
  disabled?: boolean;
}

export function CandidateSearch({
  sourceId,
  selected,
  onSelect,
  initialCandidates,
  disabled,
}: CandidateSearchProps) {
  const [query, setQuery] = useState('');
  const [debounced, setDebounced] = useState('');
  const [rows, setRows] = useState<SubjectRow[]>([]);
  const [total, setTotal] = useState(0);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<ExplainedError | null>(null);
  const [searched, setSearched] = useState(false);
  const requestId = useRef(0);

  useEffect(() => {
    const timer = setTimeout(() => setDebounced(query.trim()), SEARCH_DEBOUNCE_MS);
    return () => clearTimeout(timer);
  }, [query]);

  useEffect(() => {
    if (!debounced) {
      setRows([]);
      setTotal(0);
      setSearched(false);
      setError(null);
      setLoading(false);
      return;
    }
    const ticket = ++requestId.current;
    const controller = new AbortController();
    setLoading(true);
    setError(null);
    void api
      .subjects({ limit: MERGE_CANDIDATE_LIMIT, offset: 0, q: debounced }, controller.signal)
      .then((data) => {
        if (controller.signal.aborted || ticket !== requestId.current) return;
        setRows(data.subjects);
        setTotal(data.total);
        setSearched(true);
      })
      .catch((err: unknown) => {
        if (controller.signal.aborted || ticket !== requestId.current) return;
        setError(explainError(err));
      })
      .finally(() => {
        if (!controller.signal.aborted && ticket === requestId.current) {
          setLoading(false);
        }
      });
    return () => controller.abort();
  }, [debounced]);

  const candidates = useMemo(() => {
    const source = debounced ? rows : initialCandidates;
    return source.filter((row) => row.subject_id !== sourceId && !row.merged_into);
  }, [debounced, rows, initialCandidates, sourceId]);

  const pick = useCallback(
    (row: SubjectRow) => {
      if (selected?.subjectId === row.subject_id) {
        onSelect(null);
        return;
      }
      onSelect(partyOf(row));
    },
    [onSelect, selected],
  );

  return (
    <div className="merge-candidates" data-testid="merge-candidates">
      <label className="merge-candidates__label" htmlFor="merge-candidate-search">
        合并到谁
      </label>
      <input
        id="merge-candidate-search"
        className="input input--small"
        type="search"
        value={query}
        placeholder="搜姓名、ID 或账号（跨全部人）"
        disabled={disabled}
        onChange={(event) => setQuery(event.target.value)}
        data-testid="merge-candidate-search"
      />

      {loading ? <p className="page__hint" data-testid="merge-candidates-loading">正在搜索…</p> : null}

      {error ? (
        <div className="banner banner--error" role="alert">
          <AlertIcon />
          <div>
            <strong>{error.reason}</strong>
            {error.hint ? <div className="banner__detail">{error.hint}</div> : null}
          </div>
        </div>
      ) : null}

      {!loading && !error && searched ? (
        <p className="page__hint" data-testid="merge-candidates-count">
          {total === 0
            ? `没有匹配「${debounced}」的人。`
            : total > candidates.length
              ? `共 ${total} 人匹配，先显示 ${candidates.length} 个——再输入几个字缩小范围。`
              : `共 ${total} 人匹配。`}
        </p>
      ) : null}

      {!loading && !error && candidates.length === 0 && !searched ? (
        <p className="page__hint" data-testid="merge-candidates-empty">
          已加载的人里没有可选的目标——用上面的搜索找人（会搜全部人，不只是这一页）。
        </p>
      ) : null}

      {candidates.length > 0 ? (
        <ul className="merge-candidates__list" role="listbox" aria-label="可合并的目标">
          {candidates.map((row) => {
            const summary = summarizePlatforms(row.accounts ?? []);
            const isSelected = selected?.subjectId === row.subject_id;
            return (
              <li key={row.subject_id}>
                <button
                  type="button"
                  role="option"
                  aria-selected={isSelected}
                  className={
                    isSelected
                      ? 'merge-candidates__option merge-candidates__option--selected'
                      : 'merge-candidates__option'
                  }
                  disabled={disabled}
                  onClick={() => pick(row)}
                  data-testid="merge-candidate"
                  data-subject-id={row.subject_id}
                >
                  <span className="merge-candidates__name">{(row.display_name ?? '').trim() || '未命名'}</span>
                  <span className="merge-candidates__meta">
                    {summary.length === 0 ? '没有绑定账号' : `${(row.accounts ?? []).length} 个号`}
                  </span>
                  <span className="merge-candidates__ids">
                    {(row.accounts ?? [])
                      .map((account) => `${platformLabel(account.connector_instance)} ${accountTail(account.external_account_id)}`)
                      .join(' / ')}
                  </span>
                </button>
              </li>
            );
          })}
        </ul>
      ) : null}
    </div>
  );
}
