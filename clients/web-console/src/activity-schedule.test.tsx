// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import { api } from './api';
import { ActivitySchedule } from './components/ActivitySchedule';

afterEach(() => {cleanup(); vi.restoreAllMocks();});
it('changes only the selected work or notification from its original activity row', async () => {
  vi.spyOn(api, 'activityNotices').mockResolvedValue({notices:[{
    notice_id: 'n', window_id: 'original-window', message_id:'original-message', cancelled_at:null, not_before:null,
  }]});
  const send = vi.spyOn(api, 'amendActivity').mockResolvedValue({});
  render(<ActivitySchedule item={{activity_id:'a', kind:'independent', state:'running', origin:'model_inference',
    started_at:null, ended_at:null, completion_evidence:null}} refresh={async () => {}} />);
  fireEvent.click(screen.getByRole('button', {name:'工作与通知'}));
  expect(send).not.toHaveBeenCalled();
  const cancelNotice = await screen.findByRole('button', {name:'取消通知'});
  fireEvent.click(cancelNotice);
  await waitFor(() => expect(send).toHaveBeenCalledWith('a', 'n', {cancel:true}));
  fireEvent.change(screen.getByLabelText('新时间（本机时区）'), {target:{value:'2030-12-10T14:00'}});
  await waitFor(() => expect((screen.getByRole('button',{name:'改期工作'}) as HTMLButtonElement).disabled).toBe(false));
  fireEvent.click(screen.getByRole('button',{name:'改期工作'}));
  await waitFor(() => expect(send).toHaveBeenCalledWith('a', null, {not_before:new Date('2030-12-10T14:00').toISOString()}));
  expect(send).toHaveBeenCalledTimes(2);
});

it('keeps snippets, read characters, isolated frames and failed attempts separate', () => {
  render(<ActivitySchedule item={{activity_id:'a', kind:'independent', state:'paused', origin:'model_inference',
    started_at:null, ended_at:null, completion_evidence:null, checkpoint:{public_searches:[
      {receipt_ref:'s', source:'browser', status:'succeeded', count:2},
      {receipt_ref:'a', source:'browser', status:'succeeded', reading:{
        kind:'text', hit:'https://example.org/paper', start:1500, end:1510, truncated:true, note:'折纸', quote:'纸张'}},
      {receipt_ref:'b', source:'bilibili', status:'succeeded', reading:{
        kind:'frames', hit:'https://example.org/film', seen_ms:[500,3500], note:'纸船'}},
      {receipt_ref:'c', source:'bilibili', status:'failed', reading:{
        kind:'frames', hit:'https://example.org/unavailable', reason:'未取得画面'}},
    ]}}} refresh={async () => {}} />);
  fireEvent.click(screen.getByText('浏览记录 · 未取得画面'));
  expect(screen.getByText('网页 · 返回 2 条摘要')).toBeTruthy();
  expect(screen.getByText('网页 · 已读正文第 1501–1510 字（正文有截断）')).toBeTruthy();
  expect(screen.getByText('https://example.org/paper')).toBeTruthy();
  expect(screen.getByText('B 站 · 理解了 0.5、3.5 秒的采样帧，未连续播放')).toBeTruthy();
  expect(screen.getByText('B 站 · 未取得画面')).toBeTruthy();
});
