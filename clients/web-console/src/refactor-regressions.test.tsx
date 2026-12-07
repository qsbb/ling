// @vitest-environment jsdom
import { createElement as h } from 'react';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { api } from './api';
import { Composer } from './components/Composer';
import { ExternalPluginsPage } from './components/ExternalPluginsPage';
import { MemoryListSection } from './components/memory/MemoryListSection';
import { PromptDrawer } from './components/PromptDrawer';
import { SubjectDossier } from './components/relationships/SubjectDossier';
import { DEFAULT_FILTERS, type MemoryHandlers } from './memory/memoryHelpers';
import type { PromptSnapshotOut, SubjectRow } from './types';

function ensureMatchMedia(): void {
  if (typeof window.matchMedia === 'function') return;
  Object.defineProperty(window, 'matchMedia', {
    configurable: true,
    value: () => ({
      matches: false,
      media: '',
      onchange: null,
      addListener: () => {},
      removeListener: () => {},
      addEventListener: () => {},
      removeEventListener: () => {},
      dispatchEvent: () => false,
    }),
  });
}

const NOOP_MEMORY_HANDLERS: MemoryHandlers = {
  forgetSource: async () => {},
  readSource: async () => ({
    session_id: 's1',
    session_title: null,
    channel: 'web',
    text: '',
    created_at: '2026-12-06T00:00:00Z',
  }),
  annotateObject: async () => {},
  retract: async () => {},
  supersede: async () => undefined,
  saveCore: async () => {},
  deleteCore: async () => {},
  forget: async () => ({ retracted: 0 }),
  purgeStatus: async () => ({ items: [] }),
  reloadCore: () => {},
  reloadList: () => {},
};

describe('refactor regression fixes', () => {
  beforeEach(() => {
    ensureMatchMedia();
    window.sessionStorage.clear();
    window.localStorage.clear();
  });

  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
  });

  it('PromptDrawer can collapse a default-expanded section and re-expand it', async () => {
    const snapshot: PromptSnapshotOut = {
      message_id: 'msg-1',
      turn_id: 'turn-1',
      state: 'available',
      note: null,
      expires_at: null,
      created_at: '2026-12-06T10:00:00Z',
      model: { provider_id: 'openai', model_id: 'm1', profile: 'dialogue.fast' },
      token_total: 120,
      truncated: false,
      sections: [
        {
          key: 'persona',
          label: '人设片段',
          items: [
            { content: 'item 1' },
            { content: 'item 2' },
            { content: 'item 3' },
          ],
        },
      ],
    };
    vi.spyOn(api, 'messagePrompt').mockResolvedValue(snapshot);

    render(h(PromptDrawer, { open: true, messageId: 'msg-1', onClose: () => {} }));

    const toggle = await screen.findByTestId('prompt-section-toggle');
    expect(toggle.getAttribute('aria-expanded')).toBe('true');

    fireEvent.click(toggle);
    expect(toggle.getAttribute('aria-expanded')).toBe('false');
    expect(toggle.textContent).toContain('展开全部');

    fireEvent.click(toggle);
    expect(toggle.getAttribute('aria-expanded')).toBe('true');
    expect(toggle.textContent).toBe('收起');
  });

  it('Composer clears pending attachment on submit and on session switch', async () => {
    vi.spyOn(api, 'uploadMedia').mockResolvedValue({
      evidence_id: 'ev-1',
      kind: 'image',
      mime: 'image/png',
      bytes: 128,
      note: '',
    });
    const onSend = vi.fn();
    const onAttached = vi.fn();

    const { container, rerender } = render(
      h(Composer, {
        busy: false,
        stopping: false,
        disabled: false,
        sessionId: 'sess-1',
        onSend,
        onStop: () => {},
        onAttached,
      }),
    );

    const fileInput = container.querySelector('input[type="file"]') as HTMLInputElement;
    const file = new File(['png'], 'pic.png', { type: 'image/png' });
    fireEvent.change(fileInput, { target: { files: [file] } });

    await screen.findByTestId('composer-attached-hint');
    expect(onAttached).toHaveBeenCalledTimes(1);

    const input = screen.getByLabelText('消息输入框');
    fireEvent.change(input, { target: { value: 'hello' } });
    fireEvent.click(screen.getByLabelText('发送消息'));

    expect(onSend).toHaveBeenCalledWith('hello', { attachmentEvidenceIds: ['ev-1'] });
    expect(screen.queryByTestId('composer-attached-hint')).toBeNull();

    // Re-attach on sess-1, then switch to sess-2
    fireEvent.change(fileInput, { target: { files: [file] } });
    await screen.findByTestId('composer-attached-hint');

    rerender(
      h(Composer, {
        busy: false,
        stopping: false,
        disabled: false,
        sessionId: 'sess-2',
        onSend,
        onStop: () => {},
        onAttached,
      }),
    );

    await waitFor(() => {
      expect(screen.queryByTestId('composer-attached-hint')).toBeNull();
    });
  });

  it('ExternalPluginsPage hides McpServersPanel when embedded', async () => {
    vi.spyOn(api, 'externalPlugins').mockResolvedValue({ plugins: [], legacy: [] });
    vi.spyOn(api, 'listMcpServers').mockResolvedValue({ servers: [] });

    const { rerender } = render(h(ExternalPluginsPage, { embedded: true, onBack: () => {} }));
    await screen.findByTestId('ep-empty');
    expect(screen.queryByTestId('mcp-servers-panel')).toBeNull();

    rerender(h(ExternalPluginsPage, { onBack: () => {} }));
    await screen.findByTestId('mcp-servers-panel');
  });

  it('MemoryListSection omits defaultView and defaults to list view rather than star map', () => {
    const { container } = render(
      h(MemoryListSection, {
        state: {
          status: 'ok',
          error: null,
          data: {
            memories: [],
            total: 0,
            limit: 50,
            has_more: false,
            include: null,
          },
        },
        include: null,
        flags: { retracted: false, archived: false },
        onFlagsChange: () => {},
        limit: 50,
        onLimitChange: () => {},
        filters: DEFAULT_FILTERS,
        onFiltersChange: () => {},
        handlers: NOOP_MEMORY_HANDLERS,
        onReload: () => {},
      }),
    );

    expect(container.querySelector('.mem-stars-wrap')).toBeNull();
  });

  it('SubjectDossier resets profile tab when switching to a merged subject', async () => {
    const onDossierTabChange = vi.fn();
    const mergedSubject: SubjectRow = {
      subject_id: 'subj-merged',
      display_name: 'Merged',
      trust_level: 'normal',
      merged_into: 'subj-main',
      accounts: [],
    };

    render(
      h(SubjectDossier, {
        subject: mergedSubject,
        mergedIntoName: 'Main',
        viewer: { role: 'owner', subject_id: 'subj-owner' },
        dossierTab: 'profile',
        onDossierTabChange,
        busy: false,
        onRename: () => {},
        onMerge: () => {},
        onUnmerge: () => {},
        onOpenMemory: () => {},
      }),
    );

    await waitFor(() => {
      expect(onDossierTabChange).toHaveBeenCalledWith('accounts');
    });
  });
});
