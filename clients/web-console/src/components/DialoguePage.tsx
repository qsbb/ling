import { useCallback, useMemo, useRef, useState, type SetStateAction } from 'react';
import { explainError, type ExplainedError } from '../errors';
import {
  blockingSaveReason,
  normalizeWillingness,
  voiceDraftFrom,
  voiceIssuesFromDraft,
  voicePayloadFrom,
  voiceIssueFromError,
  type VoiceDraft,
  type VoiceField,
} from '../voiceSettings';
import type { SettingsConfig, VoiceWillingness } from '../types';
import { PolicyForm, fieldKeyWithinSection, type PolicyField } from './PolicyForm';
import { ToolStatus } from './ToolStatus';
import { VoiceSettings } from './VoiceSettings';

interface DialoguePageProps {
  onBack: () => void;
  /**
   * 返回按钮的文字。默认「返回设置」是 PolicyForm 的历史默认值；Step 4 之后
   * 本页挂在 `/persona?tab=dialogue` 里，宿主会传「返回角色设定」。
   */
  backLabel?: string;
  /** 嵌入外层页签容器时隐藏重复的返回入口与大标题。 */
  embedded?: boolean;
}

const FIELDS: PolicyField[] = [
  {
    key: 'direct_inbound_debug',
    label: '调试模式 · 直入处理',
    hint: '新消息跳过忙碌、睡眠、连发等待和主动晚回。私聊和群里点名直接进入回复，群聊权限和发言限制照常。',
    kind: 'bool',
  },
  {
    key: 'group_turn_budget',
    label: '群聊发言预算',
    hint: '近期已在群里说了几次就不再接话。调大 = 更爱说；被点名时不受这条限制。',
    step: 1,
    min: 1,
    max: 20,
  },
  {
    key: 'proactive_daily_limit',
    label: '每天最多主动联系',
    hint: '0 表示完全不主动找你。调大会变成骚扰。',
    step: 1,
    min: 0,
    max: 20,
  },
  {
    key: 'quiet_start_minute',
    label: '免打扰开始',
    hint: '按你所在时区计算。跨午夜是常态，不需要开始早于结束。',
    kind: 'minutes',
  },
  {
    key: 'quiet_end_minute',
    label: '免打扰结束',
    hint: '这段时间里它不会主动发起对话；你主动找它仍然会回。',
    kind: 'minutes',
  },
  {
    key: 'private_may_stay_silent',
    label: '私聊里可以不回',
    hint: '真人聊天不是句句有回应。打开后，私聊也可能选择不回——消息仍然会被她看到并记住。',
    kind: 'bool',
  },
  {
    key: 'group_mention_requires_reply',
    label: '群里被 @ 必须回',
    hint: '关掉之后，@ 只是让她更倾向回应，不强制。注意：关掉后你 @ 她也可能不理你。',
    kind: 'bool',
  },
  {
    key: 'proactive_delivery_enabled',
    label: '真的主动联系我',
    hint: '关着时只生成她会说的话（在「它现在在干嘛」页能看到），不会真的发出去。开启前建议先看几天草稿确认语气。受勿扰时段与每日上限约束。',
    kind: 'bool',
  },
  {
    key: 'group_reply_delivery_enabled',
    label: '在群里真的发送回复',
    hint: '默认关闭。关闭时仍能看到群消息，即使被 @ 或引用也不会自动回复、贴表情或回戳。开启后，群和成员的发言权限仍然生效。私聊不受影响。',
    kind: 'bool',
  },
  {
    key: 'tools_enabled',
    label: '允许对话调用工具',
    hint: '需绑定支持工具调用的模型。非密封私聊可使用已开放的来源，搜索词从当前消息摘取。',
    kind: 'bool',
  },
  {
    key: 'browser_search_enabled',
    label: '允许浏览公开网页',
    hint: '可将查询词提交给必应，并按结果序号读取公开网页正文。无需 Brave 密钥。',
    kind: 'bool',
  },
  {
    key: 'bilibili_search_enabled',
    label: '允许搜索 B 站视频',
    hint: '可将查询词提交给 B 站，查看公开视频标题、作者和简介。不会使用你的登录账号。',
    kind: 'bool',
  },
  {
    key: 'rest_may_skip',
    label: '在休息时可以先不回',
    hint: '关掉之后，即使她在休息也会正常进入判断（由她自己决定回不回）。紧急求助永远不受影响。',
    kind: 'bool',
  },
  {
    key: 'inbound_merge_enabled',
    label: 'QQ 私聊连发合并',
    hint: '对方连着发几条时，等他说完（约 1 秒，最多 3 秒）再一起看、只回一次，而不是逐条抢答。只影响 QQ 等异步渠道的私聊，网页聊天不受影响。',
    kind: 'bool',
  },
  {
    key: 'reply_when_available',
    label: 'QQ 私聊有空才回',
    hint: '她在忙、在休息或在睡觉时，消息先放着，像手机来了通知：过一阵会瞄一眼（对方连发会更早去看），或者忙完再看，看到时再决定怎么回。紧急求助永远立即处理。需要同时打开连发合并。',
    kind: 'bool',
  },
];

/**
 * 语音那一段的本地状态。
 *
 * `loaded` 为 false 时**不渲染面板**：否则会先画一个"没有音色"的空表单，
 * 一帧之后才变成已保存的那个音色——用户会以为自己的配置丢了。
 */
interface VoiceState {
  loaded: boolean;
  willingness: VoiceWillingness;
  draft: VoiceDraft;
  error: ExplainedError | null;
}

export function DialoguePage({ onBack, backLabel, embedded = false }: DialoguePageProps) {
  const [voice, setVoice] = useState<VoiceState>({
    loaded: false,
    // 默认 `natural`：与后端 `DialoguePolicy.voice_willingness` 的默认值一致。
    willingness: 'natural',
    draft: voiceDraftFrom(null),
    error: null,
  });
  const [uploading, setUploading] = useState(false);
  /** 字段级错误（音色）：键是短名。 */
  const [fieldIssues, setFieldIssues] = useState<ReadonlyMap<VoiceField | 'kind', string>>(
    new Map(),
  );

  const handleConfigLoaded = useCallback((config: SettingsConfig) => {
    try {
      const dialogue = config.dialogue ?? {};
      setVoice({
        loaded: true,
        willingness: normalizeWillingness(dialogue.voice_willingness),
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
   * 交给 `PolicyForm` 的附加请求体：`voice` 与 `voice_willingness`。
   *
   * **这是"值真的送到后端"的那一处接线**：`PolicyForm` 每次保存前调它，
   * 结果并进同一次 `PUT /v1/settings/draft`。
   */
  const extraDialogue = useCallback(() => {
    const current = voiceRef.current;
    if (!current.loaded) return {};
    return {
      voice: voicePayloadFrom(current.draft),
      voice_willingness: current.willingness,
    };
  }, []);

  const issuesForPanel = useMemo(() => new Map<string, string>(fieldIssues), [fieldIssues]);

  return (
    <PolicyForm
      title="对话与主动性"
      hint="改的是「要不要开口」。保存后会先存成草稿再发布，改错了可以回滚。"
      fields={FIELDS}
      section="dialogue"
      onBack={onBack}
      embedded={embedded}
      {...(backLabel ? { backLabel } : {})}
      // 语音的字段要不要进请求体，由这里决定；它必须看见面板的最新值。
      beforeSave={beforeSave}
      extraValues={extraDialogue}
      onDraftIssues={collectDraftIssues}
      onSaveError={collectErrorIssue}
      onConfigLoaded={handleConfigLoaded}
      busy={uploading}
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
          return <><ToolStatus /><p className="page__hint">正在读取语音设置…</p></>;
        }
        if (voice.error) {
          return (
            <>
              <ToolStatus />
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
            <ToolStatus />
            <VoiceSettings
              willingness={voice.willingness}
              onWillingness={(next) => setVoice((current) => ({ ...current, willingness: next }))}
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
