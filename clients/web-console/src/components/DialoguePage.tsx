import { groupDefaults, replyRules } from './DialogueRules';
import { GroupAccounts } from './GroupAccounts';
import { useCallback, useEffect, useMemo, useRef, useState, type SetStateAction } from 'react';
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
import { PolicyForm, fieldKeyWithinSection } from './PolicyForm';
import { navigate, useLocationHref } from '../route';
import { dialogueTabFromHref, dialogueTabHref, type DialogueTab } from '../tabs';
import { useDialogueSection } from './useDialogueSection';
import { EditorPane, SectionEditor } from './EditorControls';
import { ChatIcon, MemoryIcon, PersonaIcon, SlidersIcon } from './Icons';
import { GroupCulturePanel } from './GroupCulturePanel';
import { PageTabPanel, PageTabs, SectionHeader, type PageTabSpec } from './PageTabs';
import { ConnectorsPage } from './ConnectorsPage';
import { StickerExpressionPanel } from './StickerExpressionPanel';
import { VoiceSettings } from './VoiceSettings';
import { CallVoiceSettings } from './CallVoiceSettings';

interface DialoguePageProps {
  onBack: () => void;
}

const TABS: readonly PageTabSpec<DialogueTab>[] = [
  { key: 'replies', label: '回复规则', testid: 'dialogue-tab-replies' },
  { key: 'groups', label: '群聊', testid: 'dialogue-tab-groups' },
  { key: 'voice', label: '语音', testid: 'dialogue-tab-voice' },
  { key: 'expressions', label: '表情包', testid: 'dialogue-tab-expressions' },
];

export function DialoguePage({ onBack }: DialoguePageProps) {
  const tab = dialogueTabFromHref(useLocationHref());
  const [repliesDirty, setRepliesDirty] = useState(false);
  const [groupsDirty, setGroupsDirty] = useState(false);
  const [voiceDirty, setVoiceDirty] = useState(false);
  const [stickersDirty, setStickersDirty] = useState(false);
  const [collectionDirty, setCollectionDirty] = useState(false);
  const tabs = TABS.map(item => ({
    ...item,
    pending: (item.key === 'replies' && repliesDirty) || (item.key === 'groups' && groupsDirty)
      || (item.key === 'voice' && voiceDirty)
      || (item.key === 'expressions' && (stickersDirty || collectionDirty)),
  }));
  return (
    <section className="page settings-view dialogue-settings">
      <SectionHeader title="对话设置" onBack={onBack}>
        <PageTabs label="对话设置" tabs={tabs} current={tab} onSelect={next => navigate(dialogueTabHref(next))} />
      </SectionHeader>
      <PageTabPanel tab="replies" current={tab} keepMounted={repliesDirty}>
        <PolicyForm embedded title="回复规则" hint="" section="dialogue" editor={replyRules} onDirtyChange={setRepliesDirty} onBack={onBack} />
      </PageTabPanel>
      <PageTabPanel tab="groups" current={tab} keepMounted={groupsDirty}>
        <GroupSettings onBack={onBack} onDirtyChange={setGroupsDirty} />
      </PageTabPanel>
      <PageTabPanel tab="voice" current={tab} keepMounted={voiceDirty}>
        <VoicePolicy onBack={onBack} onDirtyChange={setVoiceDirty} />
      </PageTabPanel>
      <PageTabPanel tab="expressions" current={tab} keepMounted={stickersDirty || collectionDirty}>
        <StickerExpressionPanel onDirtyChange={setStickersDirty} collectionDirty={collectionDirty}>
          <ConnectorsPage onBack={onBack} embedded area="stickers" onDirtyChange={setCollectionDirty} />
        </StickerExpressionPanel>
      </PageTabPanel>
    </section>
  );
}

function GroupSettings({ onBack, onDirtyChange }: DialoguePageProps & { onDirtyChange: (dirty: boolean) => void }) {
  const [current, setCurrent] = useDialogueSection('groups', ['interaction', 'terms', 'accounts', 'defaults']);
  const [revision, refreshAccounts] = useState(0);
  const [defaults, setDefaults] = useState(false);
  const [accounts, setAccounts] = useState(false);
  const [interaction, setInteraction] = useState(false);
  const [terms, setTerms] = useState(false);
  const dirty = defaults || accounts || interaction || terms;
  useEffect(() => { onDirtyChange(dirty); }, [dirty, onDirtyChange]);
  return (
    <SectionEditor label="群聊分区" current={current} onSelect={setCurrent} sections={[
      { key: 'defaults', label: '默认规则', icon: <SlidersIcon />, detail: '所有群聊', pending: defaults },
      { key: 'accounts', label: '账号设置', icon: <PersonaIcon />, detail: '按接收账号调整', pending: accounts },
      { key: 'interaction', label: '群互动', icon: <ChatIcon />, detail: '群背景与互动偏好', pending: interaction },
      { key: 'terms', label: '群黑话与梗', icon: <MemoryIcon />, detail: '学习与使用范围', pending: terms },
    ]}>
      <EditorPane active={current === 'defaults'}>
        <PolicyForm embedded title="群聊" hint="" onPublished={() => refreshAccounts(n => n + 1)}
          section="dialogue" editor={groupDefaults} onDirtyChange={setDefaults} onBack={onBack} />
      </EditorPane>
      <EditorPane active={current === 'accounts'}>
        <GroupAccounts revision={revision} pending={accounts} onDirtyChange={setAccounts} />
      </EditorPane>
      <EditorPane active={current === 'interaction' || current === 'terms'}>
        <GroupCulturePanel active={current === 'interaction' || current === 'terms' ? current : null}
          pending={interaction || terms} onInteractionChange={setInteraction} onTermsChange={setTerms} />
      </EditorPane>
    </SectionEditor>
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

function VoicePolicy({ onBack, onDirtyChange }: DialoguePageProps & { onDirtyChange: (dirty: boolean) => void }) {
  const [voice, setVoice] = useState<VoiceState>({
    loaded: false,
    preference: '',
    draft: voiceDraftFrom(null),
    error: null,
  });
  const [initial, setInitial] = useState(voice);
  const [uploading, setUploading] = useState(false);
  const [published, setPublished] = useState<SettingsConfig>();
  const [bindings, setBindings] = useState<Record<string, string>>();
  const [previewing, setPreviewing] = useState(false);
  const voiceChanged = JSON.stringify(voice.draft) !== JSON.stringify(initial.draft);
  const preferenceChanged = voice.preference !== initial.preference;
  const originalBindings = published?.dialogue?.call_voices ?? {};
  const bindingsChanged = bindings !== undefined && (
    Object.keys(bindings).length !== Object.keys(originalBindings).length ||
    Object.entries(bindings).some(([id, version]) => originalBindings[id] !== version)
  );
  const changed = !voice.error && voice.loaded && (uploading || preferenceChanged || voiceChanged || bindingsChanged);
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
      const loaded = {
        loaded: true,
        preference: dialogue.voice_preference || (legacy === 'natural' ? ''
          : VOICE_WILLINGNESS_OPTIONS.find(option => option.value === legacy)?.detail ?? ''),
        draft: voiceDraftFrom(dialogue.voice),
        error: null,
      };
      setVoice(loaded);
      setInitial(loaded);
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
   * 只提交改过的语音消息、表达偏好或通话声线绑定，保留其他分区的配置。
   *
   * **这是"值真的送到后端"的那一处接线**：`PolicyForm` 每次保存前调它，
   * 结果并进同一次 `PUT /v1/settings/draft`。
   */
  const extraDialogue = useCallback(() => {
    const current = voiceRef.current;
    if (!current.loaded) return {};
    return {
      ...(voiceChanged && { voice: voicePayloadFrom(current.draft) }),
      ...(preferenceChanged && { voice_preference: current.preference }),
      ...(bindingsChanged && { call_voices: bindings }),
    };
  }, [voiceChanged, preferenceChanged, bindingsChanged, bindings]);

  const issuesForPanel = useMemo(() => new Map<string, string>(fieldIssues), [fieldIssues]);

  return (
    <PolicyForm
      title="语音"
      hint=""
      externalDirty={changed}
      onDirtyChange={onDirtyChange}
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
                    {voice.error.reason}。请重新打开语音设置。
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
