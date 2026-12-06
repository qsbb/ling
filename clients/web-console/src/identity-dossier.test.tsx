// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { useState } from 'react';
import { SubjectDossier } from './components/relationships/SubjectDossier';
import type { DossierTab } from './components/relationships/helpers';
import type { SubjectRow } from './types';

vi.mock('./components/PersonProfile', () => ({
  PersonProfile: () => <div data-testid="mock-person-profile">个人档案内容</div>,
}));

vi.mock('./components/SubjectDetail', () => ({
  SubjectDetail: ({ activeTab }: { activeTab: string }) => (
    <div data-testid="mock-subject-detail">{activeTab}</div>
  ),
}));

afterEach(() => {
  cleanup();
});

const UNMERGED: SubjectRow = {
  subject_id: 'subj-1',
  display_name: '林雾',
  trust_level: 'known',
  merged_into: null,
  accounts: [],
};

const MERGED: SubjectRow = {
  subject_id: 'subj-2',
  display_name: '小号',
  trust_level: 'stranger',
  merged_into: 'subj-1',
  accounts: [],
};

describe('SubjectDossier profile tab reset', () => {
  it('resets dossierTab to accounts when switching from profile tab to a merged subject', () => {
    function Harness() {
      const [subject, setSubject] = useState<SubjectRow>(UNMERGED);
      const [tab, setTab] = useState<DossierTab>('accounts');
      return (
        <div>
          <button type="button" onClick={() => setSubject(MERGED)}>
            切换到已合并
          </button>
          <SubjectDossier
            subject={subject}
            mergedIntoName="林雾"
            viewer={{ role: 'owner', subject_id: 'owner-1' }}
            dossierTab={tab}
            onDossierTabChange={setTab}
            busy={false}
            onRename={() => {}}
            onMerge={() => {}}
            onUnmerge={() => {}}
            onOpenMemory={() => {}}
          />
        </div>
      );
    }

    render(<Harness />);
    fireEvent.click(screen.getByTestId('dossier-tab-profile'));
    expect(screen.getByTestId('dossier-tab-profile').getAttribute('aria-selected')).toBe('true');
    expect(screen.getByTestId('mock-person-profile')).toBeTruthy();

    fireEvent.click(screen.getByText('切换到已合并'));
    expect(screen.queryByTestId('dossier-tab-profile')).toBeNull();
    expect(screen.getByTestId('dossier-tab-accounts').getAttribute('aria-selected')).toBe('true');
    expect(screen.getByTestId('mock-subject-detail').textContent).toBe('accounts');
  });
});
