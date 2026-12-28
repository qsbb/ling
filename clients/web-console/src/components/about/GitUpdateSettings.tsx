import { useLayoutEffect, useRef, useState } from 'react';
import type { GitSetting, GitUpdateView } from '../../types';
import { CheckIcon, CloseIcon } from '../Icons';
import { Mark } from './GitMark';

export const DEFAULT_REPOSITORY = 'https://github.com/qsbb/ling.git';

type Parsed = { url?: string; host?: string; http?: boolean; error?: string };

// This only checks the address. DNS and Git operations belong to the host.
function parseRepository(value: string): Parsed {
  const raw = value.trim();
  if (!raw) return { error: '请填写 Git 仓库地址。' };
  if (raw.length > 400) return { error: '请使用不超过 400 个字符的仓库地址。' };
  if (/[?#@]/.test(raw)) return { error: '请移除账号、密码、令牌、查询参数和片段。' };
  if (!/^https?:\/\/[^/]+\//i.test(raw)) return { error: '请填写完整的 HTTP 或 HTTPS 仓库地址。' };
  const path = raw.replace(/\/$/, '').split('/').slice(3);
  if (!path.length || path.some(p => !/^[A-Za-z0-9._~-]+$/.test(p) || p === '.' || p === '..')) {
    return { error: '请核对仓库路径，例如 /team/ling.git。' };
  }
  try {
    const url = new URL(raw);
    const authority = raw.split('/')[2]?.toLowerCase();
    const standard = url.protocol === 'https:' ? '443' : '80';
    if (!url.hostname || url.port === '0' ||
        (authority !== url.host && authority !== url.hostname + ':' + standard) ||
        /(^|\.)localhost$|^127\.|^169\.254\.|^0\.0\.0\.0$|^\[::1?\]$/.test(url.hostname)) {
      return { error: '请核对域名和端口，不能使用本机回环地址。' };
    }
    const address = url.href.replace(/\/$/, '');
    if (address === DEFAULT_REPOSITORY) return { error: '这是默认来源，请直接选择「默认仓库 · GitHub」。' };
    return { url: address, host: url.host, http: url.protocol === 'http:' };
  } catch {
    return { error: '地址格式有误，请检查域名和端口。' };
  }
}

export function SourceNotice({ url, local = false }: { url: string; local?: boolean }) {
  if (url === DEFAULT_REPOSITORY) return (
    <p className="up-plan-repo"><Mark name="branch" size={15} /><bdi dir="ltr">{url}</bdi></p>
  );
  return (
    <div className="up-origin">
      <span><Mark name="branch" size={15} />{local ? '本机版本原来源' : '自定义更新源'}</span>
      <bdi dir="ltr">{url}</bdi>
      {url.startsWith('http:') && <strong>HTTP 未加密</strong>}
    </div>
  );
}

interface Props {
  view: GitUpdateView;
  disabled?: boolean;
  close: () => void;
  save: (setting: GitSetting) => void;
}

export function GitUpdateSettings({ view, close, save, disabled }: Props) {
  const dialog = useRef<HTMLDialogElement>(null);
  const input = useRef<HTMLTextAreaElement>(null);
  const source = view.source_url;
  const current = !source ? 'host' : source === DEFAULT_REPOSITORY ? 'default' : 'custom';
  const [mode, setMode] = useState<'host' | 'custom' | 'default'>(current);
  const [draft, setDraft] = useState(current === 'custom' ? source! : '');
  const [trusted, setTrusted] = useState('');
  const [touched, setTouched] = useState(false);
  const parsed = parseRepository(draft);
  const custom = mode === 'custom';
  const editing = current !== mode || (custom && parsed.url !== source);
  const allowed = editing && (!custom || Boolean(parsed.url && trusted === parsed.url));
  const error = custom && (draft || touched) ? parsed.error : '';

  useLayoutEffect(() => {
    const node = dialog.current!;
    node.showModal();
    return () => node.close();
  }, []);
  useLayoutEffect(() => {
    const el = input.current;
    if (!el) return;
    const fit = () => {
      el.style.height = 'auto';
      el.style.height = (el.scrollHeight + 2) + 'px';
    };
    fit();
    window.addEventListener('resize', fit);
    return () => window.removeEventListener('resize', fit);
  }, [draft, mode]);

  function select(choice: 'default' | 'custom') {
    if (choice === mode) return;
    setMode(choice);
    setTrusted('');
    setTouched(false);
  }

  return (
    <dialog ref={dialog} className="release-plan up-sheet" aria-labelledby="up-dialog-title"
      onCancel={event => { event.preventDefault(); close(); }}>
      <header>
        <h2 id="up-dialog-title">更新设置</h2>
        <button type="button" aria-label="关闭" onClick={close}><CloseIcon size={19} /></button>
      </header>
      <div className="up-sheet-body">
        <div className="up-source-options">
          <div className="up-source-heading"><b>更新来源</b><span><Mark name="branch" size={15} />{view.branch}</span></div>
          <div role="group" aria-label="更新来源" className="up-choice">
            <button type="button" aria-pressed={mode === 'default'} onClick={() => select('default')}>
              {mode === 'default' && <CheckIcon size={15} />}默认仓库 · GitHub
            </button>
            <button type="button" aria-pressed={custom} onClick={() => select('custom')}>
              {custom && <CheckIcon size={15} />}自定义 URL
            </button>
          </div>
          {mode === 'default' && <div className="up-default-repo"><Mark name="branch" size={15} />
            <bdi dir="ltr">{DEFAULT_REPOSITORY}</bdi></div>}
          {mode === 'host' && <p className="up-current-host">当前沿用宿主配置的仓库，地址仅保存在宿主。</p>}
          {custom && <>
            <div className="up-field">
              <label htmlFor="up-url">Git 仓库 URL</label>
              <textarea ref={input} id="up-url" dir="ltr" rows={1} inputMode="url"
                autoComplete="off" autoCapitalize="off" spellCheck={false} value={draft}
                placeholder="https://git.example.org/team/ling.git"
                aria-invalid={Boolean(error)} aria-describedby="up-url-help"
                onBlur={() => setTouched(true)}
                onChange={e => { setTrusted(''); setDraft(e.target.value); setTouched(true); }} />
              <p id="up-url-help" role="status" data-error={Boolean(error)}>
                {error || '请使用仓库的克隆地址，勿填写账号、密码或令牌。'}
              </p>
            </div>
            <div className="up-caution">
              <Mark name="warn" size={18} />
              <div>
                <strong>只使用你信任的仓库</strong>
                <p>准备或安装更新时，服务器会执行仓库中的代码。恶意代码可能读取聊天记录和密钥。</p>
                {parsed.http && <p className="up-http">HTTP 传输未加密，建议改用 HTTPS。</p>}
              </div>
            </div>
            {editing && <label className="up-trust">
              <input type="checkbox" disabled={!parsed.url} checked={Boolean(parsed.url && trusted === parsed.url)}
                onChange={e => setTrusted(e.target.checked ? parsed.url! : '')} />
              <span>{parsed.host ? <>我信任 <bdi dir="ltr">{parsed.host}</bdi> 上的此仓库</> : '我已核对地址并信任此仓库'}</span>
            </label>}
          </>}
        </div>
        {editing ? <div className="up-save">
          <p>切换后会关闭提前准备，需重新检查更新。当前服务继续运行。</p>
          <div className="panel__actions">
            <button type="button" className="button" onClick={close}>取消</button>
            <button type="button" className="button button--primary" disabled={disabled || !allowed}
              onClick={() => allowed && save({ action: 'source', url: custom ? parsed.url! : null, trusted: custom })}>
              {custom ? '确认切换' : '恢复默认来源'}
            </button>
          </div>
        </div> : <>
          <div className="up-pair"><span>部署方式</span><b>Git 源码</b></div>
          {view.auto_prepare !== undefined && <div className="up-pair">
            <div><b>提前准备更新</b><p>每 5 分钟检查一次，发现新提交后提前下载并构建。启用新版仍需你确认。</p></div>
            <button type="button" role="switch" disabled={disabled} aria-label="提前准备更新" aria-checked={view.auto_prepare}
              onClick={() => save({ action: 'preparation', enabled: !view.auto_prepare })}><i /></button>
          </div>}
        </>}
      </div>
    </dialog>
  );
}
