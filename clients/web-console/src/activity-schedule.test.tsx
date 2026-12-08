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
