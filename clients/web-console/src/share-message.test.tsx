// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import { api } from './api';
import { ShareMessageDialog } from './components/chat/ShareMessageDialog';
import type { SessionRecord } from './types';
import type { UiMessage } from './useChat';

afterEach(() => { cleanup(); vi.restoreAllMocks(); });

it('requires a selected item and destination, and shows a queue result as unsent', async () => {
  const source = { session_id: 'source', channel: 'web', title: '原处' } as SessionRecord;
  const target = { session_id: 'other', channel: 'onebot', peer_id: '1234', sending_account: '5678',
    display_name: '同名窗口' } as SessionRecord;
  const url = 'https://example.org/public-leaf';
  const message = { messageId: 'local-msg', role: 'user', text: '不要带出这些文字 ' + url,
    attachments:[{kind:'image',evidence_id:'e1'}] } as UiMessage;
  vi.spyOn(api,'listSessions').mockResolvedValue([source,target]);
  const send = vi.spyOn(api,'shareMessage').mockResolvedValue({state:'queued'});
  render(<ShareMessageDialog source={source} message={message} close={() => {}} />);
  await screen.findByRole('option', {name: /同名窗口.*5678.*1234/});
  expect(send).not.toHaveBeenCalled();
  fireEvent.change(screen.getByLabelText('目标会话'),{target:{value:'other'}});
  expect(screen.getByRole('button',{name:'保留草稿'})).toBeDefined();
  fireEvent.change(screen.getByLabelText('内容'),{target:{value:'link:' + url}});
  fireEvent.click(screen.getByRole('button',{name:'确认分享'}));
  await waitFor(() => expect(send).toHaveBeenCalledTimes(1));
  const [id, chosen] = send.mock.calls[0]!;
  expect(id).toBe('other');
  expect(chosen).toMatchObject({format:'public_link', public_url:url, source_message_id:'local-msg',source_window_id:'source'});
  expect(JSON.stringify(chosen)).not.toContain('不要带出');
  expect((await screen.findByRole('status')).textContent).toContain('尚未确认送达');
});
