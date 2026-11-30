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
    expect(select.disabled).toBe(true);
    expect(box.getByText('未启用（03:00 UTC 不会自动备份）')).toBeTruthy();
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
      expect(box.getByText('每天 03:00 UTC 自动备份一次')).toBeTruthy();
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
        expect(box.getByText(`每天 ${String(hour).padStart(2, '0')}:00 UTC 自动备份一次`)).toBeTruthy();
      });
    }
  });

  it('关着的时候时间下拉是禁用的：关掉的日程没有"几点"可言', async () => {
    installFetch({ status: () => status({ schedule: { enabled: false, hour_utc: 3 } }) });
    render(<BackupRestorePage onBack={() => {}} />);
    const box = await scheduleSection();
    expect(((await box.findByLabelText('时间')) as HTMLSelectElement).disabled).toBe(true);
  });

  it('宿主不可用：开关禁用，并说明原因（后端保存会 503）', async () => {
    installFetch({ status: () => status({ available: false }) });
    render(<BackupRestorePage onBack={() => {}} />);
    const box = await scheduleSection();
    const toggle = (await box.findByLabelText('每天自动备份')) as HTMLInputElement;
    await waitFor(() => {
      expect(toggle.disabled).toBe(true);
    });
    expect(screen.getAllByText('宿主备份程序未运行').length).toBeGreaterThan(0);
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
    expect(box.getByText('未启用（03:00 UTC 不会自动备份）')).toBeTruthy();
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
