// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import { SavedResults, useInvitations } from './components/SavedResults';
import { PrivateDrafts } from './components/PrivateDrafts';
import { WorkPanel } from './components/WorkPanel';
import { privateSourcesChanged } from './privateWorks';
import type { UiMessage } from './useChat';

afterEach(() => { cleanup(); vi.useRealTimers(); vi.unstubAllGlobals(); });
it('opens the version named in this chat only on request and closes it on session changes', async () => {
  HTMLDialogElement.prototype.showModal = vi.fn();
  const fetch = vi.fn().mockResolvedValueOnce(Response.json([
    { id: 'w', ref: 8, revision: 3, title: '我的小稿', at: '2026-01-01T12:00:00Z' },
  ])).mockResolvedValueOnce(Response.json({ body: '仅此一份' }));
  vi.stubGlobal('fetch', fetch);
  const { rerender } = render(<SavedResults key="a" session="a" />);
  expect(fetch).not.toHaveBeenCalled();
  fireEvent.click(screen.getByText('取阅作品'));
  fireEvent.click(await screen.findByText('我的小稿'));
  expect(await screen.findByText('仅此一份')).toBeTruthy();
  expect(fetch.mock.calls.map(([url]) => url)).toEqual(['/v1/sessions/a/saved-results','/v1/sessions/a/saved-results/w/3/8']);
  rerender(<SavedResults key="b" session="b" />);
  expect(screen.queryByText('仅此一份')).toBeNull();
});

const invitation = {
  id: 'story', revision: 1, ref: 3, invitation: 5, grant: 'opp_current', message_id: 'message-7',
  title: '想听听你对结尾的看法。', at: new Date().toISOString(),
  expires_at: new Date(Date.now() + 86_400_000).toISOString(),
};

function prepare(fetch: ReturnType<typeof vi.fn>) {
  HTMLDialogElement.prototype.showModal = function () { this.open = true; };
  HTMLDialogElement.prototype.close = function () { this.open = false; };
  vi.stubGlobal('fetch', fetch);
  vi.stubGlobal('BroadcastChannel', undefined);
}

async function openInvitation(fetch: ReturnType<typeof vi.fn>, onReply = vi.fn(), onJumpToMessage = vi.fn()) {
  prepare(fetch);
  render(<SavedResults session="this" onReply={onReply} onJumpToMessage={onJumpToMessage} />);
  fireEvent.click(screen.getByText('取阅作品'));
  fireEvent.click(await screen.findByText(invitation.title));
}

it('replies to the invitation message without inserting the manuscript into chat', async () => {
  const onReply = vi.fn();
  const fetch = vi.fn().mockResolvedValueOnce(Response.json([invitation]))
    .mockResolvedValueOnce(Response.json({ body: '未公开的结尾。' }));
  await openInvitation(fetch, onReply);
  expect(await screen.findByText('未公开的结尾。')).toBeTruthy();
  expect(fetch.mock.calls[1]).toEqual(['/v1/sessions/this/saved-results/story/1/3?grant=opp_current',
    expect.objectContaining({cache: 'no-store'})]);
  fireEvent.click(screen.getByText('回复这次邀请'));
  expect(onReply.mock.calls).toEqual([['message-7', invitation.title]]);
  expect(screen.queryByRole('dialog')).toBeNull();
  expect(fetch).toHaveBeenCalledTimes(2);
});

function highlight(node: Node, start: number, end: number) {
  const range = document.createRange();
  range.setStart(node, start);
  range.setEnd(node, end);
  const selection = window.getSelection()!;
  selection.removeAllRanges();
  selection.addRange(range);
  fireEvent(document, new Event('selectionchange'));
}

const body = '开场。一颗星\n在屋顶。结尾。';

it('finds my last quoted lines across devices without selecting or sending them', async () => {
  const onReply = vi.fn();
  const text = '🫧' + body;
  const fetch = vi.fn().mockResolvedValueOnce(Response.json([invitation]))
    .mockResolvedValueOnce(Response.json({body:text, last_quote:[4, 11]}))
    .mockResolvedValueOnce(Response.json([invitation]));
  await openInvitation(fetch, onReply);
  const locate = await screen.findByRole('button', {name:'定位上次引用'});
  const marked = screen.getByRole('dialog').querySelector('mark')!;
  const pre = marked.closest('pre')!;
  expect(pre.textContent).toBe(text);
  expect(marked.textContent).toBe('一颗星\n在屋顶');
  marked.scrollIntoView = vi.fn();
  fireEvent.click(locate);
  expect(marked.scrollIntoView).toHaveBeenCalledWith(expect.objectContaining({block:'center'}));
  expect(screen.queryByText('回看那条消息')).toBeNull();
  expect(onReply).not.toHaveBeenCalled();
  expect(screen.queryByText('带上选段回复')).toBeNull();
  expect(fetch).toHaveBeenCalledTimes(2);
  const range = document.createRange();
  range.setStart(pre.firstChild!, 2);
  range.setEnd(marked.firstChild!, 3);
  window.getSelection()!.removeAllRanges();
  window.getSelection()!.addRange(range);
  fireEvent(document, new Event('selectionchange'));
  fireEvent.click(screen.getByText('带上选段回复'));
  await waitFor(() => expect(onReply.mock.calls).toEqual([['message-7', invitation.title, '开场。一颗星']]));
});

it.each(['same', 'repeated', 'moved', 'withdrawn', 'closed'])(
  'only returns to a still-current reply after locating its exact passage (%s)', async scenario => {
    const edition = {body, last_quote:[3, 6], last_quote_message_id:'my-reply', bookmark:[0, 2]};
    const onReply = vi.fn();
    const onJump = vi.fn();
    let finish!: (response: Response) => void;
    const fetch = vi.fn().mockResolvedValueOnce(Response.json([invitation]))
      .mockResolvedValueOnce(Response.json(edition))
      .mockReturnValueOnce(new Promise<Response>(resolve => { finish = resolve; }));
    await openInvitation(fetch, onReply, onJump);
    const locate = await screen.findByText('定位上次引用');
    document.querySelector('mark')!.scrollIntoView = vi.fn();
    highlight(document.querySelector('mark')!.firstChild!, 0, 1);
    expect(screen.getByText('带上选段回复')).toBeTruthy();
    expect(screen.queryByText('回看那条消息')).toBeNull();
    fireEvent.click(locate);
    fireEvent(document, new Event('selectionchange'));
    expect(screen.queryByText('带上选段回复')).toBeNull();
    expect(document.querySelector('mark')?.textContent).toBe('一颗星');
    fireEvent.click(screen.getByText('回到书签'));
    expect(screen.queryByText('回看那条消息')).toBeNull();
    fireEvent.click(locate);
    expect(fetch).toHaveBeenCalledTimes(2);
    fireEvent.click(screen.getByText('回看那条消息'));
    expect(fetch.mock.calls[2]).toEqual(fetch.mock.calls[1]);
    expect(onJump).not.toHaveBeenCalled();
    if (scenario === 'withdrawn') act(privateSourcesChanged);
    if (scenario === 'closed') fireEvent.click(screen.getByText('关闭'));
    await act(async () => {
      finish(Response.json(scenario === 'repeated' ? {...edition, last_quote_message_id:'new-reply'}
        : scenario === 'moved' ? {...edition, last_quote:[4, 5]} : edition));
    });
    expect(onReply).not.toHaveBeenCalled();
    expect(onJump.mock.calls).toEqual(scenario === 'same' ? [['my-reply']] : []);
    if (scenario === 'repeated' || scenario === 'moved') {
      expect(screen.getByRole('alert').textContent).toContain('引用消息已变化');
      expect(screen.queryByText('定位上次引用')).toBeNull();
      expect(document.querySelector('mark')!.textContent).toBe('开场');
    } else {
      expect(document.querySelector('pre')).toBeNull();
    }
  },
);

it('does not infer reading progress from an absent or out-of-bounds quotation', async () => {
  const fetch = vi.fn().mockResolvedValueOnce(Response.json([invitation]))
    .mockResolvedValueOnce(Response.json({body, last_quote:[0, 8000]}));
  await openInvitation(fetch);
  await screen.findByText(/一颗星/, {selector:'pre'});
  expect(screen.queryByText('定位上次引用')).toBeNull();
  expect(document.querySelector('mark')).toBeNull();
});

async function selectPassage() {
  const page = await screen.findByText(/一颗星/, {selector:'pre'});
  highlight(page.firstChild!, 3, body.indexOf('结尾'));
  return screen.getByRole('button', {name: '带上选段回复'});
}

it('keeps the exact occurrence across devices without sending text or changing the quoted passage', async () => {
  const text = '🫧落雨。\n又落雨。';
  const onReply = vi.fn();
  const fetch = vi.fn().mockResolvedValueOnce(Response.json([invitation]))
    .mockResolvedValueOnce(Response.json({ body: text }))
    .mockResolvedValueOnce(Response.json({ bookmark: [6, 8] }))
    .mockResolvedValueOnce(Response.json([invitation]))
    .mockResolvedValueOnce(Response.json({ body: text, bookmark: [6, 8], last_quote: [1, 3] }))
    .mockResolvedValueOnce(Response.json({ bookmark: [2, 7] }))
    .mockResolvedValueOnce(Response.json({ bookmark: null }));
  await openInvitation(fetch, onReply);
  const pre = await screen.findByText(/又落雨/, {selector:'pre'});
  highlight(pre.firstChild!, 7, 9);
  expect(fetch).toHaveBeenCalledTimes(2);
  fireEvent.click(screen.getByText('存书签'));
  await screen.findByText('回到书签');
  expect(fetch.mock.calls[2]).toEqual(['/v1/sessions/this/saved-results/story/1/3/bookmark?grant=opp_current',
    expect.objectContaining({method:'PUT'})]);
  expect(JSON.parse(fetch.mock.calls[2]![1].body)).toEqual({bookmark:[6, 8], expected:null});
  expect(screen.queryByText('带上选段回复')).toBeNull();
  cleanup();
  await openInvitation(fetch, onReply);
  const jump = await screen.findByText('回到书签');
  const mark = document.querySelector('mark')!;
  mark.scrollIntoView = vi.fn();
  fireEvent.click(screen.getByText('定位上次引用'));
  expect(mark.previousSibling!.textContent).toBe('🫧');
  fireEvent.click(jump);
  expect(mark.previousSibling!.textContent).toBe('🫧落雨。\n又');
  expect(mark.scrollIntoView).toHaveBeenCalledTimes(2);
  expect(fetch).toHaveBeenCalledTimes(5);
  const range = document.createRange();
  range.setStart(mark.previousSibling!, 3);
  range.setEnd(mark.firstChild!, 1);
  window.getSelection()!.removeAllRanges();
  window.getSelection()!.addRange(range);
  fireEvent(document, new Event('selectionchange'));
  fireEvent.click(screen.getByText('移动书签'));
  await waitFor(() => expect(document.querySelector('mark')?.textContent).toBe('雨。\n又落'));
  // A delayed selectionchange must not reinterpret the old Range after <mark> moves.
  fireEvent(document, new Event('selectionchange'));
  expect(screen.queryByText('带上选段回复')).toBeNull();
  expect(window.getSelection()?.toString()).toBe('');
  expect(JSON.parse(fetch.mock.calls[5]![1].body)).toEqual({bookmark:[2, 7], expected:[6, 8]});
  fireEvent.click(screen.getByText('移除书签'));
  await waitFor(() => expect(screen.queryByText('回到书签')).toBeNull());
  expect(JSON.parse(fetch.mock.calls[6]![1].body)).toEqual({bookmark:null, expected:[2, 7]});
  expect(document.querySelector('mark')!.previousSibling!.textContent).toBe('🫧');
  expect(document.querySelector('pre')!.textContent).toBe(text);
  expect(onReply).not.toHaveBeenCalled();
});

it('leaves the newer bookmark alone and explains a conflict without losing the selection', async () => {
  const onReply = vi.fn();
  const fetch = vi.fn().mockResolvedValueOnce(Response.json([invitation]))
    .mockResolvedValueOnce(Response.json({ body }))
    .mockResolvedValueOnce(Response.json({error:{code:'conflict', message:'书签已在别处更新，请重新打开作品'}}, {status:409}))
    .mockResolvedValueOnce(Response.json([invitation]));
  await openInvitation(fetch, onReply);
  const reply = await selectPassage();
  fireEvent.click(screen.getByText('存书签'));
  expect((await screen.findByRole('alert')).textContent).toContain('书签已在别处更新');
  expect(fetch).toHaveBeenCalledTimes(3);
  expect(screen.queryByText('回到书签')).toBeNull();
  fireEvent.click(reply);
  await waitFor(() => expect(onReply).toHaveBeenCalledWith('message-7', invitation.title, '一颗星\n在屋顶。'));
});

it('ignores delayed bookmark responses on withdrawal', async () => {
  let finish!: (r:Response) => void;
  const fetch = vi.fn().mockResolvedValueOnce(Response.json([invitation]))
    .mockResolvedValueOnce(Response.json({ body }))
    .mockImplementationOnce(() => new Promise<Response>(resolve => { finish = resolve; }));
  await openInvitation(fetch);
  await selectPassage();
  fireEvent.click(screen.getByText('存书签'));
  act(privateSourcesChanged);
  await act(async () => { finish(Response.json({bookmark:[3, 11]})); });
  expect(screen.queryByText('回到书签')).toBeNull();
  expect(document.querySelector('pre')).toBeNull();
  expect(screen.getByRole('alert').textContent).toContain('权限已变化');
});

it('only moves a chosen passage from the live edition after a second check, without sending it', async () => {
  const onReply = vi.fn();
  const fetch = vi.fn().mockResolvedValueOnce(Response.json([invitation]))
    .mockResolvedValueOnce(Response.json({body})).mockResolvedValueOnce(Response.json([invitation]));
  await openInvitation(fetch, onReply);
  const header = await screen.findByText(invitation.title, {selector:'h3'});
  highlight(header.firstChild!, 0, 2);
  expect(screen.queryByText('带上选段回复')).toBeNull();
  await selectPassage();
  fireEvent.click(screen.getByText('清除选段'));
  fireEvent(document, new Event('selectionchange'));
  expect(screen.queryByText('带上选段回复')).toBeNull();
  expect(onReply).not.toHaveBeenCalled();
  fireEvent.click(await selectPassage());
  await waitFor(() => expect(onReply.mock.calls).toEqual([['message-7', invitation.title, '一颗星\n在屋顶。']]));
  expect(fetch.mock.calls[2]).toEqual(['/v1/sessions/this/saved-results?invitations_only=true',
    expect.objectContaining({cache:'no-store'})]);
  expect(fetch.mock.calls[2]?.[1].method ?? 'GET').toBe('GET');
  expect(fetch).toHaveBeenCalledTimes(3);
  expect(screen.queryByRole('dialog')).toBeNull();
});

it.each([
  [], [{...invitation, invitation:9}], [{...invitation, revision:2}], [{...invitation, ref:7}],
  [{...invitation, grant:'opp_previous'}],
  [{...invitation, message_id:'another'}], [{...invitation, expires_at:'2001-01-01T01:00:00Z'}],
].map(latest => ({latest})))('rejects a replaced or unavailable selection at transfer time %#', async ({latest}) => {
  const onReply = vi.fn();
  const fetch = vi.fn().mockResolvedValueOnce(Response.json([invitation]))
    .mockResolvedValueOnce(Response.json({body})).mockResolvedValueOnce(Response.json(latest));
  await openInvitation(fetch, onReply);
  fireEvent.click(await selectPassage());
  expect(await screen.findByRole('alert')).toBeTruthy();
  expect(screen.queryByText(/一颗星/)).toBeNull();
  expect(onReply).not.toHaveBeenCalled();
});

it.each(['withdraw', 'session', 'close'])('ignores a late passage authorization after %s', async action => {
  let finish!: (value:Response) => void;
  const onReply = vi.fn();
  const fetch = vi.fn().mockResolvedValueOnce(Response.json({body}))
    .mockReturnValueOnce(new Promise<Response>(resolve => { finish = resolve; }));
  prepare(fetch);
  const {rerender} = render(<SavedResults key="this" session="this" direct={invitation} onReply={onReply}/>);
  fireEvent.click(screen.getByText('读这一稿'));
  fireEvent.click(await selectPassage());
  if (action === 'withdraw') act(() => privateSourcesChanged());
  if (action === 'session') rerender(<SavedResults key="other" session="other" onReply={onReply}/>);
  if (action === 'close') fireEvent.click(screen.getByText('关闭'));
  await act(async () => { finish(Response.json([invitation])); });
  expect(onReply).not.toHaveBeenCalled();
  expect(screen.queryByText(/一颗星/)).toBeNull();
});

it('discards a delayed body on withdrawal and cannot offer its reply shortcut', async () => {
  let finish!: (r: Response) => void;
  const pending = new Promise<Response>(resolve => { finish = resolve; });
  const fetch = vi.fn().mockResolvedValueOnce(Response.json([invitation])).mockReturnValueOnce(pending);
  await openInvitation(fetch);
  act(() => privateSourcesChanged());
  await act(async () => { finish(Response.json({body: '已经失效的正文'})); });
  expect(screen.getByRole('alert')).toBeTruthy();
  expect(screen.queryByText('已经失效的正文')).toBeNull();
  expect(screen.queryByText('回复这次邀请')).toBeNull();
});

it('closes only the exact invited edition and removes the old index entry', async () => {
  const fetch = vi.fn().mockResolvedValueOnce(Response.json([invitation]))
    .mockResolvedValueOnce(Response.json({body: '一页小诗'}))
    .mockResolvedValueOnce(Response.json({withdrawn:true}));
  await openInvitation(fetch);
  fireEvent.click(await screen.findByText('关闭本项取阅'));
  fireEvent.click(screen.getByText('确认关闭取阅'));
  expect(await screen.findByText('还没有可取阅的定稿。')).toBeTruthy();
  expect(fetch.mock.calls[2]).toEqual(['/v1/sessions/this/saved-results/story/1/3/withdraw?grant=opp_current',
    expect.objectContaining({method: 'POST'})]);
  expect(screen.queryByText('一页小诗')).toBeNull();
});

it('closing a reading leaves an unfinished permission form and unrelated private trial intact until sources change', async () => {
  const draft = {activity_id:'old', version:1, state:'completed', title:'单次试写'};
  const work = {id:'different', revision:1, version:7, state:'completed', private_creation:true,
    objective:'另一篇定稿', latest:3, delivery:{state:'none'}, plan:[], attempts:[],
    invitation:{choices:[{window_id:'here',title:'同一个私聊'}]}};
  let reload!: (response: Response) => void;
  let requests = 0;
  const fetch = vi.fn(async (url: string) => {
    switch (url) {
      case '/v1/life/drafts': return Response.json([draft]);
      case '/v1/life/drafts/old?version=1': return Response.json({text:'早晨的月亮'});
      case '/v1/work':
        if (++requests === 2) return new Promise<Response>(resolve => { reload = resolve; });
        return Response.json([work]);
      case '/v1/work/different': return Response.json(work);
      case '/v1/work/different/artifacts/3': return Response.json({body:'蒲公英飞起来。', digest:'a'.repeat(64)});
      case '/v1/sessions/this/saved-results/story/1/3?grant=opp_current': return Response.json({body});
      case '/v1/sessions/this/saved-results/story/1/3/withdraw?grant=opp_current': return Response.json({withdrawn:true});
      default: throw new Error(url);
    }
  });
  prepare(fetch);
  const scroll = HTMLElement.prototype.scrollIntoView;
  HTMLElement.prototype.scrollIntoView = vi.fn();
  try {
    render(<><WorkPanel/><PrivateDrafts/><SavedResults session="this" direct={invitation}/></>);
    fireEvent.click(screen.getByText('试写的私稿'));
    fireEvent.click(await screen.findByText('阅读私稿'));
    await screen.findByText('早晨的月亮');
    fireEvent.click(await screen.findByText('另一篇定稿'));
    fireEvent.click(await screen.findByText('查看作品'));
    fireEvent.click(await screen.findByText('允许她邀请我读这一稿'));
    const excerpt = screen.getByLabelText(/邀请里可提的原文/);
    fireEvent.change(excerpt, {target:{value:'蒲公英'}});
    fireEvent.click(screen.getByText('读这一稿'));
    fireEvent.click(await screen.findByText('关闭本项取阅'));
    fireEvent.click(screen.getByText('确认关闭取阅'));
    await screen.findByText('还没有可取阅的定稿。');
    expect(requests).toBe(2);
    expect(screen.getByDisplayValue('蒲公英')).toBe(excerpt);
    await act(async () => reload(Response.json([work])));
    expect(screen.getByDisplayValue('蒲公英')).toBe(excerpt);
    expect(screen.getByText('早晨的月亮')).toBeTruthy();
    await act(async () => privateSourcesChanged());
    expect(screen.queryByDisplayValue('蒲公英')).toBeNull();
    expect(screen.queryByText('早晨的月亮')).toBeNull();
  } finally {
    HTMLElement.prototype.scrollIntoView = scroll;
  }
});

function Bubble({ session, message }: { session?: string; message: Partial<UiMessage> }) {
  const actor = { role:'actor', text:invitation.title, ...message } as UiMessage;
  const entry = useInvitations(session, [actor])(actor);
  return session && entry ? <SavedResults key={session + ':' + (entry.grant ?? entry.invitation)} session={session} direct={entry}/> : null;
}

it('loads no manuscript until the correct original invitation is opened, then removes a withdrawn shortcut', async () => {
  const fetch = vi.fn().mockResolvedValueOnce(Response.json([invitation]))
    .mockResolvedValueOnce(Response.json({body:'只有主动点开才能读到的结尾'}))
    .mockResolvedValueOnce(Response.json([]));
  prepare(fetch);
  const message = {messageId: invitation.message_id, proactive:true};
  const {rerender} = render(<Bubble session={undefined} message={message}/>);
  rerender(<Bubble session="this" message={{...message, proactive:false}}/>);
  rerender(<Bubble session="this" message={{...message, recalledAt:'2026-01-01T00:00Z'}}/>);
  expect(fetch).not.toHaveBeenCalled();
  rerender(<Bubble session="this" message={message}/>);
  const open = await screen.findByRole('button', {name:'读这一稿'});
  expect(fetch.mock.calls.map(([url])=>url)).toEqual(['/v1/sessions/this/saved-results?invitations_only=true']);
  fireEvent.click(open);
  expect(await screen.findByText('只有主动点开才能读到的结尾')).toBeTruthy();
  expect(fetch.mock.calls[1]?.[0]).toBe('/v1/sessions/this/saved-results/story/1/3?grant=opp_current');
  fireEvent.click(screen.getByText('关闭本项取阅'));
  expect(screen.getByText(/不会再回看这次邀请的回复/)).toBeTruthy();
  act(() => privateSourcesChanged());
  await waitFor(() => expect(screen.queryByText('读这一稿')).toBeNull());
  expect(screen.queryByText('只有主动点开才能读到的结尾')).toBeNull();
  expect(fetch).toHaveBeenCalledTimes(3);
});

it('discards a stale session index even for identical wording, and never opens an expired edition', async () => {
  let finish!: (value: Response) => void;
  const fetch = vi.fn().mockReturnValueOnce(new Promise<Response>(resolve => { finish=resolve; }))
    .mockResolvedValueOnce(Response.json([{...invitation,message_id:'a-different-message'},
      {...invitation,expires_at:'2001-11-21T07:00:00Z'}]));
  prepare(fetch);
  const message = { messageId:invitation.message_id, proactive:true };
  const {rerender} = render(<Bubble session="first" message={message}/>);
  rerender(<Bubble session="second" message={message}/>);
  await act(async () => { finish(Response.json([invitation])); });
  expect(fetch).toHaveBeenCalledTimes(2);
  expect(screen.queryByText('读这一稿')).toBeNull();
});

it('hides the open invitation at the exact deadline without pulling the body again', async () => {
  vi.useFakeTimers();
  const current = {...invitation, expires_at:new Date(Date.now()+1000).toISOString()};
  const fetch = vi.fn().mockResolvedValueOnce(Response.json({body:'仅可读到截止前'}));
  prepare(fetch);
  render(<SavedResults session="this" direct={current}/>);
  await act(async () => { fireEvent.click(screen.getByText('读这一稿')); });
  expect(screen.getByText('仅可读到截止前')).toBeTruthy();
  act(() => vi.advanceTimersByTime(1000));
  expect(screen.queryByText('仅可读到截止前')).toBeNull();
  expect(screen.getByRole('alert')).toBeTruthy();
  expect(fetch).toHaveBeenCalledTimes(1);
});

const second = {
  ...invitation, id: 'other', grant: 'opp_second', message_id: 'message-9', title: '还有另一篇。',
};

it.each(['other', 'this', 'new-grant', 'unknown'])(
  'rechecks an open edition on a source change without discarding an unrelated reading (%s)', async change => {
    let finish!: (reply: Response) => void;
    const fetch = vi.fn().mockResolvedValueOnce(Response.json([invitation, second]))
      .mockResolvedValueOnce(Response.json({ body }))
      .mockReturnValueOnce(new Promise<Response>(resolve => { finish = resolve; }));
    await openInvitation(fetch);
    await selectPassage();
    const pane = screen.getByRole('region', {name:'阅读区'});
    pane.scrollTop = 427;
    fireEvent.scroll(pane);
    act(privateSourcesChanged);
    expect(screen.queryByRole('region', {name:'阅读区'})).toBeNull();
    expect(screen.queryByRole('button', {name:'带上选段回复'})).toBeNull();
    expect(fetch.mock.calls.map(([url]) => url)).toEqual([
      '/v1/sessions/this/saved-results', '/v1/sessions/this/saved-results/story/1/3?grant=opp_current',
      '/v1/sessions/this/saved-results?invitations_only=true',
    ]);
    await act(async () => finish(change === 'unknown' ? new Response('', {status:503})
      : Response.json(change === 'other' ? [invitation]
        : change === 'this' ? [second] : [{...invitation, grant:'opp_new'}])));
    if (change === 'other') {
      expect(screen.getByRole('region', {name:'阅读区'}).scrollTop).toBe(427);
      expect(screen.getByText('带上选段回复')).toBeTruthy();
      expect(document.querySelector('q')?.textContent).toBe('一颗星\n在屋顶。');
      expect(screen.queryByRole('alert')).toBeNull();
    } else {
      expect(screen.getByRole('alert')).toBeTruthy();
      expect(document.querySelector('pre')).toBeNull();
      expect(document.querySelector('q')).toBeNull();
    }
  },
);

it('keeps the other invitation and commissioned work in a list after one expires', async () => {
  vi.useFakeTimers();
  const commissioned = {id:'task', revision:1, ref:3, title:'请她写的稿子', at:invitation.at};
  const current = {...invitation, expires_at:new Date(Date.now() + 1000).toISOString()};
  const fetch = vi.fn().mockResolvedValueOnce(Response.json([current, second, commissioned]));
  prepare(fetch);
  render(<SavedResults session="this" />);
  await act(async () => { fireEvent.click(screen.getByText('取阅作品')); });
  expect(screen.getByText(invitation.title)).toBeTruthy();
  act(() => vi.advanceTimersByTime(1000));
  expect(screen.queryByText(invitation.title)).toBeNull();
  expect(screen.getByText(second.title)).toBeTruthy();
  expect(screen.getByText(commissioned.title)).toBeTruthy();
  expect(fetch).toHaveBeenCalledTimes(1);
});

it('does not restore another withdrawn item when the reader closes the remaining one', async () => {
  const fetch = vi.fn().mockResolvedValueOnce(Response.json([invitation, second]))
    .mockResolvedValueOnce(Response.json({body}))
    .mockResolvedValueOnce(Response.json([invitation]))
    .mockResolvedValueOnce(Response.json({withdrawn:true}));
  await openInvitation(fetch);
  await screen.findByRole('region', {name:'阅读区'});
  await act(async () => privateSourcesChanged('access'));
  fireEvent.click(screen.getByText('关闭本项取阅'));
  fireEvent.click(screen.getByText('确认关闭取阅'));
  await waitFor(() => expect(screen.queryByText('正在关闭取阅…')).toBeNull());
  expect(screen.queryByText(second.title)).toBeNull();
  expect(screen.getByText('还没有可取阅的定稿。')).toBeTruthy();
});

it('finishes checking the list even when another entry expires partway through', async () => {
  vi.useFakeTimers();
  const current = {...invitation, expires_at:new Date(Date.now()+1000).toISOString()};
  let finish!: (response: Response) => void;
  const fetch = vi.fn().mockResolvedValueOnce(Response.json([current, second]))
    .mockReturnValueOnce(new Promise<Response>(resolve => { finish = resolve; }));
  prepare(fetch);
  render(<SavedResults session="this" />);
  await act(async () => { fireEvent.click(screen.getByText('取阅作品')); });
  act(privateSourcesChanged);
  act(() => vi.advanceTimersByTime(1000));
  expect(screen.queryByText(second.title)).toBeNull();
  await act(async () => finish(Response.json([current, second])));
  expect(screen.queryByText(invitation.title)).toBeNull();
  expect(screen.getByText(second.title)).toBeTruthy();
});

it('does not reopen an expired reading when a late index still mentions it', async () => {
  vi.useFakeTimers();
  const current = {...invitation, expires_at:new Date(Date.now()+1000).toISOString()};
  let finish!: (response: Response) => void;
  const fetch = vi.fn().mockResolvedValueOnce(Response.json([current]))
    .mockResolvedValueOnce(Response.json({body}))
    .mockReturnValueOnce(new Promise<Response>(resolve => { finish = resolve; }));
  prepare(fetch);
  render(<SavedResults session="this" />);
  await act(async () => { fireEvent.click(screen.getByText('取阅作品')); });
  await act(async () => { fireEvent.click(screen.getByText(current.title)); });
  expect(document.querySelector('pre')?.textContent).toBe(body);
  act(() => privateSourcesChanged('access'));
  act(() => vi.advanceTimersByTime(1000));
  await act(async () => finish(Response.json([current])));
  expect(screen.getByRole('alert')).toBeTruthy();
  expect(document.querySelector('pre')).toBeNull();
});

it.each(['bubble', 'list'])('keeps only the newest permission check for an open %s', async entry => {
  const responses: ((r:Response) => void)[] = [];
  const fetch = vi.fn().mockResolvedValueOnce(Response.json([invitation, second]))
    .mockResolvedValueOnce(Response.json({body}))
    .mockImplementation(() => new Promise<Response>(resolve => { responses.push(resolve); }));
  if (entry === 'bubble') {
    prepare(fetch);
    render(<Bubble session="this" message={{messageId: invitation.message_id, proactive:true}}/>);
    fireEvent.click(await screen.findByText('读这一稿'));
  } else {
    await openInvitation(fetch);
  }
  const pane = await screen.findByRole('region', {name:'阅读区'});
  pane.scrollTop = 230;
  fireEvent.scroll(pane);
  act(privateSourcesChanged);
  expect(document.querySelector('pre')).toBeNull();
  act(privateSourcesChanged);
  expect(responses).toHaveLength(2);
  await act(async () => responses[1]!(Response.json([invitation])));
  expect(screen.getByRole('region', {name:'阅读区'}).scrollTop).toBe(230);
  await act(async () => responses[0]!(Response.json([])));
  expect(document.querySelector('pre')?.textContent).toBe(body);
  act(privateSourcesChanged);
  act(privateSourcesChanged);
  expect(responses).toHaveLength(4);
  await act(async () => responses[3]!(Response.json([second])));
  await act(async () => responses[2]!(Response.json([invitation])));
  expect(document.querySelector('pre')).toBeNull();
  expect(fetch.mock.calls.filter(([url]) => url.includes('/story/'))).toHaveLength(1);
});
