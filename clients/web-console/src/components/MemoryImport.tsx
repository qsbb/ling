/** 原生导出和迁移文件共用同一次预览与确认。 */
import { useCallback, useEffect, useRef, useState } from 'react';
import { api, ApiError } from '../api';
import { explainError, type ExplainedError } from '../errors';
import { formatYmdHm, memoryTabHref } from '../memory/memoryHelpers';
import { navigate } from '../route';
import type {
  MemoryImportCommit,
  MemoryBindingChoices,
  MemoryImportDestination,
  MemoryImportPreview,
  MemoryImportSample,
  MemoryImportSkipReason,
  MemoryImportSourcePair,
  MemoryImportSourceFilter,
} from '../types';
import { AlertIcon, CheckIcon, CloseIcon } from './Icons';
import { ArchiveWindowSelect } from './memory/ArchiveWindowSelect';
import '../memory-import.css';

/* ==================================================================== 文案 */

/** 跳过原因的页面文案（docs/ASTRBOT-MEMORY-IMPORT.md 的对照表，逐字对齐）。 */
export const SKIP_REASON_TEXT: Record<MemoryImportSkipReason, string> = {
  invalid_record: '记录格式不完整',
  outside_private_pair: '不属于所选 QQ 私聊',
  unsupported_memory: '此类旧记忆暂不支持',
  inactive: '原记忆已失效',
  not_reviewed: '原记忆待审核',
  restricted: '原记忆受来源权限限制',
  not_yet_valid: '尚未到生效时间',
  expired: '已超过原有效期',
  retention_expired: '已超过 Ling 的保留期',
  group_not_selected: '群聊尚未加入预览',
  forgotten: '这条来源已遗忘',
};

/** 固定顺序：从"这份文件本身有问题"到"时间与保留期"，读起来是一条因果链。 */
export const SKIP_REASON_ORDER: MemoryImportSkipReason[] = [
  'invalid_record',
  'outside_private_pair',
  'unsupported_memory',
  'inactive',
  'not_reviewed',
  'restricted',
  'not_yet_valid',
  'expired',
  'retention_expired',
  'group_not_selected',
  'forgotten',
];

/** 只列非零项，且保持固定顺序。 */
export function skipEntries(
  reasons: Partial<Record<MemoryImportSkipReason, number>> | undefined,
): Array<{ reason: MemoryImportSkipReason; label: string; count: number }> {
  if (!reasons) return [];
  return SKIP_REASON_ORDER.flatMap((reason) => {
    const count = reasons[reason] ?? 0;
    return count > 0 ? [{ reason, label: SKIP_REASON_TEXT[reason], count }] : [];
  });
}

/**
 * 零可导入时说"为什么会这样"。
 *
 * 一条都导不进来往往不止一个原因，所以这里先分**形状**再谈原因：
 *
 * - 只有重复：文件本身就是导过的那一批，去记忆库看即可；
 * - 重复 + 跳过：两种事实都要说。只提重复等于告诉用户"没问题"，
 *   而实际还有记录被跳过了；只提跳过又让人以为白导过一遍。
 *
 * 只有"纯跳过"才落到"最多的那个原因"——那时用户要的就是"我该去改什么"。
 */
export function zeroAcceptedHint(
  preview: Pick<MemoryImportPreview, 'skip_reasons' | 'total' | 'duplicates' | 'skipped'>,
): { headline: string; next: string } {
  const entries = skipEntries(preview.skip_reasons).sort((a, b) => b.count - a.count);
  const dominant = entries[0];
  if (preview.duplicates > 0 && preview.skipped > 0) {
    const reasons = entries.map((entry) => entry.label).join('、');
    return {
      headline: '一部分已经导入过，另一部分被跳过',
      next: `重复 ${preview.duplicates} 条已经导入过；跳过的 ${preview.skipped} 条里${reasons ? `有${reasons}，` : ''}原因见「重复与跳过」。`,
    };
  }
  if (preview.duplicates > 0) {
    return {
      headline: '这些记忆都已经导入过了',
      next: '无需重新上传。旧摘要可从记忆库单条整理，也可以在星图中批量整理。',
    };
  }
  if (!dominant) {
    return {
      headline: '这份文件里没有可导入的记忆',
      next: '核对文件是否包含你和旧 Bot 的私聊长期记忆。',
    };
  }
  if (dominant.reason === 'outside_private_pair') {
    return {
      headline: '文件里的记录不属于你与这个旧 Bot 的私聊',
      next: '核对「关系」里的本人 QQ 绑定，以及预览中的旧 Bot。',
    };
  }
  if (dominant.reason === 'retention_expired' || dominant.reason === 'expired') {
    return {
      headline: '这些记忆都超过了保留期或原有有效期',
      next: '这类旧记忆按 Ling 的保留策略不再引入；如果只想留下其中几条，可以手动在核心记忆里重写。',
    };
  }
  if (dominant.reason === 'not_reviewed') {
    return {
      headline: '这些记忆在原插件里还没有通过审核',
      next: '回到 AstrBot 的 Memory Companion 里确认或审核这些记忆，再重新导出。',
    };
  }
  if (dominant.reason === 'restricted') {
    return {
      headline: '这些记忆在原插件里受来源权限限制',
      next: '请回到原插件核对可见范围和授权状态。',
    };
  }
  return {
    headline: '这批记录都不满足导入条件',
    next: '展开「重复与跳过」查看原因。',
  };
}

const IMPORT_GUIDE_URL = 'https://github.com/qsbb/ling/blob/main/docs/ASTRBOT-MEMORY-IMPORT.md';
type ImportError = ExplainedError & { status?: number };

// Only import protocol codes may control recovery actions or reach the DOM.
const IMPORT_DETAILS = new Set([
  'preview_invalid', 'qq_binding_required', 'memory_purge_in_progress',
  'destination_unavailable', 'invalid_encoding', 'unsupported_archive',
  'astrbot_source_unmatched', 'invalid_source_pair', 'content_type_required',
  'invalid_library', 'incomplete_archive',
]);

function explainImportError(cause: unknown): ImportError {
  const explained = explainError(cause);
  if (!(cause instanceof ApiError)) return explained;
  const detail = cause.detail && IMPORT_DETAILS.has(cause.detail) ? cause.detail : explained.detail;
  return { ...explained, detail, status: cause.status };
}

export interface ImportErrorCopy {
  reason: string;
  hint: string;
  /** 保留已选文件、一步重新预览。 */
  needsRepreview: boolean;
  /** 文件本身不可用，需要换文件。 */
  needsAnotherFile: boolean;
}

/** 导入相关错误的用户可执行说法；认不出来的交回 explainError。 */
export function importErrorCopy(error: ImportError): ImportErrorCopy {
  switch (error.detail) {
    case 'preview_invalid':
      return {
        reason: '预览已失效',
        hint: '文件还在，重新预览一次就能确认。',
        needsRepreview: true,
        needsAnotherFile: false,
      };
    case 'qq_binding_required':
      return {
        reason: '还没有确认的本人 QQ 绑定',
        hint: '到「关系」里核对自然人，把本人 QQ 绑定到这个账号后再预览。',
        needsRepreview: true,
        needsAnotherFile: false,
      };
    case 'memory_purge_in_progress':
      return { reason: '记忆正在清理', hint: '清理结束后重新预览即可。', needsRepreview: true, needsAnotherFile: false };
    case 'destination_unavailable':
      return { reason: '目标记忆库暂不可用', hint: '稍后重新预览。', needsRepreview: true, needsAnotherFile: false };
    case 'invalid_encoding':
      return { reason: '文件编码无法读取', hint: '请选择原始导出的 UTF-8 文件。', needsRepreview: false, needsAnotherFile: true };
    case 'unsupported_archive':
      return { reason: '文件格式不支持', hint: '请选择插件导出的 JSONL、JSON、LivingMemory CSV 或 Ling 迁移文件。', needsRepreview: false, needsAnotherFile: true };
    case 'incomplete_archive':
      return { reason: '档案不完整', hint: '文件长度、记录数或访问规则与导出声明不符。请重新导出并选择完整文件。', needsRepreview: false, needsAnotherFile: true };
    case 'invalid_library':
      return { reason: '来源库名称无效', hint: '请使用 64 字以内的可见字符。', needsRepreview: true, needsAnotherFile: false };
    case 'astrbot_source_unmatched':
      return {
        reason: '没有匹配到本人 QQ 的私聊',
        hint: '核对文件里的私聊账号，以及「关系」里绑定的本人 QQ。',
        needsRepreview: true,
        needsAnotherFile: false,
      };
    case 'invalid_source_pair':
      return { reason: '请核对两个 QQ 号', hint: '你的 QQ 和旧 Bot 的 QQ 必须是两个不同的号码。', needsRepreview: false, needsAnotherFile: true };
    case 'content_type_required':
      return { reason: '上传格式不匹配', hint: '刷新页面后重新选择文件。', needsRepreview: false, needsAnotherFile: false };
    default:
      if (error.status === 413) {
        // 服务端与入口反代都可能拦下这份请求体。文件本身没问题，所以保留
        // 已选文件：改完上传配置后「再试一次」即可，不必重新去磁盘找。
        return {
          reason: '文件超出了上传上限',
          hint: '检查入口反代的上传大小设置（nginx 的 client_max_body_size），再对这份文件重试。',
          needsRepreview: false,
          needsAnotherFile: false,
        };
      }
      return { reason: error.reason, hint: error.hint, needsRepreview: false, needsAnotherFile: false };
  }
}

/* ==================================================================== 时间 */

export function sampleTime(iso: string | null | undefined): string | null {
  return formatYmdHm(iso);
}

/**
 * 文件的真实大小（`File.size` 的字节数，不是估算）。
 *
 * 只用来让人判断「这次要等多久」：大文件停在等待状态是正常的。所以不设阈值、
 * 不做「超过多少就劝你拆分」——服务端已经不再按总字节或总条数拒绝。
 */
export function fileSizeText(file: Pick<File, 'size'>): string {
  const bytes = file.size;
  if (!Number.isFinite(bytes) || bytes <= 0) return '';
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  if (bytes < 1024 * 1024 * 1024) return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
  return `${(bytes / (1024 * 1024 * 1024)).toFixed(2)} GB`;
}

/* ==================================================================== 状态机 */

type ImportSelection = {
  bindingId?: string;
  file: File;
  source?: MemoryImportSourcePair;
  choices?: MemoryImportSourcePair[];
  includeGroup?: boolean;
  windowId?: string;
  library?: string;
};

/** Embed the original bytes without decoding, joining text or changing newlines. */
export function importFiles(files: File[]): File {
  const first = files[0];
  if (!first) throw new Error('请选择导出文件');
  if (files.length === 1) return first;
  const manifest = JSON.stringify({ format: 'ling-astrbot-files', version: 1, sizes: files.map(f => f.size) });
  return new File([manifest + '\n', ...files], first.name + ' 等 ' + files.length + ' 份文件',
    { type: 'application/x-ndjson' });
}

export type ImportStep =
  | { name: 'pick' }
  | { name: 'binding'; selection: ImportSelection; bindings: MemoryBindingChoices['bindings'] }
  | { name: 'source'; selection: ImportSelection; sources: MemoryImportSourcePair[] }
  | { name: 'previewing'; selection: ImportSelection }
  | { name: 'preview' | 'committing'; selection: ImportSelection; preview: MemoryImportPreview }
  | { name: 'done'; preview: MemoryImportPreview; result: MemoryImportCommit };

export interface MemoryImportPanelProps {
  /** 确认成功后的回调：让记忆库刷新，避免列表停在导入前的批次。 */
  onCommitted: () => void;
  /** 导入按钮点「查看 AstrBot 记忆」时，把记忆库切到该来源并刷新。 */
  onViewImported: (filter: MemoryImportSourceFilter) => void;
  /** 关闭面板（不改变已导入的数据）。 */
  onClose: () => void;
}

/**
 * 导入面板本体。
 *
 * 原生导出用已绑定的 QQ 匹配来源。多组匹配时由用户选一组。
 */
export function MemoryImportPanel({ onCommitted, onViewImported, onClose }: MemoryImportPanelProps): React.ReactElement {
  const [step, setStep] = useState<ImportStep>({ name: 'pick' });
  const [error, setError] = useState<ImportError | null>(null);
  const [dragging, setDragging] = useState(false);
  const [library, setLibrary] = useState('');
  const inputRef = useRef<HTMLInputElement>(null);
  const titleRef = useRef<HTMLHeadingElement>(null);
  const lastSelection = useRef<ImportSelection | null>(null);
  const alive = useRef(true);
  /**
   * 同一时刻只允许一份导入请求在飞。
   *
   * 为什么用 ref 而不是 `step`：连点时两次 `onClick` 可能在同一帧里读到同一个
   * 旧的 `step`，两个守卫都放行 —— 那样预览和确认各发多份请求，确认还可能
   * 让服务端分别写一遍。ref 的写入是同步的，下次点击立刻看得到。
   */
  const inFlight = useRef(false);
  /** 离开面板/换文件时取消上一次预览，避免它回来覆盖新状态。 */
  const previewAbort = useRef<AbortController | null>(null);

  useEffect(() => {
    alive.current = true;
    return () => {
      alive.current = false;
      previewAbort.current?.abort();
    };
  }, []);

  const runPreview = useCallback(async (selection: ImportSelection) => {
    if (inFlight.current) return;
    inFlight.current = true;
    previewAbort.current?.abort();
    const controller = new AbortController();
    previewAbort.current = controller;
    const { file, source, includeGroup, windowId } = selection;
    lastSelection.current = selection;
    setError(null);
    setStep({ name: 'previewing', selection });
    try {
      const preview = await api.previewMemoryImport(file, {
        signal: controller.signal, source, includeGroup, windowId, library: selection.library, bindingId: selection.bindingId,
      });
      if (!alive.current || controller.signal.aborted) return;
      if ('sources' in preview) setStep({ name: 'source', selection, sources: preview.sources });
      else if ('bindings' in preview) setStep({ name: 'binding', selection, bindings: preview.bindings });
      else setStep({ name: 'preview', selection: { ...selection, bindingId: preview.binding_id }, preview });
    } catch (cause) {
      if (!alive.current || controller.signal.aborted) return;
      setStep({ name: 'pick' });
      setError(explainImportError(cause));
    } finally {
      if (previewAbort.current === controller) previewAbort.current = null;
      inFlight.current = false;
    }
  }, []);

  const runCommit = useCallback(async (selection: ImportSelection, preview: MemoryImportPreview) => {
    if (!preview.confirmation_token || inFlight.current) return;
    inFlight.current = true;
    setError(null);
    setStep({ name: 'committing', selection, preview });
    try {
      const { qq, bot_qq } = preview.destination;
      const result = await api.commitMemoryImport(selection.file, preview.confirmation_token, {
        source: { owner_qq: qq, bot_qq, persona_id: preview.source_persona },
        windowId: preview.window_id ?? undefined, library: preview.library ?? selection.library,
        bindingId: preview.binding_id,
        includeGroup: selection.includeGroup,
      });
      if (!alive.current) return;
      setStep({ name: 'done', preview, result });
      titleRef.current?.focus();
      onCommitted();
    } catch (cause) {
      if (!alive.current) return;
      setStep({ name: 'preview', selection, preview });
      setError(explainImportError(cause));
    } finally {
      inFlight.current = false;
    }
  }, [onCommitted]);

  const pickFile = (files: FileList | null) => {
    if (!files?.length) return;
    void runPreview({ file: importFiles(Array.from(files)), library: library.trim() });
  };

  const reset = () => {
    previewAbort.current?.abort();
    lastSelection.current = null;
    setError(null);
    setStep({ name: 'pick' });
    if (inputRef.current) inputRef.current.value = '';
  };

  const copy = error ? importErrorCopy(error) : null;
  const busy = step.name === 'previewing' || step.name === 'committing';
  const canPreview = step.name === 'preview' || step.name === 'committing';
  const choices = canPreview ? step.selection.choices : undefined;

  return (
    <section className="import-panel" aria-labelledby="import-panel-title" data-testid="import-panel">
      <header className="import-panel__head">
        <h2 id="import-panel-title" ref={titleRef} tabIndex={-1}>
          导入旧记忆
        </h2>
        <button type="button" className="import-panel__close" aria-label="关闭导入" onClick={onClose}>
          <CloseIcon size={17} />
        </button>
      </header>

      {step.name === 'pick' || step.name === 'previewing' ? (
        <PickStage
          dragging={dragging}
          busy={step.name === 'previewing'}
          inputRef={inputRef}
          library={library}
          onLibrary={setLibrary}
          onDragState={setDragging}
          onPick={pickFile}
          error={error}
          copy={copy}
          retainedFile={lastSelection.current?.file ?? null}
          onRepreview={() => (lastSelection.current
            ? void runPreview({ ...lastSelection.current, library: library.trim(), windowId: undefined }) : reset())}
        />
      ) : null}

      {step.name === 'source' ? (
        <NativeSourceStage
          file={step.selection.file}
          sources={step.sources}
          onPreview={(source) => void runPreview({
            ...step.selection, source, choices: step.sources, windowId: undefined, bindingId: undefined, includeGroup: false,
          })}
          onChooseAnother={reset}
        />
      ) : null}

      {step.name === 'binding' && (
        <form className="import-source-form" onSubmit={event => {
          event.preventDefault();
          const bindingId = new FormData(event.currentTarget).get('binding');
          if (typeof bindingId === 'string' && bindingId) void runPreview({
            ...step.selection, bindingId, windowId: undefined,
          });
        }}>
          <p className="import-source-file"><strong>{step.selection.file.name}</strong></p>
          <label className="field">
            <span className="field__label">选择本次导入使用的本人证明</span>
            <select className="field__input" name="binding" required defaultValue="">
              <option disabled value="">同一个 QQ 有多条有效证明</option>
              {step.bindings.map(row => <option key={row.id} value={row.id}>
                本人 {row.account} · {row.namespace}{row.receiver ? ' · 接收机器人 ' + row.receiver : ''}
              </option>)}
            </select>
          </label>
          <p className="card__hint">解除这条绑定可能使导入资料暂时不可用。导出时的机器人和原始记录会保留。</p>
          <div className="import-actions">
            <button type="submit" className="button">预览导入</button>
            <button type="button" className="ghost-button" onClick={reset}>换个文件</button>
          </div>
        </form>
      )}
      {canPreview ? (
        <PreviewStage
          file={step.selection.file}
          preview={step.preview}
          busy={step.name === 'committing'}
          error={error}
          copy={copy}
          onConfirm={() => void runCommit(step.selection, step.preview)}
          onClose={onClose}
          onViewImported={() => onViewImported('astrbot')}
          onRepreview={() => void runPreview(step.selection)}
          onWindow={(windowId) => void runPreview({ ...step.selection, windowId: windowId || undefined })}
          includeGroup={step.selection.includeGroup}
          onIncludeGroup={step.preview.skip_reasons.group_not_selected || step.selection.includeGroup
            ? () => void runPreview({ ...step.selection, includeGroup: !step.selection.includeGroup })
            : undefined}
          onEditSource={choices ? () => {
            setError(null);
            setStep({ name: 'source', selection: step.selection, sources: choices });
          } : undefined}
          onChooseAnother={reset}
        />
      ) : null}

      {step.name === 'done' ? (
        <ResultStage
          result={step.result}
          preview={step.preview}
          onViewImported={() => {
            const formats = step.result.formats ?? step.preview.formats;
            const living = formats?.livingmemory || formats?.csv;
            const companion = formats?.portable || formats?.panel || formats?.migration;
            onViewImported(living ? (companion ? 'astrbot' : 'astrbot_livingmemory') : 'astrbot_memory_companion');
          }}
          onClose={onClose}
        />
      ) : null}

      {busy ? (
        <BusyState step={step} />
      ) : null}
    </section>
  );
}

/**
 * 正在等待时说什么。
 *
 * 传输和解析在浏览器这一侧**分不开**：`fetch` 的 body 是整块 File，没有可观测
 * 的上传事件，服务端也要收完才开始逐行解析。所以这里不编造百分比，只把
 * 「文件有多大、正在做哪一步」讲清楚 —— 大文件停在这里是正常的，不是卡死。
 */
function BusyState({ step }: { step: ImportStep }): React.ReactElement | null {
  if (step.name !== 'previewing' && step.name !== 'committing') return null;
  const size = fileSizeText(step.selection.file);
  return (
    <div className="import-panel__busy" role="status" data-testid="import-busy" aria-live="polite">
      <span className="spinner" aria-hidden="true" />
      <div>
        <strong data-testid="import-busy-title">
          {step.name === 'previewing' ? '正在上传并读取这份文件' : '正在写入记忆库'}
        </strong>
        <p>
          {step.name === 'previewing' ? '读完给出可导入条数，不会写入。' : '写完后显示实际导入条数。'}
          {size ? `文件 ${size}，条数越多等得越久。` : null}
        </p>
      </div>
    </div>
  );
}

/* ==================================================================== 第一步：选文件 */

/**
 * 已选文件此刻的状态：一句话，且必须是**真的**。
 *
 * 「已选文件还在」在失败后仍然成立，但它没回答「那我还能不能继续」。所以按
 * 真实处境分三档：正在读它 / 上一份请求没有成功 / 可用还没开始读。
 */
export function retainedFileState(busy: boolean, copy: ImportErrorCopy | null): string {
  if (busy) return '正在上传';
  if (!copy) return '可用';
  if (copy.needsAnotherFile) return '这份文件用不了';
  if (copy.needsRepreview) return '需要重新预览';
  return '这次没成功，可以重试';
}

function ImportErrorNotice({ error, copy }: {
  error: ExplainedError | null;
  copy: ImportErrorCopy | null;
}): React.ReactElement | null {
  if (!error || !copy) return null;
  return (
    <div className="import-error" role="alert" data-testid="import-error" data-error-detail={error.detail ?? error.code}>
      <AlertIcon size={14} />
      <div>
        <strong>{copy.reason}</strong>
        {copy.hint ? (
          <p>
            {copy.hint}
            {copy.needsAnotherFile ? <a href={IMPORT_GUIDE_URL} target="_blank" rel="noreferrer">迁移指南</a> : null}
          </p>
        ) : null}
        {error.traceId ? <p className="import-error__trace">trace：{error.traceId}</p> : null}
      </div>
    </div>
  );
}

function PickStage({
  dragging,
  busy,
  inputRef,
  onDragState,
  onPick,
  error,
  copy,
  retainedFile,
  onRepreview,
  library,
  onLibrary,
}: {
  dragging: boolean;
  busy: boolean;
  inputRef: React.RefObject<HTMLInputElement | null>;
  onDragState: (value: boolean) => void;
  onPick: (files: FileList | null) => void;
  library: string;
  onLibrary: (name: string) => void;
  error: ExplainedError | null;
  copy: ImportErrorCopy | null;
  retainedFile: File | null;
  onRepreview: () => void;
}): React.ReactElement {
  return (
    <>
      <label
        className={`import-drop${dragging ? ' import-drop--over' : ''}`}
        data-testid="import-drop"
        onDragOver={(event) => {
          event.preventDefault();
          onDragState(true);
        }}
        onDragLeave={() => onDragState(false)}
        onDrop={(event) => {
          event.preventDefault();
          onDragState(false);
          if (!busy) onPick(event.dataTransfer.files);
        }}
      >
        <input
          ref={inputRef}
          type="file"
          multiple
          accept=".jsonl,.json,.csv,application/x-ndjson,application/jsonl,application/json,text/csv,text/plain"
          aria-label="选择迁移文件"
          data-testid="import-file-input"
          disabled={busy}
          onChange={(event) => {
            onPick(event.currentTarget.files);
            event.currentTarget.value = '';
          }}
        />
        <span className="import-drop__title">选择迁移文件</span>
        <span className="import-drop__meta">JSONL、JSON 或 CSV，可多选或拖入</span>
      </label>
      <div className="import-format-guide">
        <p>「我会牢牢记住你」支持完整 JSONL 和面板 JSON。LivingMemory 支持 JSON 和 CSV。</p>
        <p>先按本人 QQ 核对来源，预览不会写入记忆或调用模型。</p>
        <details open={!!library || undefined}>
          <summary>区分不同的来源库</summary>
          <label className="field">
            <span>来源库名称（可选）</span>
            <input className="field__input" value={library} maxLength={64} disabled={busy}
              placeholder="默认库" onChange={e => onLibrary(e.target.value)} />
          </label>
          <p>同一旧库分批导出或迁到另一插件的副本请沿用同名。不同旧库请分开上传、分别命名，避免相同编号被当成重复。</p>
        </details>
      </div>

      <ImportErrorNotice error={error} copy={copy} />

      {retainedFile ? (
        <div className="import-retained" data-testid="import-retained">
          <div>
            <strong data-testid="import-retained-name">{retainedFile.name}</strong>
            <span data-testid="import-retained-meta">
              {fileSizeText(retainedFile)}
              {fileSizeText(retainedFile) ? ' · ' : null}
              {/* 这里只说这一份文件此刻的真实状态，不复述上面的错误。 */}
              {retainedFileState(busy, copy)}
            </span>
          </div>
          <div className="import-retained__actions">
            {!copy?.needsAnotherFile ? (
              <button type="button" className="button button--small" onClick={onRepreview} disabled={busy}>
                {copy?.needsRepreview ? '重新预览' : '再试一次'}
              </button>
            ) : null}
            {copy?.needsAnotherFile || copy?.needsRepreview || !copy ? (
              <button type="button" className="ghost-button" onClick={() => inputRef.current?.click()} disabled={busy}>
                换个文件
              </button>
            ) : null}
          </div>
        </div>
      ) : null}
    </>
  );
}

function NativeSourceStage({ file, sources, onPreview, onChooseAnother }: {
  file: File;
  sources: MemoryImportSourcePair[];
  onPreview: (source: MemoryImportSourcePair) => void;
  onChooseAnother: () => void;
}): React.ReactElement {
  return (
    <form className="import-source-form" onSubmit={(event) => {
      event.preventDefault();
      const choice = new FormData(event.currentTarget).get('source');
      const selected = typeof choice === 'string' && choice ? sources[Number(choice)] : null;
      if (selected) onPreview(selected);
    }}>
      <p className="import-source-file">
        <strong>{file.name}</strong>
        <span>{fileSizeText(file)}</span>
      </p>
      <label className="field">
        <span className="field__label">QQ 私聊来源</span>
        <select className="field__input" name="source" required defaultValue="">
          <option value="" disabled>选择一组私聊</option>
          {sources.map(({ owner_qq, bot_qq, persona_id }, index) => (
            <option key={index} value={index}>
              {owner_qq} → {bot_qq ? bot_qq + '（旧 Bot）' : '未记录旧 Bot'}{persona_id ? ' · ' + persona_id : ''}
            </option>
          ))}
        </select>
      </label>
      <div className="import-actions">
        <button type="submit" className="button">预览导入</button>
        <button type="button" className="ghost-button" onClick={onChooseAnother}>换个文件</button>
      </div>
    </form>
  );
}

/* ==================================================================== 第二步：预览 */

function DestinationBlock({ destination }: { destination: MemoryImportDestination }): React.ReactElement {
  return (
    <dl className="import-facts" data-testid="import-destination">
      <div className="import-facts__wide">
        <dt>记到谁名下</dt>
        <dd data-testid="import-destination-name">
          {destination.display_name}
          <code>{destination.subject_id}</code>
        </dd>
      </div>
      <div className="import-facts__wide">
        <dt>QQ 私聊来源</dt>
        <dd className="import-pair" data-testid="import-source-pair">
          <span>{destination.qq}</span>
          <span className="import-pair__arrow" aria-hidden="true">→</span>
          <span>{destination.bot_qq || '未记录旧 Bot'}</span>
        </dd>
      </div>
    </dl>
  );
}

function SampleList({ samples }: { samples: MemoryImportSample[] }): React.ReactElement | null {
  if (samples.length === 0) return null;
  return (
    <section className="import-samples" aria-labelledby="import-samples-title" data-testid="import-samples">
      <h3 id="import-samples-title">
        样本<span className="import-count">{samples.length}</span>
      </h3>
      <ul>
        {samples.map((sample) => {
          const when = sampleTime(sample.occurred_at) ?? sampleTime(sample.created_at);
          return (
            <li key={sample.plugin + ':' + sample.source_id} data-testid="import-sample">
              <span className="import-sample__kind">
                {sample.plugin === 'livingmemory' ? 'LivingMemory · ' : ''}
                {sample.kind === 'episode' ? '经历摘要' : '断言'}
                {sample.scope === 'group' ? ' · 群聊' : ''}
              </span>
              <p className="import-sample__text">{sample.text}</p>
              {when ? <time dateTime={sample.occurred_at ?? sample.created_at ?? undefined}>
                {sample.occurred_at ? '发生 ' : '记下 '}{when}
              </time> : null}
            </li>
          );
        })}
      </ul>
    </section>
  );
}

function SkipBlock({
  preview,
  open,
}: {
  preview: MemoryImportPreview;
  open: boolean;
}): React.ReactElement | null {
  const entries = skipEntries(preview.skip_reasons);
  if (preview.duplicates === 0 && entries.length === 0) return null;
  return (
    <details className="import-secondary" data-testid="import-secondary" open={open || undefined}>
      <summary>
        <span>重复与跳过</span>
        <span className="import-secondary__sum">
          {preview.duplicates > 0 ? `重复 ${preview.duplicates}` : null}
          {preview.duplicates > 0 && entries.length > 0 ? ' · ' : null}
          {entries.length > 0 ? `跳过 ${preview.skipped}` : null}
        </span>
      </summary>
      <dl className="import-skip" data-testid="import-skip-reasons">
        {preview.duplicates > 0 ? (
          <div>
            <dt>已经导入过</dt>
            <dd>{preview.duplicates}</dd>
          </div>
        ) : null}
        {entries.map((entry) => (
          <div key={entry.reason}>
            <dt>{entry.label}</dt>
            <dd>{entry.count}</dd>
          </div>
        ))}
      </dl>
    </details>
  );
}

const archiveNames: Record<string, string> = {
  portable: '我会牢牢记住你 JSONL', panel: '我会牢牢记住你面板 JSON',
  livingmemory: 'LivingMemory JSON', csv: 'LivingMemory CSV', migration: 'Ling 迁移文件',
};

function Handling({ preview, busy, onWindow }: {
  preview: MemoryImportPreview; busy: boolean; onWindow: (id: string) => void;
}) {
  const windows = preview.windows ?? [];
  const chosen = windows.find(w => w.id === preview.window_id);
  const canProject = (preview.experiences ?? 0) > 0;
  const long = preview.needs_model ?? 0;
  const formats = Object.entries(preview.formats ?? {});
  if (!formats.length && !canProject && !long) return null;
  return (
    <section className="import-handling" aria-label="导入后的处理">
      {!!formats.length && <p>{formats.map(([type, count]) =>
        (archiveNames[type] ?? type) + (count > 1 ? ' × ' + count : '')).join(' · ')}</p>}
      {(preview.library || preview.source_persona) && <p>
        {[preview.library && '来源库 ' + preview.library, preview.source_persona && '旧人格 ' + preview.source_persona]
          .filter(Boolean).join(' · ')}
      </p>}
      {!!(preview.formats?.livingmemory || preview.formats?.csv) &&
        <p>LivingMemory 可能只导出了部分记录。请与原库数量核对，缺少的部分可以分批补充。</p>}
      {!!preview.incomplete?.length &&
        <p className="import-caution">导出声明与文件中的条数不符（{preview.incomplete.join('、')}），建议核对完整档案。</p>}
      {!!preview.changed && <p>重复项里有 {preview.changed} 条正文不同，保留当前库中的内容。</p>}
      {!!preview.linked_sources && <p>可补充 {preview.linked_sources} 个同源编号。
        {!!preview.inherited_forgets && <>其中 {preview.inherited_forgets} 个沿用遗忘选择，仅保存不含正文的标记，防止再次导入。</>}
      </p>}
      {!!preview.withdrawn && <p className="import-caution">
        有 {preview.withdrawn} 条已导入的记忆涉及来源限制、替换或遗忘。确认后，这些记录和依赖它们的经历将退出使用。
      </p>}
      {(canProject || long > 0) && <>
        {windows.length > 1
          ? <ArchiveWindowSelect windows={windows} value={preview.window_id} disabled={busy} onChange={onWindow} />
          : chosen && <p>接续到私聊 <strong>{chosen.title || '未命名私聊'} · {chosen.channel}</strong></p>}
        {canProject && (chosen
          ? <p>{preview.experiences} 条私聊摘要将在后台直接整理，可与同窗口经历关联。</p>
          : <p>先保留 {preview.experiences} 条私聊摘要。{windows.length
            ? '选择私聊后将重新预览并安排整理。' : preview.can_consolidate
              ? '暂无可接续的本人私聊，建立私聊后可补整理。' : '学习设置中未启用整理或已暂停，可稍后补整理。'}</p>)}
        {long > 0 && <p>{long} 条长摘要先保留原记录。在「整理旧记录」中确认接收方后才会交给模型分段处理。</p>}
        {preview.gist_mode === 'shadow' && <p>当前仅后台整理，经历大意暂不进入星图和对话。</p>}
      </>}
    </section>
  );
}

function BackfillButton({ preview, onClose, disabled }: {
  preview: MemoryImportPreview; onClose: () => void; disabled?: boolean;
}) {
  const enabled = preview.gist_mode === 'active' && preview.can_consolidate;
  return (
    <button type="button" className="ghost-button" disabled={disabled} onClick={() => {
      onClose();
      navigate(memoryTabHref(enabled ? 'graph' : 'settings'));
    }}>{enabled ? '去星图整理旧记录' : '查看学习设置'}</button>
  );
}

function PreviewStage({
  file,
  preview,
  busy,
  error,
  copy,
  onConfirm,
  onRepreview,
  onIncludeGroup,
  includeGroup,
  onWindow,
  onChooseAnother,
  onEditSource,
  onViewImported,
  onClose,
}: {
  file: File;
  preview: MemoryImportPreview;
  busy: boolean;
  error: ExplainedError | null;
  copy: ImportErrorCopy | null;
  onConfirm: () => void;
  onRepreview: () => void;
  onIncludeGroup?: () => void;
  includeGroup?: boolean;
  onWindow: (id: string) => void;
  onChooseAnother: () => void;
  onEditSource?: () => void;
  onViewImported: () => void;
  onClose: () => void;
}): React.ReactElement {
  const speakerLinks = preview.speaker_links ?? 0;
  const empty = preview.accepted === 0 && !speakerLinks && !preview.linked_sources && !preview.withdrawn;
  const zeroHint = empty ? zeroAcceptedHint(preview) : null;
  const size = fileSizeText(file);
  return (
    <>
      <p className="import-source-file" data-testid="import-file">
        <strong data-testid="import-file-name">{file.name}</strong>
        {size ? <span>{size}</span> : null}
      </p>

      <DestinationBlock destination={preview.destination} />

      <div className={`import-count-block${empty ? ' import-count-block--empty' : ''}`} data-testid="import-accepted">
        <span className="import-count-block__value" data-testid="import-accepted-value">
          {preview.accepted}
        </span>
        <span className="import-count-block__unit">条可导入</span>
        <span className="import-count-block__total">共 {preview.total} 条记忆记录</span>
      </div>

      {preview.scope_counts && (preview.scope_counts.private || preview.scope_counts.group) ? (
        <p className="import-scope-counts" data-testid="import-scope-counts">
          私聊 {preview.scope_counts.private ?? 0} 条 · 群聊 {preview.scope_counts.group ?? 0} 条
        </p>
      ) : null}

      {speakerLinks > 0 ? <p className="import-scope-counts">可补充 {speakerLinks} 条有来源的人物关联</p> : null}
      <Handling preview={preview} busy={busy} onWindow={onWindow} />
      {preview.binding_namespace && <p className="card__hint">本次使用 {preview.binding_namespace} 的本人证明</p>}

      {empty && zeroHint ? (
        <div className="import-zero" data-testid="import-zero">
          <strong>{zeroHint.headline}</strong>
          <p>{zeroHint.next}</p>
        </div>
      ) : null}

      {preview.accepted > 0 ? <SampleList samples={preview.sample} /> : null}

      <SkipBlock preview={preview} open={empty} />

      <ImportErrorNotice error={error} copy={copy} />

      <div className="import-actions">
        {onIncludeGroup ? (
          <button type="button" className="ghost-button" disabled={busy} onClick={onIncludeGroup}>
            {includeGroup ? '从预览中移除群聊' : '将群聊加入预览'}
          </button>
        ) : null}
        {copy?.needsRepreview ? (
          <>
            <button type="button" className="button" disabled={busy} onClick={onRepreview}>
              重新预览
            </button>
            <button type="button" className="ghost-button" disabled={busy} onClick={onChooseAnother}>
              换个文件
            </button>
          </>
        ) : empty ? (
          <>
            {preview.duplicates > 0 && <>
              <button type="button" className="button" disabled={busy} onClick={onViewImported}>查看已导入记录</button>
              {preview.gist_mode && <BackfillButton preview={preview} disabled={busy} onClose={onClose} />}
            </>}
            <button type="button" className={preview.duplicates ? 'ghost-button' : 'button'}
              disabled={busy} onClick={onChooseAnother}>
              换个文件
            </button>
            <button type="button" className="ghost-button" disabled={busy} onClick={onRepreview}>
              重新预览
            </button>
          </>
        ) : (
          <>
            <button
              type="button"
              className="button"
              data-testid="import-confirm"
              disabled={busy || !preview.confirmation_token}
              onClick={onConfirm}
            >
              {busy ? '正在导入…' : preview.withdrawn ? '确认导入与停用' :
                preview.accepted > 0 ? `导入这 ${preview.accepted} 条` : preview.linked_sources ? '补充同源编号' : '补充人物关联'}
            </button>
            <button type="button" className="ghost-button" disabled={busy} onClick={onRepreview}>
              重新预览
            </button>
            <button type="button" className="ghost-button" disabled={busy} onClick={onChooseAnother}>
              换个文件
            </button>
          </>
        )}
        {onEditSource ? (
          <button type="button" className="ghost-button" disabled={busy} onClick={onEditSource}>
            修改来源 QQ
          </button>
        ) : null}
      </div>

      {preview.expires_at && !copy?.needsRepreview ? (
        <p className="import-expiry" data-testid="import-expiry">
          预览在 {sampleTime(preview.expires_at)} 前有效
        </p>
      ) : null}
    </>
  );
}

/* ==================================================================== 第三步：结果 */

function ResultStage({
  result,
  preview,
  onViewImported,
  onClose,
}: {
  result: MemoryImportCommit;
  preview: MemoryImportPreview;
  onViewImported: () => void;
  onClose: () => void;
}): React.ReactElement {
  const entries = skipEntries(result.skip_reasons);
  return (
    <>
      <div className="import-result" data-testid="import-result">
        <div className="import-result__main" data-testid="import-result-imported">
          <CheckIcon size={16} />
          <span className="import-count-block__value">{result.imported}</span>
          <span>条新增</span>
        </div>
        <dl className="import-result__rest">
          <div>
            <dt>重复</dt>
            <dd data-testid="import-result-duplicates">{result.duplicates}</dd>
          </div>
          <div>
            <dt>跳过</dt>
            <dd data-testid="import-result-skipped">{result.skipped}</dd>
          </div>
        </dl>
      </div>

      <DestinationBlock destination={result.destination} />
      {result.queued !== undefined && <div className="import-handling" role="status">
        {!!result.queued && <p><strong>{result.queued} 条私聊摘要已排队。</strong>
          {preview.gist_mode === 'active' && '可在星图查看整理结果和相关经历。'}</p>}
        {!result.queued && !!result.experiences && <p>已保存 {result.experiences} 条私聊摘要，暂未安排整理。</p>}
        {!!result.needs_model && <p>{result.needs_model} 条长摘要待你选择是否交给模型整理。</p>}
        {!!result.withdrawn && <p>已停用 {result.withdrawn} 条记忆及相关经历。</p>}
        {!!result.linked_sources && <p>已补齐 {result.linked_sources} 个同源编号。
          {!!result.inherited_forgets && <>其中 {result.inherited_forgets} 个已沿用遗忘选择。</>}
        </p>}
        {preview.gist_mode === 'shadow' && <p>当前仅后台整理，切换使用方式后才会在星图和对话里看到大意。</p>}
      </div>}

      {entries.length > 0 ? (
        <details className="import-secondary" data-testid="import-secondary">
          <summary>
            <span>跳过原因</span>
            <span className="import-secondary__sum">{result.skipped}</span>
          </summary>
          <dl className="import-skip">
            {entries.map((entry) => (
              <div key={entry.reason}>
                <dt>{entry.label}</dt>
                <dd>{entry.count}</dd>
              </div>
            ))}
          </dl>
        </details>
      ) : null}

      {(result.speaker_links ?? 0) > 0 ? (
        <p className="import-scope-counts">已补充 {result.speaker_links} 条有来源的人物关联</p>
      ) : null}
      {result.imported === 0 && !result.speaker_links && !result.linked_sources && !result.withdrawn ? (
        <p className="import-zero" data-testid="import-zero-result">
          这次没有新增条目。{result.skipped > 0 ? '可展开查看跳过原因。' : result.duplicates > 0 ? '这些记录已经在库里了。' : null}
        </p>
      ) : null}

      <div className="import-actions">
        <button type="button" className="button" data-testid="import-view-imported" onClick={onViewImported}>
          查看 AstrBot 记忆
        </button>
        {(!!result.experiences || !!result.needs_model) && (
          <BackfillButton preview={preview} onClose={onClose} />
        )}
        <button type="button" className="ghost-button" onClick={onClose}>
          关闭
        </button>
      </div>

      {preview.accepted !== result.imported ? (
        <p className="import-expiry" data-testid="import-accepted-diff">
          预览时可导入 {preview.accepted} 条，实际新增 {result.imported} 条。
        </p>
      ) : null}
    </>
  );
}
