import { describeLimit, validLimit } from './GroupLimitInput';
import { GroupAccounts } from './GroupAccounts';
import { useCallback, useMemo, useRef, useState, type SetStateAction } from 'react';
import { explainError, type ExplainedError } from '../errors';
import {
  blockingSaveReason,
  normalizeWillingness,
  VOICE_WILLINGNESS_OPTIONS,
  voiceDraftFrom,
  voiceIssuesFromDraft,
  voicePayloadFrom,
  voiceIssueFromError,
  type VoiceDraft,
  type VoiceField,
} from '../voiceSettings';
import type { SettingsConfig } from '../types';
import { PolicyForm, fieldKeyWithinSection, type PolicyField, type PolicyGroup } from './PolicyForm';
import { navigate, useLocationHref } from '../route';
import { dialogueTabFromHref, dialogueTabHref, type DialogueTab } from '../tabs';
import { ChatIcon, LifeIcon, RelationshipsIcon } from './Icons';
import { GroupCulturePanel } from './GroupCulturePanel';
import { PageTabPanel, PageTabs, SectionHeader, type PageTabSpec } from './PageTabs';
import { ConnectorsPage } from './ConnectorsPage';
import { StickerExpressionPanel } from './StickerExpressionPanel';
import { VoiceSettings } from './VoiceSettings';
import { CallVoiceSettings } from './CallVoiceSettings';

interface DialoguePageProps {
  onBack: () => void;
}

const PRIVATE_FIELDS: PolicyField[] = [
  {
    key: 'private_reply_preference',
    label: '私聊偏好',
    hint: '留空沿用人设。她会结合你们的经历和当下情形决定是否回应。',
    kind: 'text',
  },
  {
    key: 'rest_may_skip',
    label: '休息时稍后处理',
    hint: '正在休息时，等休息结束再看待处理的消息。',
    kind: 'bool',
  },
  {
    key: 'inbound_merge_enabled',
    label: 'QQ 私聊连发合并',
    hint: '将短时间内连发的消息合并处理。只影响 QQ 等异步渠道的私聊。',
    kind: 'bool',
  },
  {
    key: 'reply_when_available',
    label: 'QQ 私聊有空才回',
    hint: '忙碌时延后查看。需开启连发合并，紧急消息优先。',
    kind: 'bool',
  },
];

const PROACTIVE_FIELDS: PolicyField[] = [
  {
    key: 'proactive_delivery_enabled',
    label: '允许主动联系我',
    hint: '关闭时只生成草稿。开启后仍受免打扰时段和每日上限约束。',
    kind: 'bool',
  },
  {
    key: 'proactive_daily_limit',
    label: '每天最多主动联系',
    hint: '设为 0 时不主动联系。',
    step: 1,
    min: 0,
    max: 20,
  },
  {
    key: 'quiet_start_minute',
    label: '免打扰开始',
    hint: '按个人设置中的时区计算，支持跨午夜。',
    kind: 'minutes',
  },
  {
    key: 'quiet_end_minute',
    label: '免打扰结束',
    hint: '免打扰期间暂停主动联系，私聊仍按回复规则处理。',
    kind: 'minutes',
  },
];

const REPLY_FIELDS: (PolicyGroup | PolicyField)[] = [
  { title: '私聊回复', icon: <ChatIcon />, fields: PRIVATE_FIELDS },
  { title: '主动联系与免打扰', icon: <LifeIcon />, fields: PROACTIVE_FIELDS },
  {
    key: 'direct_inbound_debug',
    label: '调试模式 · 直入处理',
    hint: '跳过忙碌、睡眠和连发等待。私聊直接回复，群聊立即判断是否开口，仍遵守群聊设置。',
    kind: 'bool',
  },
];

const GROUP_POLICY: PolicyGroup = {
  title: '群聊默认设置',
  icon: <RelationshipsIcon />,
  fields: [{
    key: 'group_reply_delivery_enabled',
    label: '允许发送群聊回复',
    hint: '关闭后，Ling 不会自动在群里发消息、贴表情或回戳。',
    kind: 'bool',
  }],
  more: {
    title: '普通消息处理',
    summary: values => {
      const limit = values.group_turn_budget ?? 'unlimited';
      const timing = (values.group_attention_deferred ?? true) ? '稍后一起看' : '即时判断';
      const budget = typeof limit !== 'boolean' && (typeof limit !== 'string' || limit === 'unlimited') && validLimit(limit) ? describeLimit(limit) : '上限未填完整';
      return timing + ' · ' + budget;
    },
    fields: [
      {
        key: 'group_attention_deferred',
        label: '稍后一起看',
        hint: '关闭后，每条普通消息到达时就判断是否接话。',
        kind: 'bool',
      },
      {
        key: 'group_turn_budget',
        label: '普通接话上限',
        hint: '每群单独计数，一轮可发多条。被点名时可超出上限，回复仍计入之后的轮数。',
        kind: 'limit',
      },
    ],
  },
};

const TABS: readonly PageTabSpec<DialogueTab>[] = [
  { key: 'replies', label: '回复规则', testid: 'dialogue-tab-replies' },
  { key: 'groups', label: '群聊', testid: 'dialogue-tab-groups' },
  { key: 'voice', label: '语音', testid: 'dialogue-tab-voice' },
  { key: 'expressions', label: '表情包', testid: 'dialogue-tab-expressions' },
];

export function DialoguePage({ onBack }: DialoguePageProps) {
  const tab = dialogueTabFromHref(useLocationHref());
  const [groupRevision, refreshAccounts] = useState(0);
  return (
    <section className="page settings-view dialogue-settings">
      <SectionHeader title="对话设置" onBack={onBack}>
        <PageTabs label="对话设置" tabs={TABS} current={tab} onSelect={next => navigate(dialogueTabHref(next))} />
      </SectionHeader>
      <PageTabPanel tab="replies" current={tab}>
        <PolicyForm embedded title="回复规则" hint="" section="dialogue" fields={REPLY_FIELDS} onBack={onBack} />
      </PageTabPanel>
      <PageTabPanel tab="groups" current={tab}>
        <PolicyForm embedded title="群聊" hint="" onPublished={() => refreshAccounts(n => n + 1)}
          section="dialogue" fields={[GROUP_POLICY]} onBack={onBack} />
        <GroupAccounts key={groupRevision} />
        <GroupCulturePanel />
      </PageTabPanel>
      <PageTabPanel tab="voice" current={tab}>
        <VoicePolicy onBack={onBack} />
      </PageTabPanel>
      <PageTabPanel tab="expressions" current={tab}>
        <ConnectorsPage onBack={onBack} embedded area="stickers" />
        <StickerExpressionPanel />
      </PageTabPanel>
    </section>
  );
}

/**
 * 语音那一段的本地状态。
 *
 * `loaded` 为 false 时**不渲染面板**：否则会先画一个"没有音色"的空表单，
 * 一帧之后才变成已保存的那个音色——用户会以为自己的配置丢了。
 */
interface VoiceState {
  loaded: boolean;
  preference: string;
  draft: VoiceDraft;
  error: ExplainedError | null;
}

function VoicePolicy({ onBack }: DialoguePageProps) {
  const [voice, setVoice] = useState<VoiceState>({
    loaded: false,
    preference: '',
    draft: voiceDraftFrom(null),
    error: null,
  });
  const [uploading, setUploading] = useState(false);
  const [published, setPublished] = useState<SettingsConfig>();
  const [bindings, setBindings] = useState<Record<string, string>>();
  const [previewing, setPreviewing] = useState(false);
  /** 字段级错误（音色）：键是短名。 */
  const [fieldIssues, setFieldIssues] = useState<ReadonlyMap<VoiceField | 'kind', string>>(
    new Map(),
  );

  const handleConfigLoaded = useCallback((config: SettingsConfig) => {
    try {
      const dialogue = config.dialogue ?? {};
      const legacy = normalizeWillingness(dialogue.voice_willingness);
      setPublished(config);
      setBindings(undefined);
      setVoice({
        loaded: true,
        preference: dialogue.voice_preference || (legacy === 'natural' ? ''
          : VOICE_WILLINGNESS_OPTIONS.find(option => option.value === legacy)?.detail ?? ''),
        draft: voiceDraftFrom(dialogue.voice),
        error: null,
      });
      setFieldIssues(new Map());
    } catch (err) {
      setVoice((current) => ({ ...current, loaded: true, error: explainError(err) }));
    }
  }, []);

  const setDraft = useCallback((next: SetStateAction<VoiceDraft>) => {
    setVoice((current) => ({
      ...current,
      draft: typeof next === 'function' ? next(current.draft) : next,
    }));
  }, []);

  /**
   * 面板的值 → 请求体片段。**点保存那一刻读当前值**，不是读闭包里的旧值。
   *
   * 为什么用 ref：`sections` 是渲染函数，`PolicyForm` 保存时调的是它拿到的
   * `beforeSave`。如果这里把 `voice` 直接闭包进去，只要某次渲染没重新创建
   * `beforeSave`，存下去的就是上一帧的音色——界面显示 A、库里存 B，
   * 而且两边都不报错。ref 每帧同步，从不落后。
   */
  const voiceRef = useRef(voice);
  voiceRef.current = voice;

  /**
   * 保存前拦截：缺 `voice_id` / 缺参考音频 / 上传中。
   *
   * **它不复制后端的校验规则**：后端 `ports/config.py::voice_requirement_issue()`
   * 仍是唯一判定。这里只拦"发出去也注定被拒、且用户当场就能改"的情况，
   * 让提示在点保存时就出现。
   */
  const beforeSave = useCallback(() => {
    if (uploading) {
      return {
        field: 'dialogue.voice.reference_asset_id',
        message: '参考音频还在上传，等它传完再保存（否则存下去的音色没有素材）。',
      };
    }
    return blockingSaveReason(voiceRef.current.draft);
  }, [uploading]);

  /**
   * 草稿返回的 `validation_errors` → 音色字段的错误。
   *
   * **这是音色校验的实际通道**：`settings/service._voice_issues` 的结果进的是
   * `DraftResult.validation_errors`（HTTP 仍是 200），**不是** 422。所以"按
   * `error.field` 标到输入框"必须在这里读一次，只读 422 的 `error.field` 会漏掉
   * 绝大多数音色错误。
   *
   * 非音色的 field（属于数值字段的）不在这里处理——`PolicyForm` 已经逐条标过。
   */
  const collectDraftIssues = useCallback((issues: readonly { field: string; message: string; severity?: string }[]) => {
    const next = new Map<VoiceField | 'kind', string>();
    for (const issue of voiceIssuesFromDraft(issues)) {
      const short = fieldKeyWithinSection(issue.field, 'dialogue.voice');
      if (short === 'kind' || short === 'voice_id' || short === 'reference_asset_id' ||
          short === 'speed' || short === 'vol' || short === 'pitch' || short === 'emotion') {
        next.set(short, issue.message);
      }
    }
    setFieldIssues(next);
  }, []);

  /** `PUT` 失败时挂在 `ApiError` 上的 `error.field`（422/409）也一样要标上去。 */
  const collectErrorIssue = useCallback((error: unknown) => {
    const issue = voiceIssueFromError(error);
    if (issue === null) return;
    const short = fieldKeyWithinSection(issue.field, 'dialogue.voice');
    if (short === 'kind' || short === 'voice_id' || short === 'reference_asset_id' ||
        short === 'speed' || short === 'vol' || short === 'pitch' || short === 'emotion') {
      setFieldIssues(new Map([[short, issue.message]]));
    }
  }, []);

  /**
   * 交给 `PolicyForm` 的附加请求体：`voice` 与 `voice_preference`。
   *
   * **这是"值真的送到后端"的那一处接线**：`PolicyForm` 每次保存前调它，
   * 结果并进同一次 `PUT /v1/settings/draft`。
   */
  const extraDialogue = useCallback(() => {
    const current = voiceRef.current;
    if (!current.loaded) return {};
    return {
      voice: voicePayloadFrom(current.draft),
      voice_preference: current.preference,
      ...(bindings ? { call_voices: bindings } : {}),
    };
  }, [bindings]);

  const issuesForPanel = useMemo(() => new Map<string, string>(fieldIssues), [fieldIssues]);

  return (
    <PolicyForm
      title="语音"
      hint=""
      fields={[]}
      section="dialogue"
      onBack={onBack}
      embedded
      // 语音的字段要不要进请求体，由这里决定；它必须看见面板的最新值。
      beforeSave={beforeSave}
      extraValues={extraDialogue}
      onDraftIssues={collectDraftIssues}
      onSaveError={collectErrorIssue}
      onConfigLoaded={handleConfigLoaded}
      busy={uploading || previewing}
      busyLabel={previewing ? '声线处理中…' : undefined}
      sections={({ saving, issues }) => {
        const merged = new Map<VoiceField | 'kind', string>();
        for (const [key, value] of [...issuesForPanel, ...issues]) {
          const short = fieldKeyWithinSection(key, 'voice');
          if (short === 'kind' || short === 'voice_id' || short === 'reference_asset_id' ||
              short === 'speed' || short === 'vol' || short === 'pitch' || short === 'emotion') {
            merged.set(short, value);
          }
        }
        if (!voice.loaded) {
          return <p className="page__hint">正在读取语音设置…</p>;
        }
        if (voice.error) {
          return (
            <>
              <div className="banner banner--error" role="status">
                <div>
                  <strong>没能读取语音设置</strong>
                  <div className="banner__detail">
                    {voice.error.reason}。下面的音色是默认值，不是你之前存的那份。
                  </div>
                </div>
              </div>
            </>
          );
        }
        return (
          <>
            {published && <CallVoiceSettings
              providers={published.providers ?? []}
              bindings={bindings ?? published.dialogue?.call_voices ?? {}}
              onBindings={setBindings} saving={saving || uploading}
              onBusy={setPreviewing} issue={issues.get('call_voices')}
            />}
            <VoiceSettings
              preference={voice.preference}
              onPreference={(next) => setVoice((current) => ({ ...current, preference: next }))}
              draft={voice.draft}
              onDraft={setDraft}
              issues={merged}
              saving={saving}
              onUploadingChange={setUploading}
            />
          </>
        );
      }}
    />
  );
}
