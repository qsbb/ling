// @vitest-environment jsdom
/**
 * 表情标签：手动标注、留空新增、批量自动打标。
 *
 * ## 夹具
 *
 * `GET /v1/stickers` 的四类记录（手工标记图、未标记上传图、外链记录、坏图）
 * 抄自 `src/ling/domains/media/stickers.py` 的处理规则：
 * `auto_tag_stickers` 跳过 `manual_edited`，`classify` 只解码 `data:image/*;base64`
 * 且长度不超 `MAX_STICKER_BYTES`。所以要覆盖"保留 / 更新 / 跳过"三种结果，
 * 存量里必须同时有手改过的、可解码的、外链的和坏图的。
 */
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { StickerExpressionPanel } from './components/StickerExpressionPanel';
import type {
  PlatformCapability,
  StickerAutoTagResult,
  StickerFrequency,
  StickerRecord,
} from './types';

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'content-type': 'application/json' },
  });
}

const PNG_DATA_URL =
  'data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==';

const TAGS = ['happy', 'playful', 'speechless', 'confused', 'shy', 'goodnight', 'cheer'];

const PLATFORMS: PlatformCapability[] = [];

const MANUAL: StickerRecord = {
  sticker_id: 'stk_manual',
  label: '比耶',
  emotion: 'happy',
  image_url: PNG_DATA_URL,
  mime_type: 'image/png',
  created_at: '2026-11-29T10:00:00Z',
  manual_edited: true,
};

const UNTAGGED: StickerRecord = {
  sticker_id: 'stk_untagged',
  label: '新上传',
  emotion: '',
  image_url: PNG_DATA_URL,
  mime_type: 'image/png',
  created_at: '2026-11-29T11:00:00Z',
  manual_edited: false,
};

const EXTERNAL: StickerRecord = {
  sticker_id: 'stk_external',
  label: '外链图',
  emotion: '',
  image_url: 'https://example.test/a.png',
  mime_type: 'image/png',
  created_at: '2026-11-29T12:00:00Z',
  manual_edited: false,
};

interface Routes {
  items?: () => StickerRecord[];
  frequency?: StickerFrequency;
  onAutoTag?: () => Response;
  onEmotion?: (stickerId: string, emotion: string) => Response;
}
interface Call {
  url: string;
  method: string;
  body: unknown;
}

function installFetch(routes: Routes): Call[] {
  const calls: Call[] = [];
  const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    const method = init?.method ?? 'GET';
    let body: unknown = null;
    if (typeof init?.body === 'string') {
      try {
        body = JSON.parse(init.body);
      } catch {
        body = init.body;
      }
    }
    calls.push({ url, method, body });
    if (url === '/v1/stickers' && method === 'GET') {
      return jsonResponse({
        frequency: routes.frequency ?? 'occasional',
        items: routes.items ? routes.items() : [],
        emotion_tags: TAGS,
        platforms: PLATFORMS,
      });
    }
    if (url.startsWith('/v1/stickers/candidates')) {
      // 待审池常驻在隐藏的 Tab 里，挂载时会读一次候选；这组测试不关心它。
      return jsonResponse({ items: [] });
    }
    if (url === '/v1/stickers' && method === 'POST') {
      return jsonResponse({ ...UNTAGGED, ...(body as Partial<StickerRecord>) });
    }
    if (url === '/v1/stickers/stk_untagged' && method === 'DELETE') {
      return jsonResponse({ deleted: true, sticker_id: 'stk_untagged' });
    }
    if (url === '/v1/stickers/auto-tag') {
      return routes.onAutoTag
        ? routes.onAutoTag()
        : jsonResponse({ total: 0, tagged: 0, skipped_manual: 0, skipped_invalid: 0 });
    }
    if (url.startsWith('/v1/stickers/') && url.endsWith('/emotion')) {
      const stickerId = url.split('/')[3] ?? '';
      const emotion = (body as { emotion?: string })?.emotion ?? '';
      if (routes.onEmotion) return routes.onEmotion(stickerId, emotion);
      const record = (routes.items ? routes.items() : []).find((item) => item.sticker_id === stickerId);
      return jsonResponse({ item: { ...(record ?? UNTAGGED), emotion, manual_edited: true } });
    }
    return jsonResponse({ error: { code: 'not_found', message: 'unexpected' } }, 404);
  });
  vi.stubGlobal('fetch', fetchMock);
  return calls;
}

describe('表情图库', () => {
  it('上传采用当前名称和标签，成功后清空本次输入和待保存提示', async () => {
    const calls = installFetch({});
    const onDirtyChange = vi.fn();
    render(<StickerExpressionPanel onDirtyChange={onDirtyChange} />);
    await screen.findByText(/还没有上传表情包/);
    fireEvent.change(screen.getByLabelText('表情名称'), { target: { value: '飞吻' } });
    fireEvent.change(screen.getByLabelText('情绪标签'), { target: { value: 'shy' } });
    expect(onDirtyChange).toHaveBeenLastCalledWith(true);
    const photo = new File(['png'], 'sample.png', { type: 'image/png' });
    fireEvent.change(screen.getByLabelText('上传表情图'), { target: { files: [photo] } });
    await screen.findByText('飞吻');
    expect(calls.find(c => c.method === 'POST')?.body).toMatchObject({ label: '飞吻', emotion: 'shy' });
    expect((screen.getByLabelText('表情名称') as HTMLInputElement).value).toBe('');
    expect((screen.getByLabelText('情绪标签') as HTMLSelectElement).value).toBe('');
    await waitFor(() => expect(onDirtyChange).toHaveBeenLastCalledWith(false));
  });

  it('删除可取消，明确确认后只移除对应图片', async () => {
    const calls = installFetch({ items: () => [MANUAL, UNTAGGED] });
    render(<StickerExpressionPanel />);
    const card = within(await screen.findByTestId('sticker-card-stk_untagged'));
    fireEvent.click(card.getByRole('button', { name: '删除' }));
    fireEvent.click(card.getByRole('button', { name: '取消' }));
    expect(calls.some(c => c.method === 'DELETE')).toBe(false);
    fireEvent.click(card.getByRole('button', { name: '删除' }));
    fireEvent.click(card.getByRole('button', { name: '确认删除「新上传」' }));
    await waitFor(() => expect(screen.queryByTestId('sticker-card-stk_untagged')).toBeNull());
    expect(screen.getByTestId('sticker-card-stk_manual')).toBeTruthy();
    expect(calls.filter(c => c.method === 'DELETE').map(c => c.url)).toEqual(['/v1/stickers/stk_untagged']);
  });
});

describe('手动标注', () => {
  it('未分类的记录显示"未分类"，改标签走 PATCH 并采纳响应里的 item', async () => {
    const calls = installFetch({ items: () => [UNTAGGED] });
    render(<StickerExpressionPanel />);

    fireEvent.click(await screen.findByRole('button', { name: '改标签' }));
    const select = screen.getByLabelText('新上传 的情绪标签') as HTMLSelectElement;
    expect(select.value).toBe('');
    expect(within(select).getByRole('option', { name: '选择标签' })).toBeTruthy();
    fireEvent.change(select, { target: { value: 'shy' } });

    await waitFor(() => {
      const patches = calls.filter((call) => call.method === 'PATCH');
      expect(patches).toHaveLength(1);
    });
    const patch = calls.find((call) => call.method === 'PATCH')!;
    expect(patch.url).toBe('/v1/stickers/stk_untagged/emotion');
    expect(patch.body).toEqual({ emotion: 'shy' });
    await waitFor(() => {
      const card = screen.getByTestId('sticker-card-stk_untagged');
      expect(within(card).getByText('害羞')).toBeTruthy();
    });
    // 选择框收起，回到「改标签」按钮——改完就该看到结果，不该还挂着一个空下拉。
    expect(screen.getByRole('button', { name: '改标签' })).toBeTruthy();
  });

  it('手工标注过的条目也允许改（它是最后一次人工意见）', async () => {
    const calls = installFetch({ items: () => [MANUAL] });
    render(<StickerExpressionPanel />);
    fireEvent.click(await screen.findByRole('button', { name: '改标签' }));
    fireEvent.change(screen.getByLabelText('比耶 的情绪标签'), { target: { value: 'cheer' } });

    await waitFor(() => {
      expect(calls.filter((call) => call.method === 'PATCH')).toHaveLength(1);
    });
    expect(calls.find((call) => call.method === 'PATCH')?.body).toEqual({ emotion: 'cheer' });
  });
});

describe('留空新增', () => {
  it('标签下拉默认是"先不分类"，提交的 emotion 是空串', async () => {
    installFetch({ items: () => [] });
    render(<StickerExpressionPanel />);
    const select = (await screen.findByLabelText('情绪标签')) as HTMLSelectElement;
    expect(select.value).toBe('');
    expect(within(select).getByRole('option', { name: '先不分类（等自动打标）' })).toBeTruthy();
  });
});

describe('批量自动打标', () => {
  const RESULT: StickerAutoTagResult = {
    total: 4,
    tagged: 1,
    skipped_manual: 1,
    skipped_invalid: 2,
  };

  it('执行后展示四类计数，并**重新拉一次列表**（以服务端为准）', async () => {
    let after = false;
    const calls = installFetch({
      items: () => {
        if (!after) return [MANUAL, UNTAGGED, EXTERNAL];
        after = true;
        return [MANUAL, { ...UNTAGGED, emotion: 'playful' }, EXTERNAL];
      },
      onAutoTag: () => {
        after = true;
        return jsonResponse(RESULT);
      },
    });
    render(<StickerExpressionPanel />);
    await screen.findByText('新上传');

    fireEvent.click(screen.getByTestId('sticker-auto-tag'));

    await waitFor(() => {
      expect(screen.getByTestId('sticker-auto-tag-result').textContent).toContain('共 4 张');
    });
    const text = screen.getByTestId('sticker-auto-tag-result').textContent ?? '';
    expect(text).toContain('新标 1 张');
    expect(text).toContain('保留手工标注 1 张');
    expect(text).toContain('跳过不可用 2 张');

    // 刷新后的列表：未标记那张已经是 playful，外链那张仍未分类。
    await waitFor(() => {
      expect(
        within(screen.getByTestId('sticker-card-stk_untagged')).getByText('调皮 / 撒娇'),
      ).toBeTruthy();
    });
    expect(within(screen.getByTestId('sticker-card-stk_external')).getByText('未分类')).toBeTruthy();
    expect(within(screen.getByTestId('sticker-card-stk_manual')).getByText('开心')).toBeTruthy();
    expect(calls.filter((call) => call.url === '/v1/stickers' && call.method === 'GET')).toHaveLength(2);
  });

  it('没有任何表情时按钮禁用（不发一个必然空转的请求）', async () => {
    installFetch({ items: () => [] });
    render(<StickerExpressionPanel />);
    const button = (await screen.findByTestId('sticker-auto-tag')) as HTMLButtonElement;
    expect(button.disabled).toBe(true);
  });

  it('409：引导去配置视觉模型，并且不谎报"完成"', async () => {
    installFetch({
      items: () => [UNTAGGED],
      onAutoTag: () =>
        jsonResponse(
          {
            schema_version: 'v1',
            error: {
              code: 'config_invalid',
              message: '请配置视觉模型并关闭测试模式',
              retriable: false,
            },
          },
          409,
        ),
    });
    render(<StickerExpressionPanel />);
    fireEvent.click(await screen.findByTestId('sticker-auto-tag'));

    await waitFor(() => {
      expect(screen.getByRole('button', { name: '去设置里配置' })).toBeTruthy();
    });
    // 两条 alert 同时存在是刻意的：一条是"为什么失败"，一条是"下一步去哪"。
    const alerts = screen.getAllByRole('alert').map((node) => node.textContent ?? '');
    expect(alerts.some((text) => text.includes('自动打标需要先配好视觉模型'))).toBe(true);
    expect(screen.queryByTestId('sticker-auto-tag-result')).toBeNull();
  });
});
