/**
 * 权限与隐私：⑦ 类的设置面。
 */
import { useCallback, useEffect, useState } from 'react';
import { api } from '../api';
import { explainError, type ExplainedError } from '../errors';
import type { ConsentRecord } from '../types';
import '../settings.css';
import { AlertIcon, ArrowLeftIcon, RefreshIcon } from './Icons';
import { PrivateContinuity } from './PrivateContinuity';

interface ConsentPageProps {
  subjectId?: string;
  onBack: () => void;
}

const SCOPE_LABELS: Record<string, { label: string; hint: string }> = {
  camera: { label: '摄像头', hint: '允许它在对话中调用摄像头。默认关闭。' },
  location: { label: '位置', hint: '允许它读取位置。默认关闭。' },
  public_publish: {
    label: '公开发布',
    hint: '允许把内容发布到外部平台。授权后每条内容仍需二次确认与真实回执。',
  },
  'memory.cross_device': {
    label: '跨设备记忆召回',
    hint: '允许使用已核准的跨端资料。新接入的 QQ 需另选私聊来源，撤回会停止全部跨端接续。',
  },
  proactive_contact: { label: '主动联系', hint: '允许它在没有新消息时主动找你。' },
  media_upload: { label: '上传媒体', hint: '允许把本地媒体上传到外部服务。' },
  'media.inbound': {
    label: '描述收到的图片/音频/视频',
    hint: '允许描述你收到的媒体，包括群友发来的。撤回后，只处理发送者本人已授权的媒体。',
  },
  device: {
    label: '设备与真实世界动作',
    hint: '允许关灯、发指令到已连接设备等不可逆动作。默认关闭。',
  },
};

function StopProfileOrganization({ subjectId }: { subjectId: string }) {
  const [enabled, setEnabled] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  useEffect(() => {
    const controller = new AbortController();
    void api.naturalPersonProfile(subjectId, controller.signal).then(profile => {
      if (!controller.signal.aborted) setEnabled(profile.auto_organize === true);
    }).catch(() => { if (!controller.signal.aborted) setError('未能读取档案整理权限。'); });
    return () => controller.abort();
  }, [subjectId]);
  async function stop() {
    if (!window.confirm('停止整理并清除已整理的资料？手填档案会保留。')) return;
    setBusy(true);
    try {
      const current = await api.naturalPersonProfile(subjectId);
      if (current.auto_organize) await api.updateNaturalPersonProfile(subjectId, {
        revision: current.revision, generation: current.generation, auto_organize: false,
      });
      setEnabled(false);
      setError('');
    } catch (cause) {
      setError(explainError(cause).reason);
    } finally { setBusy(false); }
  }
  return <>
    {enabled && <button className="btn" type="button" disabled={busy}
      onClick={() => void stop()}>停止并清除我的私聊档案整理</button>}
    {error && <p role="alert">{error}</p>}
  </>;
}

export function ConsentPage({ onBack, subjectId }: ConsentPageProps) {
  const [records, setRecords] = useState<ConsentRecord[]>([]);
  const [scopes, setScopes] = useState<string[]>([]);
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState<ExplainedError | null>(null);
  const [message, setMessage] = useState<string | null>(null);

  const load = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const data = await api.consents();
      setRecords(data.consents);
      setScopes(data.known_scopes);
    } catch (err) {
      setError(explainError(err));
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  const toggle = async (scope: string, granted: boolean, renewRevision?: number) => {
    if (busy) return;
    setBusy(scope);
    setError(null);
    setMessage(null);
    try {
      await api.setConsent({ scope, granted, ...(renewRevision != null && { renew_revision: renewRevision }) });
      setMessage(
        granted
          ? `已授予「${SCOPE_LABELS[scope]?.label ?? scope}」`
          : `已撤销「${SCOPE_LABELS[scope]?.label ?? scope}」`,
      );
      await load();
    } catch (err) {
      setError(explainError(err));
    } finally {
      setBusy(null);
    }
  };

  const recordOf = (scope: string) => records.find((item) => item.scope === scope);

  return (
    <section className="page page--narrow">
      <header className="page__head">
        <button type="button" className="back-link" onClick={onBack}>
          <ArrowLeftIcon /> 返回个人设置
        </button>
        <h1 className="page__title">权限与隐私</h1>
        <p className="page__subtitle">
          授权记录可随时撤销，撤销后派生内容必须失效。默认全部关闭。
        </p>
      </header>

      {subjectId && <StopProfileOrganization key={subjectId} subjectId={subjectId} />}
      {subjectId && !loading && <PrivateContinuity key={subjectId + ':' + recordOf('memory.cross_device')?.revision} />}
      {loading ? <p className="page__hint">加载中…</p> : null}

      {error ? (
        <div className="banner banner--error">
          <AlertIcon />
          <div>
            <strong>{error.reason}</strong>
            {error.hint ? <div className="banner__detail">{error.hint}</div> : null}
          </div>
          <button type="button" className="button button--small" onClick={() => void load()}>
            <RefreshIcon /> 重试
          </button>
        </div>
      ) : null}

      {message ? <div className="banner banner--ok">{message}</div> : null}

      {!loading ? (
        <ul className="consent-rows">
          {scopes.map((scope) => {
            const record = recordOf(scope);
            const granted = record?.granted ?? false;
            const meta = SCOPE_LABELS[scope];
            const renew = scope === 'memory.cross_device' && granted && record?.needs_reconfirmation;
            return (
              <li
                key={scope}
                className="consent-row"
                data-state={granted ? 'granted' : 'denied'}
              >
                <div className="consent-row__main">
                  <div className="consent-row__title">
                    <span className="consent-row__name">{meta?.label ?? scope}</span>
                    <span
                      className={`consent-row__badge consent-row__badge--${granted ? 'granted' : 'denied'}`}
                    >
                      {granted ? '已授权' : '未授权'}
                    </span>
                    <span
                      className="consent-row__code"
                      title={`scope=${scope}${record ? ` · 修订 ${record.revision}` : ' · 未设置过'}${
                        record?.valid_until ? ` · 有效至 ${record.valid_until}` : ''
                      }`}
                    >
                      {record?.valid_until ? '有效至 ' + new Date(record.valid_until).toLocaleString('zh-CN') : ''}
                    </span>
                  </div>
                  <p className="consent-row__hint">{renew
                    ? '重新授权后，已重绑的账号才能继续使用关系设定。有效期不变。'
                    : meta?.hint ?? '后端登记但界面未说明的授权范围'}</p>
                </div>
                <div className="consent-row__action">
                  {renew && <button type="button" className="button button--small button--primary"
                    disabled={!!busy} onClick={() => void toggle(scope, true, record.revision)}>重新授权</button>}
                  <button
                    type="button"
                    className="button button--small"
                    disabled={busy === scope}
                    onClick={() => void toggle(scope, !granted)}
                  >
                    {busy === scope ? '处理中…' : granted ? '撤回' : '授予'}
                  </button>
                </div>
              </li>
            );
          })}
        </ul>
      ) : null}
    </section>
  );
}
