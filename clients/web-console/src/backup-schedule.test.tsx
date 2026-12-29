// @vitest-environment jsdom
/**
 * 备份日程的界面行为：开关与整点保存、宿主不可用、禁用时不产生定时任务。
 *
 * `available` 的语义抄自 `src/ling/backup_restore.py::worker_available`
 * （worker.json 15 秒内的心跳）；保存日程要写宿主文件，所以它不可用时
 * 后端 `PUT /v1/backup-restore/schedule` 直接 503。
 */
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { BackupRestorePage } from './components/BackupRestorePage';
import type { BackupStatus } from './api';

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

interface Routes {
  status?: () => BackupStatus;
  onSave?: (body: unknown) => Response;
}
interface Call {
  url: string;
  method: string;
  body: unknown;
}

function status(overrides: Partial<BackupStatus> = {}): BackupStatus {
  return { available: true, archives: [], jobs: [], schedule: { enabled: false, hour_utc: 3 }, ...overrides };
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
    if (url === '/v1/backup-restore/status') {
      return jsonResponse(routes.status ? routes.status() : status());
    }
    if (url === '/v1/backup-restore/schedule' && method === 'PUT') {
      return routes.onSave
        ? routes.onSave(body)
        : jsonResponse({ schedule: body });
    }
    return jsonResponse({ error: { code: 'not_found', message: 'unexpected' } }, 404);
  });
  vi.stubGlobal('fetch', fetchMock);
  return calls;
}

function scheduleSaves(calls: Call[]): Call[] {
  return calls.filter((call) => call.url === '/v1/backup-restore/schedule' && call.method === 'PUT');
}

async function scheduleSection() {
  return within(await screen.findByRole('region', { name: '每日备份' }));
}

describe('每日备份日程', () => {
  it('默认关闭、03:00 UTC；界面照抄服务端给的现状', async () => {
    installFetch({ status: () => status() });
    render(<BackupRestorePage onBack={() => {}} />);
    const box = await scheduleSection();
    const toggle = (await box.findByLabelText('每天自动备份')) as HTMLInputElement;
    expect(toggle.checked).toBe(false);
    const select = box.getByLabelText('时间') as HTMLSelectElement;
    expect(select.value).toBe('3');
    expect(select.disabled).toBe(false);
    expect(box.getByText('自动备份已关闭。可以先选时间，更改后立即保存。')).toBeTruthy();
  });

  it('停用状态下打开开关：只发 {enabled:true, hour_utc:<当前值>}', async () => {
    const calls = installFetch({ status: () => status() });
    render(<BackupRestorePage onBack={() => {}} />);
    const box = await scheduleSection();
    fireEvent.click(await box.findByLabelText('每天自动备份'));

    await waitFor(() => {
      expect(scheduleSaves(calls)).toHaveLength(1);
    });
    expect(scheduleSaves(calls)[0]?.body).toEqual({ enabled: true, hour_utc: 3 });
    await waitFor(() => {
      expect(box.getByText('按 UTC 时间运行。更改后立即保存。')).toBeTruthy();
    });
  });

  it('00:00 与 23:00 UTC 都能原样持久化（边界值不是"非法值"）', async () => {
    for (const hour of [0, 23]) {
      cleanup();
      vi.unstubAllGlobals();
      const saved: BackupStatus = status({ schedule: { enabled: true, hour_utc: 3 } });
      const calls = installFetch({
        status: () => saved,
        onSave: (body) => {
          Object.assign(saved, { schedule: body });
          return jsonResponse({ schedule: body });
        },
      });
      render(<BackupRestorePage onBack={() => {}} />);
      const box = await scheduleSection();
      const select = (await box.findByLabelText('时间')) as HTMLSelectElement;
      fireEvent.change(select, { target: { value: String(hour) } });

      await waitFor(() => {
        expect(scheduleSaves(calls).length).toBeGreaterThan(0);
      });
      expect(scheduleSaves(calls).at(-1)?.body).toEqual({ enabled: true, hour_utc: hour });
      await waitFor(() => {
        expect((box.getByLabelText('时间') as HTMLSelectElement).value).toBe(String(hour));
      });
    }
  });

  it('关闭时先选整点，启用时直接采用新时间', async () => {
    const calls = installFetch({});
    render(<BackupRestorePage onBack={() => {}} />);
    const box = await scheduleSection();
    fireEvent.change(await box.findByLabelText('时间'), { target: { value: '9' } });
    await box.findByText(/已保存：未启用（09:00 UTC/);
    fireEvent.click(box.getByLabelText('每天自动备份'));
    await box.findByText(/已保存：每天 09:00 UTC/);
    expect(scheduleSaves(calls).map(({ body }) => body)).toEqual([
      { enabled: false, hour_utc: 9 }, { enabled: true, hour_utc: 9 },
    ]);
  });

  it('晚到的轮询更新任务进度，改时间时保留已保存的关闭状态', async () => {
    const writes: unknown[] = [];
    let release!: () => void;
    const delayed = new Promise<void>((resolve) => { release = resolve; });
    let reads = 0;
    vi.stubGlobal('fetch', vi.fn(async (_input: RequestInfo | URL, init?: RequestInit) => {
      if (init?.method === 'PUT') {
        const schedule = JSON.parse(String(init.body));
        writes.push(schedule);
        return jsonResponse({ schedule });
      }
      const first = ++reads === 1;
      if (!first) await delayed;
      return jsonResponse({
        ...status({ schedule: { enabled: true, hour_utc: 3 } }),
        jobs: [{ id: 'create', action: 'create', status: first ? 'running' : 'succeeded' }],
      });
    }));
    render(<BackupRestorePage onBack={() => {}} />);
    const box = await scheduleSection();
    await waitFor(() => expect(reads).toBe(2), { timeout: 4000 });
    const toggle = box.getByLabelText('每天自动备份') as HTMLInputElement;
    fireEvent.click(toggle);
    await box.findByText(/已保存：未启用/);
    release();
    await screen.findByText(/备份 · 完成/);
    expect(toggle.checked).toBe(false);
    fireEvent.change(box.getByLabelText('时间'), { target: { value: '7' } });
    await box.findByText(/已保存：未启用（07:00 UTC/);
    expect(writes).toEqual([
      { enabled: false, hour_utc: 3 }, { enabled: false, hour_utc: 7 },
    ]);
  });

  it('宿主不可用时隐藏写入控件并说明原因', async () => {
    installFetch({ status: () => status({ available: false }) });
    render(<BackupRestorePage onBack={() => {}} />);
    const box = await scheduleSection();
    await screen.findByText(/备份服务暂时不可用/);
    expect(box.queryByLabelText('每天自动备份')).toBeNull();
    expect(box.queryByLabelText('时间')).toBeNull();
    expect(screen.queryByText('创建完整备份')).toBeNull();
  });

  it('保存失败（503）：显示原因，不改显示值', async () => {
    const calls = installFetch({
      status: () => status(),
      onSave: () =>
        jsonResponse(
          {
            schema_version: 'v1',
            // 后端的真实码：`_require_worker` 抛 unsupported_capability + 503。
            error: { code: 'unsupported_capability', message: '宿主备份程序未运行', retriable: false },
          },
          503,
        ),
    });
    render(<BackupRestorePage onBack={() => {}} />);
    const box = await scheduleSection();
    fireEvent.click(await box.findByLabelText('每天自动备份'));

    await waitFor(() => {
      expect(scheduleSaves(calls)).toHaveLength(1);
    });
    const alerts = await box.findAllByRole('alert');
    expect(alerts.some((node) => (node.textContent ?? '').includes('宿主'))).toBe(true);
    expect(box.getByText('自动备份已关闭。可以先选时间，更改后立即保存。')).toBeTruthy();
  });

  it('已经有 scheduled-* 任务时，页面照常展示最近一条，且不会因为渲染去写日程', async () => {
    const calls = installFetch({
      status: () =>
        status({
          jobs: [
            { id: 'scheduled-2026-11-30', action: 'create', status: 'succeeded' },
            { id: 'abc-123', action: 'create', status: 'succeeded' },
          ],
        }),
    });
    render(<BackupRestorePage onBack={() => {}} />);
    await waitFor(() => {
      expect(calls.filter((call) => call.url === '/v1/backup-restore/status').length)
        .toBeGreaterThanOrEqual(1);
    });
    // 只读刷新：轮询会重复 GET /status，但绝不 PUT 日程。
    expect(scheduleSaves(calls)).toHaveLength(0);
  });
});


describe('恢复前核对数据截止时间与验证记录', () => {
  const archive = {
    name: 'demo.ling-backup', version: '0.6.0', commit: 'a'.repeat(40), migration: '0186',
    bytes: 2000, created_at: '2026-01-01T00:10:00Z',
  };
  it('执行器回执丢失时按待核对显示', async () => {
    installFetch({ status: () => status({
      jobs: [{ id: 'check', action: 'create', status: 'unknown', error: '请核对备份文件' }],
    }) });
    render(<BackupRestorePage onBack={() => {}} />);
    expect(await screen.findByText(/备份 · 结果待核对 · 请核对备份文件/)).toBeTruthy();
  });

  it('旧整包只知道打包时间', async () => {
    installFetch({ status: () => status({ archives: [archive] }) });
    render(<BackupRestorePage onBack={() => {}} />);
    fireEvent.click(await screen.findByRole('button', {name: '恢复'}));
    const box = within(await screen.findByRole('region', {name: '确认恢复'}));
    expect(box.getByText(/没有精确的数据截止时间/)).toBeTruthy();
    expect(box.getByText(/本机暂无恢复验证记录/)).toBeTruthy();
    expect(box.queryByText(/数据截止于/)).toBeNull();
  });

  it('新整包按停止写入时间告知缺口，提交时绑定包和请求编号', async () => {
    const entry = {...archive, archive_id: 'c'.repeat(64), data_cutoff_at: '2026-01-01T00:00:00Z',
      source: 'git' as const, verified_at: '2026-01-01T00:18:00Z'};
    const calls = installFetch({status: () => status({protocol: 2, archives: [entry]})});
    render(<BackupRestorePage onBack={() => {}} />);
    fireEvent.click(await screen.findByRole('button', {name: '恢复'}));
    const box = within(await screen.findByRole('region', {name: '确认恢复'}));
    expect(box.getByText(/恢复并启动成功/)).toBeTruthy();
    expect(box.getByText(/数据截止于/).textContent).toContain(
      new Date(entry.data_cutoff_at).toLocaleString('zh-CN', {hour12: false}));
    fireEvent.click(box.getByRole('button', {name: '确认恢复'}));
    const jobs = () => calls.filter(call => call.url.endsWith('/jobs'));
    await waitFor(() => expect(jobs()).toHaveLength(1));
    expect(jobs()[0]?.body).toMatchObject({action: 'restore', name: entry.name,
      archive_id: entry.archive_id, request_id: expect.stringMatching(/^[a-f0-9]{32}$/)});
    // The mock loses the queue receipt. Explicit retry must keep the same ID.
    await screen.findByRole('alert');
    fireEvent.click(box.getByRole('button', {name: '确认恢复'}));
    await waitFor(() => expect(jobs()).toHaveLength(2));
    expect(jobs()[1]?.body).toEqual(jobs()[0]?.body);
  });
});
