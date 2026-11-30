/**
 * 「关于与版本」里**过期确认**的表现。
 *
 * 后端事实（`src/ling/api/routes/version.py`、`deploy/updater/updater.py`）：
 *
 * - 确认从提交起只有 15 分钟有效期（`INSTALL_REQUEST_TTL_SECONDS = 15 * 60`）；
 * - 更新器接手时发现过期，写 `state: failed_not_started` +
 *   `failure.code: request_expired`，**在任何变更类操作之前**就退出；
 * - API 在该失败码下额外追加一条 `next_actions`：「回网页重新检查并确认更新」。
 *
 * 所以界面要做两件事，而且两件都不能省：
 *
 * 1. **别把它说成"更新失败"**——什么都没执行，旧版本还在跑；
 * 2. 给一个能真的走到重新确认的入口（重新检查），而不是"重试"。
 */
import { describe, expect, it } from 'vitest';
import { renderToStaticMarkup } from 'react-dom/server';
import {
  describeImageLastTaskLine,
  expiredRequestAction,
  imageUpdatePrimaryAction,
  imageUpdateFailureText,
  isExpiredUpdateRequest,
} from './components/AboutPage';
import type { ImageUpdateTaskV2, ImageUpdateV2 } from './types';

function task(overrides: Partial<ImageUpdateTaskV2> = {}): ImageUpdateTaskV2 {
  return {
    state: 'failed_not_started',
    stage: 'prepare',
    version: '0.1.3',
    failed_code: 'request_expired',
    failure: {
      code: 'request_expired',
      stage: 'prepare',
      message: '更新确认已过期或时钟不同步，请重新检查并确认更新',
    },
    ...overrides,
  };
}

function view(overrides: Partial<ImageUpdateV2> = {}): ImageUpdateV2 {
  return {
    state: 'available',
    target: { version: '0.1.3', digest: 'sha256:' + 'a'.repeat(64), commit: 'a'.repeat(40) },
    current: { version: '0.1.2', commit: 'b'.repeat(40), digest: 'sha256:' + 'b'.repeat(64) },
    task: task(),
    ...overrides,
  } as ImageUpdateV2;
}

describe('isExpiredUpdateRequest', () => {
  it('failed_not_started + request_expired 才算过期', () => {
    expect(isExpiredUpdateRequest(task())).toBe(true);
  });

  it('同一个状态但失败码不同（备份失败）不算过期——那种要人处理', () => {
    expect(
      isExpiredUpdateRequest(
        task({ failed_code: 'backup_failed', failure: { code: 'backup_failed', message: '备份没有完成' } }),
      ),
    ).toBe(false);
  });

  it('状态不是 failed_not_started 时，即便失败码写着过期也不算', () => {
    expect(isExpiredUpdateRequest(task({ state: 'needs_manual' }))).toBe(false);
    expect(isExpiredUpdateRequest(task({ state: 'succeeded' }))).toBe(false);
  });

  it('没有 failure 对象时退回 failed_code 判断', () => {
    const t = task();
    delete (t as { failure?: unknown }).failure;
    expect(isExpiredUpdateRequest(t)).toBe(true);
  });

  it('null / undefined 一律不算', () => {
    expect(isExpiredUpdateRequest(null)).toBe(false);
    expect(isExpiredUpdateRequest(undefined)).toBe(false);
  });
});

describe('文案', () => {
  it('过期不叫「失败」：说清没做任何变更', () => {
    const line = describeImageLastTaskLine(view());
    expect(line).toContain('确认已过期');
    expect(line).toContain('未做任何变更');
    expect(line).not.toContain('上次更新失败');
  });

  it('备份失败仍然是「失败」', () => {
    const line = describeImageLastTaskLine(
      view({
        task: task({
          failed_code: 'backup_failed',
          failure: { code: 'backup_failed', message: '备份没有完成' },
        }),
      }),
    );
    expect(line).toContain('上次更新失败');
  });

  it('失败码有中文说明，且说的是「重新检查再确认」', () => {
    expect(imageUpdateFailureText('request_expired')).toContain('重新检查');
    expect(imageUpdateFailureText('request_expired')).toContain('没有执行任何变更');
  });
});

describe('主按钮', () => {
  it('过期时按钮是「重新检查后再确认」，不是「更新到 vX」也不是「重试检查」', () => {
    const action = imageUpdatePrimaryAction(view(), { canWrite: true });
    expect(action.kind).toBe('recheck');
    expect(action.label).toBe('重新检查后再确认');
  });

  it('忙碌时标签变成「正在检查…」，仍然禁用', () => {
    const action = imageUpdatePrimaryAction(view(), { canWrite: true, busy: true });
    expect(action).toEqual({ kind: 'recheck', label: '正在检查…', disabled: true });
  });

  it('非 owner 仍然是查看详情：过期提示不能让只读用户以为自己能提交', () => {
    const action = imageUpdatePrimaryAction(view(), { canWrite: false });
    expect(action.kind).toBe('details');
  });

  it('没有过期任务时行为不变（available → 更新到 vX）', () => {
    const action = imageUpdatePrimaryAction(
      view({
        task: task({ state: 'succeeded', failed_code: null, failure: null }),
      }),
      { canWrite: true },
    );
    expect(action.kind).toBe('update');
    expect(action.label).toBe('更新到 v0.1.3');
  });

  it('expiredRequestAction 只对过期返回一句话', () => {
    expect(expiredRequestAction(task())).toBe('重新检查后再确认');
    expect(expiredRequestAction(task({ state: 'running', failed_code: null }))).toBeNull();
  });
});

describe('渲染', () => {
  it('过期任务的卡片里出现「下一步」与重新检查入口', async () => {
    const { ImageUpdatePanel } = await import('./components/AboutPage');
    const markup = renderToStaticMarkup(
      <ImageUpdatePanel
        state={{ view: view(), connection: 'ok', taskRequestId: null, submittedRequestId: null, failures: 0 } as never}
        canWrite
        checking={false}
        checkNotice={null}
        confirming={false}
        submitting={false}
        submitError={null}
        onCheck={() => undefined}
        onStartConfirm={() => undefined}
        onCancelConfirm={() => undefined}
        onConfirm={() => undefined}
      />,
    );
    expect(markup).toContain('重新检查后再确认');
  });
});
