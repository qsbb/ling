/**
 * 通用「策略表单」：数字字段 + 草稿 → 发布。
 *
 * 为什么抽出来：④ 记忆与学习 和 ⑧ 生活与活动 的表单结构完全一样。
 * 复制两份的话，上一次踩过的坑（`min=1 step=5` 让默认值 120 非法，
 * 浏览器静默拦截提交、按钮点了没反应）会在其中一份里重演。
 * 步长、校验、severity 处理都收在一处。
 */
import { useCallback, useEffect, useRef, useState, type FormEvent, type ReactNode } from 'react';
import { api } from '../api';
import './policy-form.css';
import { explainError, type ExplainedError } from '../errors';
import type { DialoguePolicy, GroupLimit, LifePolicy, MemoryPolicy, SettingsConfig } from '../types';
import { voiceIssueFromError } from '../voiceSettings';
import { AlertIcon, ArrowLeftIcon, RefreshIcon } from './Icons';

type PolicyKey = keyof DialoguePolicy | keyof LifePolicy | keyof MemoryPolicy;

export interface PolicyEditorProps extends PolicyFormSectionContext {
  values: Readonly<Values>;
  initial: Readonly<Values>;
  edit: (key: PolicyKey, value: Values[string]) => void;
  changed: ReadonlySet<string>;
  actions: ReactNode;
}

/** 分区只声明自己的字段，同一页内的所有分区共用一次校验和发布。 */
export interface PolicyEditor {
  keys: readonly PolicyKey[];
  validate: (values: Values) => ReadonlyMap<string, string>;
  Fields: (props: PolicyEditorProps) => ReactNode;
}

interface PolicyFormProps {
  title: string;
  hint: string;
  editor?: PolicyEditor;
  onDirtyChange?: (dirty: boolean) => void;
  /** 附加表单持有自己的字段时，由它判断是否改动。 */
  externalDirty?: boolean;
  /** 从 /v1/settings/config 的哪一段读初值。 */
  section: 'memory' | 'life' | 'dialogue';
  onBack: () => void;
  /** 返回按钮文案。记忆页把它当 tab 用，写「返回设置」会指错地方。 */
  backLabel?: string;
  /** 嵌入领域页标签页时隐藏重复的顶层返回按钮与主标题。 */
  embedded?: boolean;
  /**
   * 发布成功后的提示。默认文案声称「下一轮对话起生效」——
   * **只有确认运行时真的读取这一段配置时才能用默认值**。
   * 各策略的生效时机不同，记忆与生活设置分别传入自己的说明。
   */
  publishedMessage?: string;
  onPublished?: () => void;
  /**
   * 数值字段之外的**面板**（语音设置）。渲染在数值字段之后、动作按钮之前。
   *
   * 为什么在这里开槽而不是让调用方自己画一个并列的 `<form>`：保存是
   * "一次草稿 + 一次发布"，两段内容必须进**同一个**请求。分成两个表单就会出现
   * "改音色 → 保存 → 顺手把刚改的数值也覆盖回去"（或反过来）。
   *
   * 渲染函数拿得到 `issues`（按 `error.field` 收敛出的字段级错误）与 `saving`，
   * 所以面板能把错误标到自己的输入框上，并在保存/上传期间禁用自己。
   */
  sections?: (context: PolicyFormSectionContext) => ReactNode;
  /**
   * 保存前的**拦截**：返回非空字符串就**不发请求**，并把它当提示显示。
   *
   * 与 `sections` 配对使用：面板知道自己缺什么（比如选了 MiniMax 却没填
   * `voice_id`），但只有这里能真的挡住 `saveDraft`。返回 `null` 才继续。
   *
   * **它不复制后端的校验规则**：后端仍有唯一的那份判定
   * （`ports/config.py::voice_requirement_issue()`），这里只拦"发出去也注定被拒"
   * 的显然情况，好让提示在点保存时就出现。
   */
  beforeSave?: () => BeforeSaveBlock | null;
  /**
   * 外部占用（如参考音频上传中）：为 true 时**禁用保存**。
   *
   * 为什么由外面给而不是面板自己禁用按钮：按钮在 `PolicyForm` 里。
   * 上传中保存会存下一份没有 `reference_asset_id` 的音色，而页面随后显示
   * "已上传"——两边不一致，且没有任何报错。
   */
  busy?: boolean;
  busyLabel?: string;
  /** 与当前表单同批发布的附加字段，例如语音意愿与音色。 */
  extraValues?: () => Record<string, unknown>;
  /**
   * 草稿的 `validation_errors`（含非本段的段外提示）交给调用方看一遍。
   *
   * 为什么需要：本段里**不是数字**的字段（音色）由调用方自己维护，而它们的
   * 校验结果只在 `validation_errors` 里出现。`PolicyForm` 只标那些能对上
   * 编辑器字段 的，剩下的必须交给"知道那些字段的人"，否则错误只出现在
   * 横幅里、对不上任何输入框。
   */
  onDraftIssues?: (issues: readonly DraftIssue[]) => void;
  /** 草稿/发布请求抛错时的回调：`error.field` 挂在 `ApiError` 上。 */
  onSaveError?: (error: unknown) => void;
  /** 每次加载 `/v1/settings/config` 成功后的回调，供外层共享配置避免重复请求。 */
  onConfigLoaded?: (config: SettingsConfig) => void;
}

/** 后端 `ValidationIssue.to_dict()` 的形状。 */
export interface DraftIssue {
  field: string;
  message: string;
  severity?: string;
}

/** `sections` 渲染函数拿到的上下文。 */
export interface PolicyFormSectionContext {
  /** 本页正在保存（草稿或发布）。面板据此禁用输入。 */
  saving: boolean;
  /** 字段级错误，键是 `error.field` 按 `section` 收敛后的短名（如 `voice_id`）。 */
  issues: ReadonlyMap<string, string>;
}

/** `beforeSave` 的返回：`field` 用来把提示标到具体输入框上。 */
export interface BeforeSaveBlock {
  field: string;
  message: string;
}

type Values = Record<string, GroupLimit | boolean | string>;

/**
 * `error.field` 收敛成表单里的短名。
 *
 * 后端给的是全路径（`dialogue.voice.voice_id`、`memory.relative_score_floor`）。
 * 面板只关心自己那一段，所以去掉 `section.` 前缀；**不认识的前缀原样保留**，
 * 这样"把一条不属于本页的错误标到本页输入框"不会被静默吞掉——它标不上，
 * 但会出现在横幅里。
 */
export function fieldKeyWithinSection(field: string, section: string): string {
  const prefix = `${section}.`;
  return field.startsWith(prefix) ? field.slice(prefix.length) : field;
}

export function PolicyForm({
  title,
  hint,
  editor,
  onDirtyChange,
  externalDirty,
  section,
  onBack,
  backLabel = '返回设置',
  embedded = false,
  publishedMessage = '已发布。新策略会在下一轮对话起生效。',
  sections,
  beforeSave,
  busy = false,
  busyLabel = '上传中…',
  extraValues,
  onDraftIssues,
  onSaveError,
  onConfigLoaded,
  onPublished,
}: PolicyFormProps) {
  const [initial, setInitial] = useState<Values | null>(null);
  const [values, setValues] = useState<Values | null>(null);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<ExplainedError | null>(null);
  const errorBanner = useRef<HTMLDivElement>(null);
  useEffect(() => {
    // 窄屏的发布按钮固定在底部，长表单的报错可能出现在视口上方。
    if (error) errorBanner.current?.scrollIntoView?.({ block: 'nearest' });
  }, [error]);
  const [message, setMessage] = useState<string | null>(null);
  const [issues, setIssues] = useState<ReadonlyMap<string, string>>(new Map());
  const onConfigLoadedRef = useRef(onConfigLoaded);
  onConfigLoadedRef.current = onConfigLoaded;

  const request = useRef(0);
  const load = useCallback(async () => {
    const current = ++request.current;
    setLoading(true);
    setError(null);
    setIssues(new Map());
    try {
      const config = await api.settingsConfig();
      if (current !== request.current) return;
      onConfigLoadedRef.current?.(config);
      const raw = { ...config[section] } as unknown as Values;
      if (section === 'memory') {
        raw.gist_mode ??= 'off';
        raw.gist_processing ??= true;
      }
      if (section === 'dialogue') raw.group_attention_deferred ??= true;
      if (section === 'dialogue' && !raw.private_reply_preference) {
        raw.private_reply_preference = (raw.private_may_stay_silent === false || raw.private_may_stay_silent === 0)
          ? '私聊时希望尽量得到回应。' : '';
      }
      setValues(raw);
      setInitial(raw);
    } catch (err) {
      if (current === request.current) setError(explainError(err));
    } finally {
      if (current === request.current) setLoading(false);
    }
  }, [section]);

  useEffect(() => {
    void load();
    return () => { request.current++; };
  }, [load]);

  const changed = new Set<string>();
  if (editor && initial && values) {
    for (const key of editor.keys) {
      const a = initial[key], b = values[key];
      // 旧配置里开关可能为 0/1，接话上限可能是重新构造的对象。
      const equal = typeof a === 'boolean' || typeof b === 'boolean'
        ? Boolean(a) === Boolean(b) : JSON.stringify(a) === JSON.stringify(b);
      if (!equal) changed.add(key);
    }
  }
  const dirty = changed.size > 0 || !!externalDirty;
  useEffect(() => { onDirtyChange?.(dirty); }, [dirty, onDirtyChange]);
  const localIssues = editor && values ? editor.validate(values) : new Map<string, string>();
  const blockedByEditor = !dirty || localIssues.size > 0;

  function edit(key: string, value: Values[string]) {
    setValues(current => current && { ...current, [key]: value });
    setMessage(null);
    if (issues.has(key)) {
      const next = new Map(issues);
      next.delete(key);
      setIssues(next);
      if (!next.size) setError(null);
    }
  }

  const save = async (event: FormEvent) => {
    event.preventDefault();
    // `busy` = 外部占用（上传中）。**必须在这里挡**：按钮禁用只是外观，
    // 回车提交同样会走到这条路径。
    if (!values || saving || busy || loading || blockedByEditor) return;
    // 面板的保存前拦截：缺 `voice_id` 这类"发出去也注定被拒"的不必绕一圈 422。
    const blocked = beforeSave?.() ?? null;
    if (blocked) {
      setIssues(new Map([[fieldKeyWithinSection(blocked.field, section), blocked.message]]));
      setError({
        reason: '还没有填完，这次没有保存',
        hint: blocked.message,
        retriable: false,
        code: 'validation',
        detail: blocked.field,
        traceId: null,
      });
      setMessage(null);
      return;
    }
    setSaving(true);
    setError(null);
    setMessage(null);
    setIssues(new Map());
    try {
      // 附加字段在**保存这一刻**取：面板上刚改的音色必须进这一次请求体，
      // 否则界面显示已配好、库里还是上一份（"控件能看见、值到不了后端"）。
      const extra = extraValues?.() ?? {};
      // 多个独立页面共用 dialogue，不能把读取时的其他页面配置一并写回。
      // 未编辑的设置可能已经在其他页面更新，交给服务端从当前生效版本继承。
      const patch = Object.fromEntries(Array.from(changed, key => [key, values[key]]));
      // 免打扰以整个时段为准。拼接两个窗口的起止时间可能让起止相同，意外关闭免打扰。
      if (section === 'dialogue' && (changed.has('quiet_start_minute') || changed.has('quiet_end_minute'))) {
        patch.quiet_start_minute = values.quiet_start_minute ?? 0;
        patch.quiet_end_minute = values.quiet_end_minute ?? 0;
      }
      const draft = await api.saveDraft({ [section]: { ...patch, ...extra } });
      // 段外的字段（音色）由调用方自己去标——它没有对应的数字字段。
      onDraftIssues?.(draft.validation_errors);
      // 只有 severity=error 才阻断；warning 是"别的供应商还没存密钥"这类
      // 与本段策略无关的提示，不该拦住保存。
      const blocking = draft.validation_errors.filter(
        (issue) => (issue.severity ?? 'error') === 'error',
      );
      if (blocking.length > 0) {
        // 逐条标到对应输入框：后端给的 `field` 是唯一依据，不在前端重判。
        setIssues(
          new Map(
            blocking
              .filter((issue) => issue.field)
              .map((issue) => [fieldKeyWithinSection(issue.field, section), issue.message]),
          ),
        );
        setError({
          reason: '草稿未通过校验',
          hint: blocking.map((e) => e.message).join('；'),
          retriable: false,
          code: 'validation',
          detail: null,
          traceId: null,
        });
        return;
      }
      await api.publish(draft.revision, draft.base_revision);
      setInitial(values);
      setMessage(publishedMessage);
      onPublished?.();
      await load();
    } catch (err) {
      // 422/409 的 `error.field` 挂在 `ApiError` 上（见 `api.ts::connectorWriteError`）。
      const fieldIssue = voiceIssueFromError(err);
      if (fieldIssue) {
        setIssues(new Map([[fieldKeyWithinSection(fieldIssue.field, section), fieldIssue.message]]));
      }
      onSaveError?.(err);
      setError(explainError(err));
    } finally {
      setSaving(false);
    }
  };

  const disabled = saving || busy || loading;
  function discard() {
    setMessage(null);
    if (!editor) {
      void load();
      return;
    }
    setValues(initial);
    setIssues(new Map());
    setError(null);
  }

  const status = localIssues.size ? '请检查输入'
    : externalDirty ? title + '设置尚未发布'
    : dirty ? changed.size + ' 项修改尚未发布'
    : message || '修改将在发布后生效';
  const actions = (
    <div className="memory-form__actions">
      <span className="policy-groups__status" role="status">{status}</span>
      {dirty && <button type="button" className="button" onClick={discard} disabled={disabled}>
        放弃修改
      </button>}
      <button type="submit" className="button button--primary" disabled={disabled || blockedByEditor}>
        {busy ? busyLabel : saving ? '发布中…' : '保存并发布'}
      </button>
    </div>
  );

  return (
    <section className="policy-editor">
      {embedded ? null : (
        <>
          <button type="button" className="back-link" onClick={onBack}>
            <ArrowLeftIcon /> {backLabel}
          </button>

          <h1 className="page__title">{title}</h1>
        </>
      )}
      {hint && <p className="page__hint">{hint}</p>}

      {loading ? <p className="page__hint">加载中…</p> : null}

      {error ? (
        <div ref={errorBanner} className="banner banner--error" role="alert">
          <AlertIcon />
          <div>
            <strong>{error.reason}</strong>
            {error.hint ? <div className="banner__detail">{error.hint}</div> : null}
          </div>
          {(!values || message) && (
            <button type="button" className="button button--small" disabled={loading} onClick={() => void load()}>
              <RefreshIcon /> 重试
            </button>
          )}
        </div>
      ) : null}

      {values && initial ? (
        <form className="policy-groups" onSubmit={save}
          onChange={() => { if (message) setMessage(null); }}>
          {editor ? (
            <editor.Fields values={values} initial={initial} edit={edit} saving={disabled} changed={changed}
              issues={new Map([...issues, ...localIssues])} actions={actions} />
          ) : (
            <>
              {!loading && sections?.({ saving: disabled, issues })}
              {actions}
            </>
          )}
        </form>
      ) : null}
    </section>
  );
}
