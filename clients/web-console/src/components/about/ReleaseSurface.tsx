import { useLayoutEffect, useRef, type ReactNode } from 'react';
import { navigate } from '../../route';
import { shortSha } from '../../about/source';
import { imageVersionLabel } from '../../about/image';
import { ArrowLeftIcon, CloseIcon } from '../Icons';

export function ReleaseHeader({ source, version, commit, onBack }: {
  source?: boolean; version?: string | null; commit?: string | null; onBack: () => void;
}) {
  return (
    <>
      <header className="release-head">
        <h1 className="page__title">版本与更新</h1>
        <button type="button" className="back-link" onClick={onBack}><ArrowLeftIcon /> 返回设置</button>
      </header>
      <section className="panel release-id" aria-label="当前版本">
        <div><b>ling</b><strong>{imageVersionLabel(version ?? null) ?? '版本未知'}</strong>
          <span>{source ? '源码部署' : '镜像部署'}</span></div>
        <small>当前版本{commit ? <> · <code title={commit}>{shortSha(commit)}</code></> : null}</small>
      </section>
    </>
  );
}

export function ReleaseImpact({ online }: { online?: boolean | null }) {
  return (
    <dl className="release-impact">
      <div><dt>更新前备份</dt><dd>安装时创建</dd></div>
      <div><dt>服务影响</dt><dd>短暂停机</dd></div>
      <div><dt>更新服务</dt><dd>{online === true ? '在线' : online === false ? '离线' : '待确认'}</dd></div>
    </dl>
  );
}

export function ReleaseRecord({ id, children, owner }: {
  id?: string | null; children?: ReactNode; owner: boolean;
}) {
  const path = '/settings/maintenance?view=tasks' + (id ? '&update=' + encodeURIComponent(id) : '');
  return (
    <section className="panel release-record">
      <header>
        <h2>更新记录</h2>
        {owner && <a href={path} onClick={(event) => {
          if (event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
          event.preventDefault();
          navigate(path);
        }}>维护任务 →</a>}
      </header>
      {id && <code>{id}</code>}
      {children ?? <p>当前没有可显示的更新记录。</p>}
    </section>
  );
}

/** Native modal retains the browser's focus boundary and restores focus on cancel. */
export function InstallPlan({ children, current, target, submitting, onClose, title = '安装计划' }: {
  title?: string;
  current: string | null; target: string | null;
  children: ReactNode; submitting: boolean; onClose: () => void;
}) {
  const ref = useRef<HTMLDialogElement>(null);
  useLayoutEffect(() => {
    const el = ref.current;
    if (!el) return;
    el.showModal();
    return () => el.close();
  }, []);
  return (
    <dialog ref={ref} className="release-plan" aria-labelledby="plan-title" onCancel={(e) => {
      e.preventDefault();
      if (!submitting) onClose();
    }}>
      <header className="release-plan__head">
        <svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor"
          strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
          <path d="M12 3v12m-5-5 5 5 5-5M4 15v3a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-3" />
        </svg>
        <div>
          <h2 id="plan-title">{title}</h2>
          <span>{current ?? '当前版本'} → <strong>{target ?? '目标版本'}</strong></span>
        </div>
        <button type="button" onClick={onClose} disabled={submitting} aria-label={'关闭' + title}>
          <CloseIcon />
        </button>
      </header>
      {children}
    </dialog>
  );
}
