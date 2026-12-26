// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import { SavedResults } from './components/SavedResults';
import { privateSourcesChanged } from './privateWorks';

const edition = {
  id:'poem', revision:1, ref:6, title:'要不要看看？', at:new Date().toISOString(),
  invitation:8, grant:'invitation', message_id:'original',
  expires_at:new Date(Date.now() + 86_400_000).toISOString(),
};
const original = '🌙月亮在树上，月亮在楼顶。';
const root = '/v1/sessions/first/saved-results/poem/1/6';
const api = root + '/trial?grant=invitation';
const one = {id:'older', at:edition.at, quote:'月亮', comment:'第二个改成星星好吗？', expected:'a'.repeat(64)};
const two = {id:'later', at:edition.at, comment:'我还想看看倒影。', expected:'b'.repeat(64)};
const options = {model:'本地 / 创作', choices:[two, one]};
const done = {trial:{
  id:'trial/a', reply:one, state:'revise', created_at:edition.at, expires_at:edition.expires_at,
  note:'这回想把月亮留在树上。', changes:[[7, 9, '星星']],
}};

afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

function button(name: string) {
  return screen.getByRole('button',{name});
}

async function open(read: (path: string, data: RequestInit) => Response | Promise<Response>) {
  HTMLDialogElement.prototype.showModal = function () { this.open = true; };
  HTMLDialogElement.prototype.close = function () { this.open = false; };
  vi.stubGlobal('BroadcastChannel', undefined);
  const fetch = vi.fn((path: string, data: RequestInit = {}) => {
    if (path === root + '?grant=invitation') return Response.json({body:original, bookmark:[0, 3]});
    if (path.endsWith('?invitations_only=true')) return Response.json([edition]);
    return read(path, data);
  });
  vi.stubGlobal('fetch',fetch);
  render(<SavedResults session="first" direct={edition} onReply={vi.fn()}/>);
  fireEvent.click(button('读这一稿'));
  const entrance = await screen.findByRole('button',{name:'试改这一稿'});
  expect(fetch).toHaveBeenCalledTimes(1);
  fireEvent.click(entrance);
  return fetch;
}

it('selects exactly one response, compares Unicode changes and removes just the trial', async () => {
  const writes: [string, string, unknown][] = [];
  let result = false;
  await open((path,data) => {
    if (data.method) {
      writes.push([path,data.method,data.body && JSON.parse(String(data.body))]);
      result = data.method === 'POST';
      return Response.json({ok:true});
    }
    expect(path).toBe(api);
    expect(data.cache).toBe('no-store');
    return Response.json(result ? done : options);
  });
  const radio = await screen.findByRole('radio',{name:/第二个改成星星/});
  expect((button('只允许这一次') as HTMLButtonElement).disabled).toBe(true);
  expect((radio as HTMLInputElement).checked).toBe(false);
  fireEvent.click(radio);
  expect(writes).toEqual([]);
  fireEvent.click(button('只允许这一次'));
  await screen.findByText('她试写了另一版');
  await waitFor(() => expect(Array.from(document.querySelectorAll('article pre')).map(node => node.textContent))
    .toEqual([original, '🌙月亮在树上，星星在楼顶。']));
  expect(writes).toEqual([[api,'POST',{
    confirm:'one_trial_of_this_edition', reply_id:one.id, expected:one.expected,
  }]]);
  expect(screen.queryByText(two.comment)).toBeNull();
  fireEvent.click(button('撤销这次试改'));
  expect(writes).toHaveLength(1);
  fireEvent.click(button('确认撤销试改'));
  await screen.findByText(two.comment);
  expect(writes[1]).toEqual([root + '/trial/trial%2Fa?grant=invitation','DELETE',undefined]);
  expect(document.querySelector('article pre')).toBeNull();
  fireEvent.click(button('返回定稿'));
  expect(document.querySelector('pre')?.textContent).toBe(original);
  expect(button('回到书签')).toBeTruthy();
});

it('shows the new choice without carrying permission over from another device', async () => {
  let stale = false;
  await open((_,data) => {
    if (data.method) {
      stale = true;
      return Response.json({error:{message:'过期',code:'conflict'}},{status:409});
    }
    return Response.json(stale ? {...options, choices:[{...two, expected:'c'.repeat(64)}]} : options);
  });
  fireEvent.click(await screen.findByRole('radio',{name:/第二个改成星星/}));
  fireEvent.click(button('只允许这一次'));
  expect(await screen.findByRole('alert')).toBeTruthy();
  expect(screen.queryByText(one.comment)).toBeNull();
  expect((screen.getByRole('radio') as HTMLInputElement).checked).toBe(false);
  expect((button('只允许这一次') as HTMLButtonElement).disabled).toBe(true);
});

it('does not show a previous decision after the permission is withdrawn during a check', async () => {
  let missing = false;
  await open(() => missing ? Response.json({error:{message:'不可用',code:'not_found'}},{status:404})
    : Response.json(done));
  await screen.findByText(done.trial.note);
  missing = true;
  act(() => privateSourcesChanged('access'));
  expect(screen.queryByText(done.trial.note)).toBeNull();
  expect(await screen.findByRole('alert')).toBeTruthy();
  expect(document.querySelector('pre')).toBeNull();
});

it('does not reuse a late response when returning to the original or leaving the chat', async () => {
  let resolve!: (response: Response) => void;
  await open(() => new Promise<Response>(done => {resolve = done;}));
  fireEvent.click(button('返回定稿'));
  await act(async () => resolve(Response.json(done)));
  expect(screen.queryByText(done.trial.note)).toBeNull();
  expect(document.querySelector('pre')?.textContent).toBe(original);
});

it('shows a failed update separately and lets the owner recheck before acting again', async () => {
  let lost = false;
  const fetch = await open((_,data) => {
    if (data.method) {
      lost = true;
      throw new Error('network lost');
    }
    return Response.json(lost ? done : options);
  });
  fireEvent.click(await screen.findByRole('radio',{name:/第二个改成星星/}));
  fireEvent.click(button('只允许这一次'));
  expect((await screen.findByRole('alert')).textContent).toContain('未能确认操作结果');
  fireEvent.click(button('刷新'));
  expect(await screen.findByText(done.trial.note)).toBeTruthy();
  expect(fetch.mock.calls.filter(([,data]) => data?.method === 'POST')).toHaveLength(1);
});

it.each([
  ['skip','她决定先放下'], ['keep','她想保留原来的写法'], ['failed','没有收到完整决定，这次不会自动重试'],
  ['changed','回复或许可有变，这次试改已失效'], ['interrupted','试改中断，未能确认结果'],
])('does not invent a revision for %s', async (state, label) => {
  await open(() => Response.json({trial:{...done.trial,state,changes:[],note:null}}));
  expect(await screen.findByText(label)).toBeTruthy();
  expect(document.querySelector('article')).toBeNull();
  expect(button('撤销这次试改')).toBeTruthy();
});
