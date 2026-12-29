/**
 * 个人偏好、隐私许可与账户。
 */
import { useCallback, useEffect, useState } from 'react';
import { api } from '../api';
import { PersonalCommitments } from './PersonalCommitments';
import { explainError, type ExplainedError } from '../errors';
import type {
  TaxonomyResponse,
  TimezoneSource,
  UserPreferencesResponse,
} from '../types';
import { AlertIcon, ArrowLeftIcon, RefreshIcon } from './Icons';
import '../settings.css';

interface SettingsHubProps {
  onBack?: () => void;
  onOpen: (path: string) => void;
}

interface SettingsEntry {
  key: string;
  label: string;
  verb: string;
  path: string;
  taxonomyKey?: string;
  testid?: string;
}

export interface SettingsGroup {
  key: string;
  title: string;
  note: string;
  entries: readonly SettingsEntry[];
}

export type SettingsTile = 'timezone' | 'commitments';

export interface SettingsCardSpec {
  key: string;
  label: string;
  verb: string;
  path: string;
  testid: string;
  taxonomyKey?: string;
  tile?: SettingsTile;
  badge?: string;
}

export interface SettingsSection {
  key: string;
  title: string;
  note: string;
  cards: readonly SettingsCardSpec[];
}

const CARD_BADGES: Partial<Record<string, string>> = {
  privacy: '权限清单',

};

export const SETTINGS_GROUPS: readonly SettingsGroup[] = [
  {
    key: 'security',
    title: '安全与隐私',
    note: '主体权利与凭据。同意可以撤回、密码可以改——都在一跳之内。',
    entries: [
      {
        key: 'privacy',
        taxonomyKey: 'privacy',
        label: '权限与隐私',
        verb: '查看和撤回你授予的权限。',
        path: '/settings/privacy',
        testid: 'open-privacy',
      },
      {
        key: 'account',
        label: '我的身份、登录名与密码',
        verb: '修改密码会让其他设备退出登录。',
        path: '/settings/account',
        testid: 'open-account',
      },
    ],
  },
];

function buildSettingsSections(): readonly SettingsSection[] {
  const group = (key: string) => SETTINGS_GROUPS.find((item) => item.key === key);
  const cardsOf = (key: string): SettingsCardSpec[] =>
    (group(key)?.entries ?? []).map((entry) => ({
      key: entry.key,
      label: entry.label,
      verb: entry.verb,
      path: entry.path,
      testid: entry.testid ?? `open-${entry.key}`,
      ...(entry.taxonomyKey ? { taxonomyKey: entry.taxonomyKey } : {}),
      ...(CARD_BADGES[entry.key] ? { badge: CARD_BADGES[entry.key] } : {}),
    }));

  return [
    {
      key: 'about-her',
      title: '时间偏好',
      note: '按你的当地时间显示，保存后生效。',
      cards: [
        {
          key: 'timezone',
          label: '时区',
          verb: '你的本地时区影响日期和免打扰时段。',
          path: '',
          testid: 'settings-card-timezone',
          tile: 'timezone',
        },
        {
          key: 'commitments',
          label: '我的提醒与约定',
          verb: '改期沿用原来的时区和预留时长。',
          path: '',
          testid: 'settings-card-commitments',
          tile: 'commitments',
        },
      ],
    },
    {
      key: 'security',
      title: '账号与隐私',
      note: '管理登录凭据和已授权的数据范围。',
      cards: cardsOf('security'),
    },
  ];
}

const SETTINGS_SECTIONS: readonly SettingsSection[] = buildSettingsSections();

export function settingsSections(): readonly SettingsSection[] {
  return SETTINGS_SECTIONS;
}


export interface TimezoneFormProps {
  draft: string;
  effective: string;
  source: TimezoneSource;
  env: string | null;
  common: string[];
  saving: boolean;
  dirty: boolean;
  message: { kind: 'ok' | 'error'; text: string; detail?: string } | null;
  onChange: (value: string) => void;
  onSave: () => void;
  onReset: () => void;
}

export function TimezoneForm({
  draft,
  effective,
  source,
  env,
  common,
  saving,
  dirty,
  message,
  onChange,
  onSave,
  onReset,
}: TimezoneFormProps) {
  const sourceDetail = source === 'preference'
    ? `你自己设的：${effective}。重启和回滚都不变。`
    : source === 'env' ? `来自环境变量 LING_USER_TIMEZONE=${env ?? ''}。填一个就以你为准。`
    : `没有设置过，使用默认值 ${effective}。`;
  const sourceText = source === 'preference' ? '个人设置' : source === 'env' ? '服务设置' : '默认时区';
  return (
    <section className="settings-tile settings-tile--timezone" data-settings-group="local-time">
      <details className="sys-tz">
        <summary><strong>{effective}</strong> · {sourceText}　<span>修改</span></summary>
      <form
        onSubmit={(event) => {
          event.preventDefault();
          onSave();
        }}
      >
        <div className="form-grid">
          <label className="field">
            <span className="field__label">时区（IANA 名，例：Asia/Shanghai）</span>
            <input
              className="field__input"
              value={draft}
              list="settings-timezone-options"
              placeholder={effective}
              autoComplete="off"
              spellCheck={false}
              data-testid="settings-timezone-input"
              onChange={(event) => onChange(event.target.value)}
            />
            <datalist id="settings-timezone-options">
              {common.map((tz) => (
                <option key={tz} value={tz} />
              ))}
            </datalist>
            <span className="field__label">{sourceDetail}</span>
          </label>
        </div>

        <div className="inline-form" role="status">
          <button
            type="submit"
            className="button button--primary button--small"
            disabled={saving || !dirty}
            data-testid="settings-timezone-save"
          >
            {saving ? '保存中…' : '保存时区'}
          </button>
          <button
            type="button"
            className="button button--small"
            disabled={saving || source!=='preference'}
            data-testid="settings-timezone-reset"
            onClick={onReset}
          >
            恢复默认
          </button>
          <span className="settings-tile__note">
            {dirty ? '有未保存的改动' : '保存即生效，不走草稿/发布'}
          </span>
        </div>
      </form>

      {message ? (
        <div className={`banner banner--${message.kind === 'ok' ? 'ok' : 'error'}`} role="status">
          <div>
            <strong>{message.text}</strong>
            {message.detail ? <div className="banner__detail">{message.detail}</div> : null}
          </div>
        </div>
      ) : null}
    </details>
    </section>
  );
}

export function TimezoneSection({onTimezone}: {onTimezone?: (value: string) => void}) {
  const [prefs, setPrefs] = useState<UserPreferencesResponse | null>(null);
  const [draft, setDraft] = useState('');
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<ExplainedError | null>(null);
  const [message, setMessage] = useState<TimezoneFormProps['message']>(null);

  const load = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const next = await api.userPreferences();
      setPrefs(next);
      onTimezone?.(next.timezone);
      setDraft(next.stored ?? '');
    } catch (err) {
      setError(explainError(err));
    } finally {
      setLoading(false);
    }
  }, [onTimezone]);

  useEffect(() => {
    void load();
  }, [load]);

  const submit = async (value: string) => {
    setSaving(true);
    setMessage(null);
    setError(null);
    try {
      const next = await api.setTimezone(value);
      setPrefs(next);
      onTimezone?.(next.timezone);
      setDraft(next.stored ?? '');
      setMessage({
        kind: 'ok',
        text:
          next.source === 'preference'
            ? `已保存：现在按 ${next.timezone} 计算「今天」和免打扰时段`
            : `已清空：回退到 ${next.source === 'env' ? '环境变量' : '默认值'} ${next.timezone}`,
      });
    } catch (err) {
      const explained = explainError(err);
      setMessage({
        kind: 'error',
        text: `保存失败：${explained.reason}`,
        ...(explained.detail ?? explained.hint
          ? { detail: explained.detail ?? explained.hint ?? undefined }
          : {}),
      });
    } finally {
      setSaving(false);
    }
  };

  if (loading) {
    return (
      <div className="settings-tile settings-tile--timezone" data-settings-group="local-time">
        <div className="page__loading">
          <span className="spinner" aria-hidden="true" /> 正在读取时区…
        </div>
      </div>
    );
  }

  if (error || !prefs) {
    return (
      <section className="settings-tile settings-tile--timezone" data-settings-group="local-time">
        <div className="banner banner--error" role="status">
          <AlertIcon />
          <div>
            <strong>没能读取你的时区设置</strong>
            <div className="banner__detail">
              {error?.reason ?? '接口没有返回内容'}。下面的入口仍然可用。
            </div>
          </div>
          <button type="button" className="button button--small" onClick={() => void load()}>
            <RefreshIcon /> 重试
          </button>
        </div>
      </section>
    );
  }

  return (
    <TimezoneForm
      draft={draft}
      effective={prefs.timezone}
      source={prefs.source}
      env={prefs.env}
      common={prefs.common}
      saving={saving}
      dirty={draft.trim() !== (prefs.stored ?? '')}
      message={message ?? null}
      onChange={(value) => {
        setDraft(value);
        setMessage(null);
      }}
      onSave={() => void submit(draft.trim())}
      onReset={() => void submit('')}
    />
  );
}

export function SettingsCard({
  spec,
  onOpen,
  decorate,
  tile,
}: {
  spec: SettingsCardSpec;
  onOpen: (path: string) => void;
  decorate: (spec: SettingsCardSpec) => SettingsCardSpec;
  tile?: React.ReactNode;
}) {
  const card = decorate(spec);
  const isTile = Boolean(spec.tile);
  const inner = (
    <>
      <span className="settings-card__head">
        <span className="settings-card__label">{card.label}</span>
        <span className="settings-card__meta">
          {card.badge ? <span className="settings-card__badge">{card.badge}</span> : null}
          {isTile ? null : (
            <span className="settings-card__arrow" aria-hidden="true">
              →
            </span>
          )}
        </span>
      </span>
      <span className="settings-card__verb">{card.verb}</span>
      {tile ? <div className="settings-card__tile">{tile}</div> : null}
    </>
  );

  if (isTile) {
    return (
      <section
        className="settings-card settings-card--tile"
        data-testid={card.testid}
        data-settings-card={card.key}
        aria-label={card.label}
      >
        {inner}
      </section>
    );
  }

  return (
    <button
      type="button"
      className="settings-card"
      data-testid={card.testid}
      data-settings-card={card.key}
      data-taxonomy-key={card.taxonomyKey ?? undefined}
      onClick={() => onOpen(card.path)}
    >
      {inner}
    </button>
  );
}

interface SettingsPulseState {
  grantedConsents: number | null;
  totalConsents: number | null;
}

const INITIAL_PULSE: SettingsPulseState = {
  grantedConsents: null,
  totalConsents: null,
};

export function SettingsHub({ onBack, onOpen }: SettingsHubProps) {
  const [timezone, setTimezone] = useState<string>();
  const [taxonomy, setTaxonomy] = useState<TaxonomyResponse | null>(null);
  const [error, setError] = useState<ExplainedError | null>(null);
  const [pulse, setPulse] = useState<SettingsPulseState>(INITIAL_PULSE);

  const load = useCallback(async () => {
    setError(null);
    try {
      setTaxonomy(await api.taxonomy());
    } catch (err) {
      setError(explainError(err));
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  useEffect(() => {
    let active = true;
    void api.consents().then((cons) => {
      if (active) setPulse({
        grantedConsents: cons.consents.filter((c) => c.granted).length,
        totalConsents: cons.known_scopes.length,
      });
    }).catch(() => { /* No count is shown when consent metadata is unavailable. */ });
    return () => {
      active = false;
    };
  }, []);

  const liveBadgeFor = (key: string, fallback?: string): string | undefined => {
    if (key === 'privacy' && pulse.grantedConsents !== null && pulse.totalConsents !== null) {
      return `${pulse.grantedConsents} / ${pulse.totalConsents} 已授权`;
    }
    return fallback;
  };

  const decorate = (spec: SettingsCardSpec): SettingsCardSpec => {
    const liveBadge = liveBadgeFor(spec.key, spec.badge);
    const withBadge = liveBadge !== undefined ? { ...spec, badge: liveBadge } : spec;
    if (!spec.taxonomyKey) return withBadge;
    const category = taxonomy?.categories.find((item) => item.key === spec.taxonomyKey);
    if (!category) return withBadge;
    return { ...withBadge, label: category.label, verb: category.verb };
  };

  const sections = settingsSections();

  return (
    <section className="page settings-page">
      <header className="settings-page__head">
        <div className="settings-page__head-top">
          <div className="settings-page__title-row">
            <h1 className="page__title">个人设置</h1>
            {onBack && <button type="button" className="back-link settings-hub__back" onClick={onBack}>
              <ArrowLeftIcon /> 返回系统
            </button>}
          </div>
        </div>
      </header>



      {error ? (
        <div className="banner banner--error" role="status">
          <AlertIcon />
          <div>
            <strong>没能读取后端对设置类别的说明</strong>
            <div className="banner__detail">
              {error.reason}
              。下面的入口仍然可用，只是少了后端维护的那句说明。
            </div>
          </div>
          <button type="button" className="button button--small" onClick={() => void load()}>
            <RefreshIcon /> 重试
          </button>
        </div>
      ) : null}

      <div className="settings-sections">
        {sections.map((section) => (
          <section
            key={section.key}
            className={`settings-group ${
              section.key === 'about-her' ? 'settings-group--runtime' : 'settings-group--ops'
            }`}
            aria-label={section.title}
            data-settings-group={section.key}
            data-settings-layer={section.key === 'about-her' ? 'runtime' : 'operations'}
          >
            <div className="settings-grid">
              {section.cards.map((spec) => (
                <SettingsCard
                  key={spec.key}
                  spec={spec}
                  onOpen={onOpen}
                  decorate={decorate}
                  tile={
                    spec.tile === 'timezone' ? (
                      <div className="ms-timezone">
                        <TimezoneSection onTimezone={setTimezone} />
                      </div>
                    ) : spec.tile === 'commitments' ? <PersonalCommitments timezone={timezone} /> : undefined
                  }
                />
              ))}
            </div>
          </section>
        ))}
      </div>

    </section>
  );
}
