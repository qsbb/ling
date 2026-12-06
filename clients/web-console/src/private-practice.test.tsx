// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { PrivatePracticeDisclosure, PrivatePracticePanel } from './components/PrivatePracticePanel';
import { practiceLocalMinute, validatePracticeWindow, type PracticeRecord } from './privatePractice';

const DIGEST = 'd'.repeat(64);
const RECEIPT = 'b'.repeat(64);
const Id = '38f08da6-ea85-42a0-8a46-6899d5414fd8';
const initial: PracticeRecord = {
  id: Id, state: 'proposed', title: '做一个构图练习', timezone: 'Asia/Shanghai',
  begins_at: '2026-12-04T19:30:00+08:00', ends_at: '2026-12-04T20:00:00+08:00',
  scheduled_at: '2026-12-04T19:40:00+08:00', granted_at: null, finished_at: null,
  source_labels_and_hashes: [{ id: 'S1', label: '公开例子', sha256: DIGEST }],
  proposal_sha256: DIGEST, artifact_text: null, artifact_sha256: null, error_code: null,
};

function respond(value: unknown, status = 200) {
  return new Response(JSON.stringify(value), { status, headers: { 'content-type': 'application/json' } });
}

function fixture(first: PracticeRecord[] = []) {
  const history: { path: string; method: string; body: unknown }[] = [];
  let rows = first;
  let failNextPost = false;
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const path = String(input);
    const method = init?.method ?? 'GET';
    const body = typeof init?.body === 'string' ? JSON.parse(init.body) : null;
    history.push({ path, method, body });
    if (method === 'GET') {
      expect(init?.cache).toBe('no-store');
      return respond(rows);
    }
    if (failNextPost) {
      failNextPost = false;
      throw new Error('network down');
    }
    if (path === '/v1/private-practice') {
      rows = [{ ...initial, state: 'proposing', scheduled_at: null, proposal_sha256: null }];
      return respond(rows[0], 201);
    }
    if (path.endsWith('/approve')) {
      rows = [{ ...initial, state: 'scheduled', granted_at: '2026-12-04T10:00:00Z' }];
      return respond(rows[0]);
    }
    if (path.endsWith('/revoke')) {
      rows = [{ ...initial, state: 'cancelled', proposal_sha256: null, error_code: 'owner_revoked' }];
      return respond(rows[0]);
    }
    throw new Error(`Unexpected fetch: ${path}`);
  }));
  return {
    history, setRows: (value: PracticeRecord[]) => { rows = value; },
    failNextPost: () => { failNextPost = true; },
  };
}

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

function fill(begin = '2026-12-04T19:30', end = '2026-12-04T20:00', zone = 'Asia/Shanghai') {
  fireEvent.change(screen.getByLabelText('练习目标'), { target: { value: '做一个构图练习' } });
  fireEvent.change(screen.getByLabelText('当地时区'), { target: { value: zone } });
  fireEvent.change(screen.getByLabelText('最早开始'), { target: { value: begin } });
  fireEvent.change(screen.getByLabelText('最晚结束'), { target: { value: end } });
  fireEvent.change(screen.getByLabelText('材料 1 名称'), { target: { value: '公开例子' } });
  fireEvent.change(screen.getByLabelText('材料 1 公开摘录'), { target: { value: '先用两种颜色练习。' } });
}

describe('private practice browser times', () => {
  it('resolves local DST offsets by date and encodes half-hour offsets', () => {
    expect(practiceLocalMinute('2026-07-01T19:30', 'America/New_York').iso).toBe('2026-07-01T19:30:00-04:00');
    expect(practiceLocalMinute('2026-12-04T19:30', 'America/New_York').iso).toBe('2026-12-04T19:30:00-05:00');
    expect(practiceLocalMinute('2026-12-04T00:15', 'Asia/Kathmandu').iso).toBe('2026-12-04T00:15:00+05:45');
  });

  it('rejects nonexistent, ambiguous, invalid/reversed and too-long local times', () => {
    expect(() => practiceLocalMinute('2027-03-14T02:30', 'America/New_York')).toThrow('不存在');
    expect(() => practiceLocalMinute('2027-11-07T01:30', 'America/New_York')).toThrow('重复出现');
    expect(() => practiceLocalMinute('2026-02-30T01:30', 'Asia/Shanghai')).toThrow('无效');
    expect(() => practiceLocalMinute('2026-12-01T01:30', 'Wrong/Zone')).toThrow('时区无效');
    expect(() => validatePracticeWindow('2026-12-04T00:30', '2026-12-04T09:00', 'Asia/Shanghai', 0)).toThrow('8 小时');
    expect(() => validatePracticeWindow('2026-12-04T00:30', '2026-12-04T00:25', 'Asia/Shanghai', 0)).toThrow('5 分钟');
  });
});

it('does not fetch while the disclosure is closed or queue anything automatically', async () => {
  const f = fixture();
  const { container } = render(<PrivatePracticeDisclosure />);
  expect(f.history).toEqual([]);
  const details = container.querySelector('details')!;
  details.open = true;
  fireEvent(details, new Event('toggle'));
  await screen.findByLabelText('练习目标');
  expect(f.history).toEqual([{ path: '/v1/private-practice', method: 'GET', body: null }]);
});

it('proposes with correct explicit offset/materials, then separately grants exact digest, then displays only verified receipt', async () => {
  vi.spyOn(Date, 'now').mockReturnValue(Date.parse('2026-12-03T11:00:00Z'));
  const f = fixture();
  render(<PrivatePracticePanel />);
  await screen.findByLabelText('练习目标');
  fill();
  fireEvent.click(screen.getByRole('button', { name: '加一份材料' }));
  fireEvent.change(screen.getByLabelText('材料 2 名称'), { target: { value: '第二份' } });
  fireEvent.change(screen.getByLabelText('材料 2 公开摘录'), { target: { value: '另一例子。' } });
  fireEvent.click(screen.getByRole('button', { name: '请她提议时间' }));
  await screen.findByText('正在选时间');
  const writes = () => f.history.filter((x) => x.method === 'POST');
  expect(writes()).toHaveLength(1);
  expect(writes()[0]?.body).toEqual({
    request_id: expect.stringMatching(/^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/),
    title: initial.title, timezone: initial.timezone, begins_at: initial.begins_at, ends_at: initial.ends_at,
    sources: [
      { label: '公开例子', excerpt: '先用两种颜色练习。' }, { label: '第二份', excerpt: '另一例子。' },
    ],
  });
  expect(screen.queryByLabelText('练习目标')).toBeNull();

  f.setRows([initial]);
  fireEvent.click(screen.getByRole('button', { name: '刷新练习' }));
  await screen.findByText('2026-12-04 19:40+08:00');
  let accept = screen.getByRole('button', { name: '批准这项练习' });
  expect((accept as HTMLButtonElement).disabled).toBe(true);
  fireEvent.click(accept);
  expect(writes()).toHaveLength(1);
  fireEvent.click(screen.getByRole('checkbox', { name: /批准模型/ }));
  // A newer proposal hash invalidates the checkbox for the old proposal.
  f.setRows([{ ...initial, proposal_sha256: RECEIPT }]);
  fireEvent.click(screen.getByRole('button', { name: '刷新练习' }));
  await waitFor(() => expect((screen.getByRole('checkbox') as HTMLInputElement).checked).toBe(false));
  accept = screen.getByRole('button', { name: '批准这项练习' });
  expect((accept as HTMLButtonElement).disabled).toBe(true);
  fireEvent.click(screen.getByRole('checkbox'));
  expect((accept as HTMLButtonElement).disabled).toBe(false);
  fireEvent.click(accept);
  await screen.findByText('已批准，等到选定时间');
  expect(writes()[1]).toEqual({
    path: `/v1/private-practice/${Id}/approve`, method: 'POST',
    body: { proposal_sha256: RECEIPT, allow_model_to_read_supplied_public_excerpts: true },
  });

  f.setRows([{ ...initial, state: 'verified', artifact_text: '<b>练习文本</b>', artifact_sha256: RECEIPT }]);
  fireEvent.click(screen.getByRole('button', { name: '刷新练习' }));
  const artifact = await screen.findByLabelText('私下练习笔记');
  expect(artifact.textContent).toBe('<b>练习文本</b>');
  expect(artifact.querySelector('b')).toBeNull();
  expect(screen.queryByRole('button', { name: '撤销这项练习' })).toBeNull();
  expect(writes()).toHaveLength(2);
});

it('can revoke a running task without approving or exposing an unverified note', async () => {
  const f = fixture([{ ...initial, state: 'running', artifact_text: '没有回执的猜想' }]);
  render(<PrivatePracticePanel />);
  expect(screen.queryByText('没有回执的猜想')).toBeNull();
  fireEvent.click(await screen.findByRole('button', { name: '撤销这项练习' }));
  await screen.findByText('已撤销');
  expect(f.history.filter((x) => x.method === 'POST')).toEqual([
    { path: `/v1/private-practice/${Id}/revoke`, method: 'POST', body: null },
  ]);
});

it('invalid time makes no POST, and transport retry uses the same request ID', async () => {
  vi.spyOn(Date, 'now').mockReturnValue(Date.parse('2026-12-03T11:00:00Z'));
  const f = fixture();
  render(<PrivatePracticePanel />);
  await screen.findByLabelText('练习目标');
  fill('2026-12-04T19:30', '2026-12-04T19:32');
  fireEvent.click(screen.getByRole('button', { name: '请她提议时间' }));
  expect(await screen.findByRole('alert')).toBeTruthy();
  expect(f.history.filter((x) => x.method === 'POST')).toHaveLength(0);
  fill();
  f.failNextPost();
  fireEvent.click(screen.getByRole('button', { name: '请她提议时间' }));
  await screen.findByText(/无法连接服务端/);
  fireEvent.click(screen.getByRole('button', { name: '请她提议时间' }));
  await screen.findByText('正在选时间');
  const result = f.history.filter((x) => x.method === 'POST');
  expect(result).toHaveLength(2);
  expect(result[0]?.body).toEqual(result[1]?.body);
});

it('polls only active tasks and stops when a receipt is verified', async () => {
  const f = fixture([{ ...initial, state: 'scheduled' }]);
  vi.spyOn(document, 'hidden', 'get').mockReturnValue(false);
  vi.useFakeTimers();
  render(<PrivatePracticePanel />);
  await act(async () => { await vi.advanceTimersByTimeAsync(0); });
  expect(screen.getByText('已批准，等到选定时间')).toBeTruthy();
  expect(f.history).toHaveLength(1);
  f.setRows([{ ...initial, state: 'verified', artifact_text: '已保存', artifact_sha256: RECEIPT }]);
  await act(async () => { await vi.advanceTimersByTimeAsync(8000); });
  expect(screen.getByLabelText('私下练习笔记').textContent).toBe('已保存');
  await act(async () => { await vi.advanceTimersByTimeAsync(24000); });
  expect(f.history.map((entry) => entry.method)).toEqual(['GET', 'GET']);
});
