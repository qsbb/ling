// @vitest-environment jsdom
/**
 * 创作生图与衣橱面板：按交接单的验收场景逐条走一遍真实交互。
 *
 * ## 夹具从哪来
 *
 * 请求体形状与响应形状抄自后端路由本身：
 * - `src/ling/api/routes/world_extras.py`（generate / wardrobe 的模型与状态码）；
 * - `tests/integration/test_creative_generation_handoff.py`（targets 的写法与 409）。
 *
 * ## 每个场景要证明什么（以及不能证明什么）
 *
 * - 主模型成功 → 请求体只有 `targets`，且顺序是 [主]；卡片换成响应里的草稿。
 * - 主备重复 → **根本不发请求**。这一条的区分力在"0 次调用"：只校验按钮
 *   disabled 的实现会在 `handleGenerate` 里照样调用一次。
 * - 处理中刷新 → 服务端说 `running` 时按钮禁用。证明界面读的是服务端状态，
 *   不是本地"我刚才点过"。
 * - 超时未明 → 409 之后只多发一次 `GET /v1/world/creative`，**没有第二次
 *   generate**。这条是交接单里"无再次请求"的唯一证据。
 */
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { Wardrobe } from './components/persona/Wardrobe';
import { WorldExtrasPanel, imageModelOptions } from './components/WorldExtrasPanel';
import type { CreativeDraftRecord, ProviderView, WardrobeItem } from './types';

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

function errorResponse(code: string, status: number, detail: string | null = null): Response {
  return jsonResponse(
    { schema_version: 'v1', error: { code, message: '失败', retriable: false, detail } },
    status,
  );
}

const DRAFT: CreativeDraftRecord = {
  draft_id: 'd1',
  kind: 'creative_sketch',
  caption: '散步',
  image_prompt: 'a quiet street',
  image_url: null,
  state: 'draft',
  target_channel: null,
  note: '',
  created_at: '2026-11-30T10:00:00Z',
  generation_state: 'none',
  generation_error: null,
};

const REALITY = {
  config: { city: '', latitude: null, longitude: null, enabled: false },
  weather: {
    city: '',
    condition: '',
    temperature_c: null,
    is_day: null,
    observed_at: null,
    status: 'unconfigured' as const,
    note: '',
  },
};

function provider(overrides: Partial<ProviderView> = {}): ProviderView {
  return {
    provider_id: 'studio',
    kind: 'openai_compatible',
    capabilities: ['chat'],
    base_url: 'https://example.test/v1',
    enabled: true,
    has_secret: true,
    secret_last4: '0000',
    secret_fingerprint: 'fp',
    extra: {},
    models: [{ model_id: 'image-model', note: '', enabled: true }],
    timeout_seconds: 60,
    max_output_tokens: null,
    daily_token_limit: null,
    ...overrides,
  };
}

const SETTINGS = {
  schema_version: 'v1',
  revision: 3,
  test_mode: false,
  log_access_denials: false,
  providers: [
    provider(),
    provider({
      provider_id: 'backup',
      models: [{ model_id: 'fallback-model', note: '', enabled: true }],
    }),
  ],
  profiles: [],
  revisions: [],
  known_kinds: ['openai_compatible'],
  known_profiles: [],
  slots: [],
  profile_resolutions: [],
};

interface RouteTable {
  drafts?: () => CreativeDraftRecord[];
  wardrobe?: () => WardrobeItem[];
  portrait?: boolean;
  onGenerate?: (body: unknown) => Response;
  onWardrobePut?: (outfitId: string, body: WardrobeItem) => WardrobeItem;
}

interface Call {
  url: string;
  method: string;
  body: unknown;
}

function installFetch(routes: RouteTable): Call[] {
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

    if (url === '/v1/world/reality') return jsonResponse(REALITY);
    if (url === '/v1/world/diary') return jsonResponse({ entries: [] });
    if (url === '/v1/world/wardrobe' && method === 'GET') {
      return jsonResponse({
        items: routes.wardrobe ? routes.wardrobe() : [],
        ...(routes.portrait ? { signature: 'current', name: '青', has_prompt: true, has_reference: true,
          today: { name: '外套' } } : {}),
      });
    }
    if (url === '/v1/world/creative' && method === 'GET') {
      return jsonResponse({ drafts: routes.drafts ? routes.drafts() : [DRAFT] });
    }
    if (url === '/v1/world/creative/d1/share' && method === 'POST') {
      return jsonResponse({
        plan: { decision: 'share_with_image', reason: '预览', simulated: true, delivered: false },
        draft: DRAFT,
      });
    }
    if (url.startsWith('/v1/world/creative/') && url.endsWith('/generate')) {
      return routes.onGenerate
        ? routes.onGenerate(body)
        : jsonResponse({ draft: DRAFT });
    }
    if (url === '/v1/settings/config') return jsonResponse(SETTINGS);
    if (url.startsWith('/v1/world/wardrobe/')) {
      if (method === 'DELETE') return jsonResponse({ deleted: true });
      const outfitId = url.split('/').pop() ?? '';
      const saved: WardrobeItem = {
        outfit_id: outfitId,
        name: 'x',
        description_zh: 'y',
        prompt_tags_en: 'z',
        weather_suitability: ['any'],
        formality: 'casual',
        ...(body as Partial<WardrobeItem>),
      };
      return jsonResponse({
        item: routes.onWardrobePut ? routes.onWardrobePut(outfitId, saved) : saved,
      });
    }
    return jsonResponse({ error: { code: 'not_found', message: 'unexpected' } }, 404);
  });
  vi.stubGlobal('fetch', fetchMock);
  return calls;
}

function generateCalls(calls: Call[]): Call[] {
  return calls.filter((call) => call.url.endsWith('/generate'));
}

async function selectPrimary() {
  const select = (await screen.findByLabelText('主模型')) as HTMLSelectElement;
  fireEvent.change(select, { target: { value: 'studio\u0000image-model' } });
  return select;
}

describe('创作分享预览', () => {
  it('明确未发送，不把遗留的 shared 草稿显示为送达', async () => {
    const calls = installFetch({ drafts: () => [{ ...DRAFT, state: 'shared', note: '历史已分享' }] });
    render(<WorldExtrasPanel />);
    expect((await screen.findByTestId('creative-d1')).textContent).toContain('草稿');
    expect(screen.queryByText(/历史已分享/)).toBeNull();
    fireEvent.change(screen.getByLabelText('预览平台'), { target: { value: 'onebot' } });
    fireEvent.click(await screen.findByRole('button', { name: '预览分享方式' }));
    expect((await screen.findByText(/分享预览（未发送）/)).textContent).toContain('可预览图文');
    expect(calls.filter((call) => call.method === 'POST')).toEqual([
      { url: '/v1/world/creative/d1/share', method: 'POST', body: { channel: 'onebot' } },
    ]);
  });
});

describe('创作生图：候选与请求', () => {
  it('候选只来自已发布、已启用、有地址的 openai 兼容供应商的已启用模型', () => {
    const options = imageModelOptions([
      provider(),
      provider({ provider_id: 'off', enabled: false }),
      provider({ provider_id: 'no-url', base_url: null }),
      provider({ provider_id: 'embed', kind: 'openai_embedding' }),
      provider({
        provider_id: 'other',
        models: [
          { model_id: 'disabled-model', note: '', enabled: false },
          { model_id: 'second', note: '', enabled: true },
        ],
      }),
    ]);
    expect(options.map((option) => option.key)).toEqual([
      'studio\u0000image-model',
      'other\u0000second',
    ]);
  });

  it('主模型成功：只发一次 generate，请求体是 [主] 且卡片换成响应里的草稿', async () => {
    const generated: CreativeDraftRecord = {
      ...DRAFT,
      generation_state: 'ready',
      image_url: 'https://example.test/image.png',
    };
    const calls = installFetch({ onGenerate: () => jsonResponse({ draft: generated }) });
    render(<WorldExtrasPanel />);
    await selectPrimary();

    fireEvent.click(await screen.findByTestId('creative-generate-d1'));

    await waitFor(() => {
      expect(generateCalls(calls)).toHaveLength(1);
    });
    expect(generateCalls(calls)[0]?.body).toEqual({
      targets: [{ provider_id: 'studio', model_id: 'image-model' }],
    });
    // 响应里的草稿被采纳：图片出现，按钮变成已生成并禁用。
    await waitFor(() => {
      expect(
        screen.getByAltText('散步 的插画'),
      ).toBeTruthy();
    });
    expect((screen.getByTestId('creative-generate-d1') as HTMLButtonElement).disabled).toBe(true);
  });

  it('主备都选：请求体按 [主, 备] 顺序发出', async () => {
    const calls = installFetch({});
    render(<WorldExtrasPanel />);
    await selectPrimary();
    fireEvent.change((await screen.findByLabelText('备用模型')) as HTMLSelectElement, {
      target: { value: 'backup\u0000fallback-model' },
    });
    expect(screen.queryByText('备用模型不能和主模型相同')).toBeNull();
    fireEvent.click(screen.getByTestId('creative-generate-d1'));

    await waitFor(() => {
      expect(generateCalls(calls)).toHaveLength(1);
    });
    expect(generateCalls(calls)[0]?.body).toEqual({
      targets: [
        { provider_id: 'studio', model_id: 'image-model' },
        { provider_id: 'backup', model_id: 'fallback-model' },
      ],
    });
  });

  it('主备组合相同：**一次请求都不发**', async () => {
    const calls = installFetch({});
    render(<WorldExtrasPanel />);
    await selectPrimary();
    fireEvent.change((await screen.findByLabelText('备用模型')) as HTMLSelectElement, {
      target: { value: 'studio\u0000image-model' },
    });
    fireEvent.click(screen.getByTestId('creative-generate-d1'));

    await waitFor(() => {
      expect(screen.getByRole('alert').textContent).toContain('备用模型不能和主模型相同');
    });
    expect(generateCalls(calls)).toHaveLength(0);
  });

  it('没选主模型时不发请求', async () => {
    const calls = installFetch({});
    render(<WorldExtrasPanel />);
    await screen.findByLabelText('主模型');
    fireEvent.click(screen.getByTestId('creative-generate-d1'));
    render(<WorldExtrasPanel />);
    fireEvent.click(await screen.findByTestId('creative-generate-d1'));
    await waitFor(() => {
      expect(screen.getByRole('alert').textContent).toContain('先选主模型');
    });
    expect(generateCalls(calls)).toHaveLength(0);
  });
});

describe('创作生图：状态机', () => {
  it('服务端说 running：刷新后按钮仍是"生成中"且禁用', async () => {
    installFetch({ drafts: () => [{ ...DRAFT, generation_state: 'running' }] });
    render(<WorldExtrasPanel />);
    const button = (await screen.findByTestId('creative-generate-d1')) as HTMLButtonElement;
    await waitFor(() => {
      expect(button.disabled).toBe(true);
    });
    expect(button.textContent).toBe('生成中');
  });

  it('uncertain：提示核对上游，且不放行再次生成', async () => {
    installFetch({ drafts: () => [{ ...DRAFT, generation_state: 'uncertain' }] });
    render(<WorldExtrasPanel />);
    const button = (await screen.findByTestId('creative-generate-d1')) as HTMLButtonElement;
    await waitFor(() => {
      expect(button.disabled).toBe(true);
    });
    expect(screen.getByText(/上游可能已经出图/)).toBeTruthy();
  });

  it('已有图片的草稿：无论状态如何都禁用', async () => {
    installFetch({
      drafts: () => [
        { ...DRAFT, generation_state: 'rejected', image_url: 'https://example.test/old.png' },
      ],
    });
    render(<WorldExtrasPanel />);
    const button = (await screen.findByTestId('creative-generate-d1')) as HTMLButtonElement;
    await waitFor(() => {
      expect(button.disabled).toBe(true);
    });
    expect(button.textContent).toBe('已生成');
  });

  it('409 之后不重发：只多一次 GET /v1/world/creative，按钮随后按服务端状态禁用', async () => {
    let draftsServed = 0;
    const calls = installFetch({
      drafts: () => {
        draftsServed += 1;
        // 第一次加载是 none；409 之后服务端已经认领，刷新看到 running。
        return [draftsServed === 1 ? DRAFT : { ...DRAFT, generation_state: 'running' }];
      },
      onGenerate: () =>
        errorResponse('conflict', 409, 'running'),
    });
    render(<WorldExtrasPanel />);
    await selectPrimary();
    fireEvent.click(await screen.findByTestId('creative-generate-d1'));

    await waitFor(() => {
      expect(generateCalls(calls)).toHaveLength(1);
      expect(calls.filter((call) => call.url === '/v1/world/creative' && call.method === 'GET'))
        .toHaveLength(2);
    });
    const button = screen.getByTestId('creative-generate-d1') as HTMLButtonElement;
    await waitFor(() => {
      expect(button.disabled).toBe(true);
    });
    expect(button.textContent).toBe('生成中');
    // 再点也不会再发请求（按钮已禁用）。
    fireEvent.click(button);
    expect(generateCalls(calls)).toHaveLength(1);
  });
});

describe('衣橱', () => {
  const EXISTING: WardrobeItem = {
    outfit_id: 'outfit-1',
    name: '亚麻外套',
    description_zh: '浅色亚麻外套',
    prompt_tags_en: 'linen coat',
    weather_suitability: ['sunny'],
    formality: 'casual',
  };

  function fillForm(name: string) {
    fireEvent.change(screen.getByLabelText('名称'), { target: { value: name } });
    fireEvent.change(screen.getByLabelText('中文描述'), { target: { value: '描述' } });
    fireEvent.change(screen.getByLabelText('英文生图标签'), { target: { value: 'prompt tags' } });
  }

  it('新增：PUT 到新生成的标识，天气多选与场合单选取值正确', async () => {
    const calls = installFetch({ wardrobe: () => [] });
    render(<Wardrobe />);
    await screen.findByTestId('wardrobe-form');

    fillForm('外套');
    fireEvent.click(screen.getByLabelText('晴天'));
    fireEvent.change(screen.getByLabelText('场合'), { target: { value: 'outing' } });
    fireEvent.click(screen.getByRole('button', { name: '新增穿搭' }));

    await waitFor(() => {
      const puts = calls.filter((call) => call.method === 'PUT');
      expect(puts).toHaveLength(1);
    });
    const put = calls.find((call) => call.method === 'PUT')!;
    expect(put.url).toMatch(/^\/v1\/world\/wardrobe\/outfit-\d+$/);
    expect(put.body).toEqual({
      name: '外套',
      description_zh: '描述',
      prompt_tags_en: 'prompt tags',
      weather_suitability: ['sunny'],
      formality: 'outing',
    });
  });

  it('必填缺失：不发请求并说明差哪一项', async () => {
    const calls = installFetch({ wardrobe: () => [] });
    render(<Wardrobe />);
    await screen.findByTestId('wardrobe-form');
    fireEvent.change(screen.getByLabelText('名称'), { target: { value: '只有名字' } });
    fireEvent.click(screen.getByRole('button', { name: '新增穿搭' }));

    await waitFor(() => {
      expect(screen.getByRole('alert').textContent).toContain('中文描述不能为空');
    });
    expect(calls.filter((call) => call.method === 'PUT')).toHaveLength(0);
  });

  it('编辑已有条目：走同一个标识覆盖，不新建第二条', async () => {
    const calls = installFetch({ wardrobe: () => [EXISTING] });
    render(<Wardrobe />);
    fireEvent.click(await screen.findByRole('button', { name: '编辑' }));
    expect((screen.getByLabelText('名称') as HTMLInputElement).value).toBe('亚麻外套');
    fireEvent.change(screen.getByLabelText('名称'), { target: { value: '亚麻外套（改）' } });
    fireEvent.click(screen.getByRole('button', { name: '保存修改' }));

    await waitFor(() => {
      const puts = calls.filter((call) => call.method === 'PUT');
      expect(puts).toHaveLength(1);
    });
    const put = calls.find((call) => call.method === 'PUT')!;
    expect(put.url).toBe('/v1/world/wardrobe/outfit-1');
    expect((put.body as { name: string }).name).toBe('亚麻外套（改）');
  });

  it('删除：DELETE 到条目路径，列表里消失', async () => {
    const calls = installFetch({ wardrobe: () => [EXISTING] });
    render(<Wardrobe />);
    fireEvent.click(await screen.findByRole('button', { name: '删除' }));

    await waitFor(() => {
      expect(calls.filter((call) => call.method === 'DELETE')).toHaveLength(1);
    });
    expect(calls.find((call) => call.method === 'DELETE')?.url).toBe('/v1/world/wardrobe/outfit-1');
    await waitFor(() => {
      expect(screen.queryByText('亚麻外套')).toBeNull();
    });
  });

  it('修改后刷新：服务端返回的是最新值，列表以它为准', async () => {
    let served: WardrobeItem[] = [EXISTING];
    const calls = installFetch({
      wardrobe: () => served,
      onWardrobePut: (outfitId, body) => {
        served = [{ ...body, outfit_id: outfitId }];
        return served[0]!;
      },
    });
    render(<Wardrobe />);
    fireEvent.click(await screen.findByRole('button', { name: '编辑' }));
    fireEvent.change(screen.getByLabelText('名称'), { target: { value: '改过的外套' } });
    fireEvent.click(screen.getByRole('button', { name: '保存修改' }));
    await waitFor(() => {
      expect(screen.getByText('改过的外套')).toBeTruthy();
    });

    fireEvent.click(screen.getByRole('button', { name: '刷新衣柜' }));

    await waitFor(() => {
      expect(calls.filter((call) => call.url === '/v1/world/wardrobe')).toHaveLength(2);
    });
    expect(screen.getByText('改过的外套')).toBeTruthy();
    expect(screen.getAllByText('改过的外套')).toHaveLength(1);
  });
});

it('角色出镜只提交本次勾选的项并绑定当前外观', async () => {
  const calls = installFetch({ portrait: true, onGenerate: () => jsonResponse({ draft: DRAFT }) });
  render(<WorldExtrasPanel practiceOwner />);
  await selectPrimary();
  fireEvent.click(await screen.findByLabelText('参考图'));
  fireEvent.click(screen.getByLabelText('今日穿搭 · 外套'));
  expect(generateCalls(calls)).toHaveLength(0);
  fireEvent.click(screen.getByTestId('creative-generate-d1'));
  await waitFor(() => expect(generateCalls(calls)).toHaveLength(1));
  expect(generateCalls(calls)[0]?.body).toEqual({
    targets: [{ provider_id: 'studio', model_id: 'image-model' }],
    appearance: { signature: 'current', config_revision: 3, use_reference: true, use_outfit: true },
  });
});

it('生图已被明确拒绝时不会再报告等待上游返回', async () => {
  installFetch({ onGenerate: () => jsonResponse({
    draft: { ...DRAFT, generation_state: 'rejected', generation_error: 'http_400' },
  }) });
  render(<WorldExtrasPanel practiceOwner />);
  await selectPrimary();
  fireEvent.click(screen.getByTestId('creative-generate-d1'));
  await screen.findByText(/生成被拒绝/);
  expect(screen.queryByText(/结果未就绪/)).toBeNull();
});
