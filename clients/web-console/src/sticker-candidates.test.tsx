// @vitest-environment jsdom
/**
 * 表情包管理页的「偷图待审池」：分区、角标、就地编辑、单张与批量审核。
 *
 * 夹具字段取自 `StickerCandidate.to_dict()`（`ling/domains/media/stickers.py`），
 * 请求 / 响应形状取自 `ling/api/routes/stickers.py`：
 * - 列表 `{ items }`，没有总数；
 * - approve 可带 `StickerTagOverrides`，返回 `{ item }`；
 * - reject 带 `{ block }`，返回 `{ item }`；
 * - batch `{ action, candidate_ids }` → `{ items, errors }`，逐条独立。
 */
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { api } from './api';
import { StickerExpressionPanel } from './components/StickerExpressionPanel';
import { CANDIDATE_PAGE_SIZE, formatPendingBadge } from './components/StickerCandidatePool';
import { normalizeTags, overridesFor, parseTagInput } from './stickerEmotions';
import type { StickerCandidate, StickerCandidateBatchResult } from './types';

afterEach(() => {
  cleanup();
  window.history.replaceState(null, '', '/');
  vi.unstubAllGlobals();
});

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } });
}

function candidate(id: string, patch: Partial<StickerCandidate> = {}): StickerCandidate {
  return {
    id,
    sha256: id.padEnd(64, '0'),
    storage_key: id.padEnd(64, '0'),
    mime_type: 'image/png',
    source_group_id: '100200300',
    seen_count: 3,
    status: 'pending_review',
    emotion_tags: ['happy', '摸鱼'],
    scene_hint: '下班前',
    caption: '下班了',
    confidence: 0.82,
    created_at: '2026-12-02T08:00:00+00:00',
    updated_at: '2026-12-02T08:05:00+00:00',
    ...patch,
  };
}

const C1 = candidate('c1');
const C2 = candidate('c2', { emotion_tags: ['speechless'], caption: '无语', seen_count: 5, confidence: 0.9 });
const C3 = candidate('c3', { emotion_tags: ['震惊'], caption: '', scene_hint: '', confidence: 0.6 });

interface Call {
  url: string;
  method: string;
  body: unknown;
  rawBody: BodyInit | null | undefined;
}

interface Routes {
  candidates?: (status: string | null) => StickerCandidate[];
  onApprove?: (id: string, body: unknown) => Response;
  onReject?: (id: string, body: unknown) => Response;
  onBatch?: (body: { action: string; candidate_ids: string[] }) => StickerCandidateBatchResult | Response;
}

function installFetch(routes: Routes): Call[] {
  const calls: Call[] = [];
  const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    const method = init?.method ?? 'GET';
    let body: unknown = null;
    if (typeof init?.body === 'string') body = JSON.parse(init.body);
    calls.push({ url, method, body, rawBody: init?.body });
    const path = url.split('?')[0] ?? '';
    if (path === '/v1/stickers' && method === 'GET') {
      return jsonResponse({ frequency: 'occasional', items: [], emotion_tags: [], platforms: [] });
    }
    if (path === '/v1/stickers/candidates' && method === 'GET') {
      const status = new URL(url, 'http://test').searchParams.get('status');
      return jsonResponse({ items: routes.candidates ? routes.candidates(status) : [] });
    }
    const action = /^\/v1\/stickers\/candidates\/([^/]+)\/(approve|reject)$/.exec(path);
    if (action && method === 'POST') {
      const [, id = '', verb] = action;
      if (verb === 'approve') {
        return routes.onApprove?.(id, body) ?? jsonResponse({ item: { ...candidate(id), status: 'approved' } });
      }
      const blocked = (body as { block?: boolean } | null)?.block === true;
      return routes.onReject?.(id, body)
        ?? jsonResponse({ item: { ...candidate(id), status: blocked ? 'blocked' : 'rejected' } });
    }
    if (path === '/v1/stickers/candidates/batch' && method === 'POST') {
      const request = body as { action: string; candidate_ids: string[] };
      const result = routes.onBatch?.(request) ?? {
        items: request.candidate_ids.map((id) => ({ ...candidate(id), status: request.action })),
        errors: [],
      };
      return result instanceof Response ? result : jsonResponse(result);
    }
    return jsonResponse({ error: { code: 'not_found', message: `unexpected ${method} ${url}` } }, 404);
  });
  vi.stubGlobal('fetch', fetchMock);
  return calls;
}

function pendingOnly(items: StickerCandidate[]) {
  return (status: string | null) => (status === 'pending_review' ? items : []);
}

async function openPool(): Promise<HTMLElement> {
  fireEvent.click(await screen.findByRole('button', { name: /^待审池/ }));
  return screen.getByTestId('sticker-candidate-pool');
}

const posts = (calls: Call[]) => calls.filter((call) => call.method === 'POST');

describe('表情包分区与待审角标', () => {
  it('默认停在已收录图库；角标在图库页就数出待审数量', async () => {
    installFetch({ candidates: pendingOnly([C1, C2]) });
    render(<StickerExpressionPanel />);
    const library = screen.getByRole('button', { name: /^表情图库/ });
    expect(library.getAttribute('aria-pressed')).toBe('true');
    expect((await screen.findByTestId('sticker-pending-badge')).textContent).toBe('2');
    expect(screen.getByTestId('sticker-candidate-pool').closest('[role="region"]')?.hasAttribute('hidden')).toBe(true);

    fireEvent.click(screen.getByRole('button', { name: /^待审池/ }));
    expect(screen.getByRole('button', { name: /^待审池/ }).getAttribute('aria-pressed')).toBe('true');
    expect(screen.getByTestId('sticker-candidate-pool').closest('[role="region"]')?.hasAttribute('hidden')).toBe(false);
    expect(screen.getByTestId('sticker-auto-tag').closest('[role="region"]')?.hasAttribute('hidden')).toBe(true);
  });

  it('没有待审时不画角标（0 不是需要处理的数字）', async () => {
    const calls = installFetch({ candidates: () => [] });
    render(<StickerExpressionPanel />);
    await waitFor(() => expect(calls.some((call) => call.url.startsWith('/v1/stickers/candidates'))).toBe(true));
    await screen.findByTestId('candidate-empty');
    expect(screen.queryByTestId('sticker-pending-badge')).toBeNull();
  });

  it('拿满一页（没有总数）显示 99+', async () => {
    const many = Array.from({ length: CANDIDATE_PAGE_SIZE }, (_, index) => candidate(`m${index}`));
    installFetch({ candidates: pendingOnly(many) });
    render(<StickerExpressionPanel />);
    expect((await screen.findByTestId('sticker-pending-badge')).textContent).toBe('99+');
  });

  it('formatPendingBadge 的边界', () => {
    expect(formatPendingBadge(null)).toBeNull();
    expect(formatPendingBadge(0)).toBeNull();
    expect(formatPendingBadge(1)).toBe('1');
    expect(formatPendingBadge(CANDIDATE_PAGE_SIZE - 1)).toBe('99');
    expect(formatPendingBadge(CANDIDATE_PAGE_SIZE)).toBe('99+');
  });
});

describe('待审卡片', () => {
  it('预览图走候选图片端点，展示来源群、出现次数、情绪标签与梗文案', async () => {
    const calls = installFetch({ candidates: pendingOnly([C1]) });
    render(<StickerExpressionPanel />);
    await openPool();
    const card = await screen.findByTestId('candidate-card-c1');
    expect(within(card).getByRole('img').getAttribute('src')).toBe('/v1/stickers/candidates/c1/image');
    expect(card.textContent).toContain('来源群 100200300');
    expect(card.textContent).toContain('出现 3 次');
    expect(card.textContent).toContain('82%');
    expect(within(card).getByText('开心')).toBeTruthy();
    expect(within(card).getByText('摸鱼')).toBeTruthy();
    expect(within(card).getByText('「下班了」')).toBeTruthy();
    const list = calls.find((call) => call.url.startsWith('/v1/stickers/candidates?'));
    expect(list?.url).toBe('/v1/stickers/candidates?status=pending_review&limit=100&offset=0');
  });

  it('标签一个都没命中预设情绪时提前提示（收录后选不到它）', async () => {
    installFetch({ candidates: pendingOnly([C1, C3]) });
    render(<StickerExpressionPanel />);
    await openPool();
    const withPreset = await screen.findByTestId('candidate-card-c1');
    const withoutPreset = screen.getByTestId('candidate-card-c3');
    expect(withoutPreset.textContent).toContain('未命中情绪分类');
    expect(withPreset.textContent).not.toContain('未命中情绪分类');
  });
});

describe('单张审核', () => {
  it('切换筛选时保留隐藏候选的修改提示，收录后清除', async () => {
    installFetch({ candidates: pendingOnly([C1]) });
    const onDirtyChange = vi.fn();
    render(<StickerExpressionPanel onDirtyChange={onDirtyChange} />);
    await openPool();
    fireEvent.click(await screen.findByTestId('candidate-edit-c1'));
    fireEvent.change(screen.getByLabelText('梗文案'), { target: { value: '明天见' } });
    expect(onDirtyChange).toHaveBeenLastCalledWith(true);
    fireEvent.click(screen.getByTestId('candidate-filter-pending_tag'));
    await screen.findByText('没有正在识别的候选。');
    expect(onDirtyChange).toHaveBeenLastCalledWith(true);
    fireEvent.click(screen.getByTestId('candidate-filter-pending_review'));
    await screen.findByTestId('candidate-edited-c1');
    fireEvent.click(screen.getByTestId('candidate-approve-c1'));
    await waitFor(() => expect(onDirtyChange).toHaveBeenLastCalledWith(false));
  });

  it('就地编辑后收录：覆盖随 approve 提交，卡片移走，图库后台刷新', async () => {
    const calls = installFetch({ candidates: pendingOnly([C1, C2]) });
    render(<StickerExpressionPanel />);
    await openPool();
    fireEvent.click(await screen.findByTestId('candidate-edit-c1'));
    const editor = screen.getByTestId('candidate-editor-c1');
    fireEvent.click(within(editor).getByRole('button', { name: '害羞' }));
    fireEvent.change(within(editor).getByLabelText('梗文案'), { target: { value: '准点下班' } });
    fireEvent.click(within(editor).getByRole('button', { name: '完成' }));
    expect(screen.getByTestId('candidate-edited-c1').textContent).toBe('已修改 · 收录时生效');
    // 编辑只改本地草稿：此刻一个写请求都不该发。
    expect(posts(calls)).toHaveLength(0);

    const libraryLoads = () => calls.filter((call) => call.url === '/v1/stickers' && call.method === 'GET').length;
    const before = libraryLoads();
    fireEvent.click(screen.getByTestId('candidate-approve-c1'));
    await waitFor(() => expect(screen.queryByTestId('candidate-card-c1')).toBeNull());
    const approve = posts(calls)[0]!;
    expect(approve.url).toBe('/v1/stickers/candidates/c1/approve');
    expect(approve.body).toEqual({ emotion_tags: ['happy', 'shy', '摸鱼'], caption: '准点下班' });
    expect(screen.getByTestId('candidate-notice').textContent).toContain('已收录 1 张');
    expect(screen.getByTestId('candidate-card-c2')).toBeTruthy();
    await waitFor(() => expect(libraryLoads()).toBe(before + 1));
  });

  it('没改过就收录：不带请求体（沿用 VLM 结果）', async () => {
    const calls = installFetch({ candidates: pendingOnly([C2]) });
    render(<StickerExpressionPanel />);
    await openPool();
    fireEvent.click(await screen.findByTestId('candidate-approve-c2'));
    await waitFor(() => expect(posts(calls)).toHaveLength(1));
    expect(posts(calls)[0]!.rawBody).toBeUndefined();
  });

  it('忽略发 block:false；拉黑要点两下，第二下才发 block:true', async () => {
    const calls = installFetch({ candidates: pendingOnly([C1, C2]) });
    render(<StickerExpressionPanel />);
    await openPool();
    fireEvent.click(await screen.findByTestId('candidate-reject-c1'));
    await waitFor(() => expect(screen.queryByTestId('candidate-card-c1')).toBeNull());
    expect(posts(calls)[0]).toMatchObject({ url: '/v1/stickers/candidates/c1/reject', body: { block: false } });

    const block = screen.getByTestId('candidate-block-c2');
    fireEvent.click(block);
    expect(block.textContent).toBe('确认拉黑');
    expect(posts(calls)).toHaveLength(1);
    fireEvent.click(block);
    await waitFor(() => expect(screen.queryByTestId('candidate-card-c2')).toBeNull());
    expect(posts(calls)[1]).toMatchObject({ url: '/v1/stickers/candidates/c2/reject', body: { block: true } });
  });

  it('409 用后端原文标在卡片上，卡片留着', async () => {
    installFetch({
      candidates: pendingOnly([C1]),
      onApprove: () =>
        jsonResponse({ error: { code: 'conflict', message: '该表情包已永久拉黑', retriable: false } }, 409),
    });
    render(<StickerExpressionPanel />);
    await openPool();
    fireEvent.click(await screen.findByTestId('candidate-approve-c1'));
    const card = screen.getByTestId('candidate-card-c1');
    await waitFor(() => expect(within(card).getByRole('alert').textContent).toBe('该表情包已永久拉黑'));
  });
});

describe('多选与批量', () => {
  it('全选本页区分部分选中、全选和取消，切换分区不丢选择', async () => {
    installFetch({ candidates: pendingOnly([C1, C2, C3]) });
    render(<StickerExpressionPanel />);
    await openPool();
    const all = await screen.findByTestId('candidate-select-all') as HTMLInputElement;
    const check = within(screen.getByTestId('candidate-card-c1')).getByRole('checkbox');
    expect(all.indeterminate).toBe(false);
    fireEvent.click(check);
    expect(all.checked).toBe(false);
    expect(all.indeterminate).toBe(true);
    fireEvent.click(screen.getByRole('button', { name: /^表情图库/ }));
    await openPool();
    expect(all.indeterminate).toBe(true);
    fireEvent.click(all);
    expect(all.checked).toBe(true);
    expect(all.indeterminate).toBe(false);
    expect(screen.getByText('已选 3 张')).toBeTruthy();
    fireEvent.click(all);
    expect(all.checked).toBe(false);
    expect(all.indeterminate).toBe(false);
    expect(screen.queryByTestId('candidate-batch-bar')).toBeNull();
  });

  it('批量收录：改过标签的逐条 approve，其余一次 batch', async () => {
    const calls = installFetch({ candidates: pendingOnly([C1, C2, C3]) });
    render(<StickerExpressionPanel />);
    const pool = await openPool();
    await screen.findByTestId('candidate-card-c1');
    fireEvent.click(within(screen.getByTestId('candidate-card-c1')).getByRole('checkbox'));
    fireEvent.click(within(screen.getByTestId('candidate-card-c2')).getByRole('checkbox'));
    expect(within(pool).getByTestId('candidate-batch-bar').textContent).toContain('已选 2 张');

    fireEvent.click(screen.getByTestId('candidate-edit-c1'));
    fireEvent.change(screen.getByLabelText('梗文案'), { target: { value: '摸鱼时间' } });
    fireEvent.click(screen.getByTestId('candidate-batch-approve'));

    await waitFor(() => expect(screen.queryByTestId('candidate-card-c2')).toBeNull());
    expect(screen.queryByTestId('candidate-card-c1')).toBeNull();
    expect(screen.getByTestId('candidate-card-c3')).toBeTruthy();
    const writes = posts(calls);
    expect(writes).toHaveLength(2);
    expect(writes[0]).toMatchObject({ url: '/v1/stickers/candidates/c1/approve', body: { caption: '摸鱼时间' } });
    expect(writes[1]).toMatchObject({
      url: '/v1/stickers/candidates/batch',
      body: { action: 'approve', candidate_ids: ['c2'] },
    });
    expect(screen.getByTestId('candidate-notice').textContent).toContain('已收录 2 张');
    expect(screen.queryByTestId('candidate-batch-bar')).toBeNull();
  });

  it('批量部分失败：成功的移走，失败的留下并标原因，提示不说"全部成功"', async () => {
    installFetch({
      candidates: pendingOnly([C1, C2]),
      onBatch: (request) => ({
        items: [{ ...C1, status: 'rejected' }],
        errors: request.candidate_ids
          .filter((id) => id !== 'c1')
          .map((id) => ({ id, status_code: 404, message: '表情包候选不存在' })),
      }),
    });
    render(<StickerExpressionPanel />);
    await openPool();
    fireEvent.click(await screen.findByTestId('candidate-select-all'));
    fireEvent.click(screen.getByTestId('candidate-batch-reject'));

    await waitFor(() => expect(screen.queryByTestId('candidate-card-c1')).toBeNull());
    const failed = screen.getByTestId('candidate-card-c2');
    expect(within(failed).getByRole('alert').textContent).toBe('表情包候选不存在');
    const notice = screen.getByTestId('candidate-notice');
    expect(notice.textContent).toContain('已忽略 1 张');
    expect(notice.textContent).toContain('1 张没有处理成功');
    expect(notice.className).toContain('stk__notice--warn');
    // 失败的那张仍然选中，可以直接重试。
    expect(screen.getByTestId('candidate-batch-bar').textContent).toContain('已选 1 张');
  });

  it('批量拉黑同样两步确认', async () => {
    const calls = installFetch({ candidates: pendingOnly([C1, C2]) });
    render(<StickerExpressionPanel />);
    await openPool();
    fireEvent.click(await screen.findByTestId('candidate-select-all'));
    const block = screen.getByTestId('candidate-batch-block');
    fireEvent.click(block);
    expect(block.textContent).toBe('确认拉黑 2 张');
    expect(posts(calls)).toHaveLength(0);
    fireEvent.click(block);
    await waitFor(() => expect(posts(calls)).toHaveLength(1));
    expect(posts(calls)[0]!.body).toEqual({ action: 'block', candidate_ids: ['c1', 'c2'] });
  });
});

describe('草稿与覆盖（纯函数）', () => {
  it('normalizeTags 与后端 _apply_tags 同规则：trim、小写、去重保序、最多 16 个', () => {
    expect(normalizeTags([' Happy', 'happy', '', '摸鱼 '])).toEqual(['happy', '摸鱼']);
    expect(normalizeTags(Array.from({ length: 20 }, (_, i) => `t${i}`))).toHaveLength(16);
    expect(parseTagInput('摸鱼，震惊、 a,b')).toEqual(['摸鱼', '震惊', 'a', 'b']);
  });

  it('overridesFor 只放改过的键；没改返回 undefined', () => {
    expect(overridesFor(C1, undefined)).toBeUndefined();
    expect(overridesFor(C1, { emotion_tags: ['HAPPY', '摸鱼'], caption: ' 下班了 ', scene_hint: '下班前' })).toBeUndefined();
    expect(overridesFor(C1, { emotion_tags: ['happy'], caption: '下班了', scene_hint: '' })).toEqual({
      emotion_tags: ['happy'],
      scene_hint: '',
    });
  });
});

describe('api：候选池封装准确解包', () => {
  it('list 拼查询串并解包 items；缺 items 时给空数组', async () => {
    const calls = installFetch({ candidates: () => [C1] });
    const rows = await api.listStickerCandidates({ status: 'pending_tag', group_id: '100200300', limit: 20, offset: 40 });
    expect(rows.map((row) => row.id)).toEqual(['c1']);
    expect(calls[0]!.url).toBe('/v1/stickers/candidates?status=pending_tag&group_id=100200300&limit=20&offset=40');
    vi.stubGlobal('fetch', vi.fn(async () => jsonResponse({})));
    expect(await api.listStickerCandidates()).toEqual([]);
  });

  it('approve / reject 解包 item；batch 缺字段时补齐', async () => {
    installFetch({ candidates: () => [] });
    const approved = await api.approveStickerCandidate('c1', { caption: 'x' });
    expect(approved).toMatchObject({ id: 'c1', status: 'approved' });
    const blocked = await api.rejectStickerCandidate('c2', true);
    expect(blocked).toMatchObject({ id: 'c2', status: 'blocked' });
    vi.stubGlobal('fetch', vi.fn(async () => jsonResponse({ items: [C1] })));
    expect(await api.batchStickerCandidates('approve', ['c1'])).toEqual({ items: [C1], errors: [] });
  });
});
