import { fireEvent, render, screen } from '@testing-library/svelte';
import { describe, expect, it, vi } from 'vitest';

import RevisionSwitcher from './RevisionSwitcher.svelte';

const revisions = [
  { id: 'dlv_2', revision: 2, title: 'Kočičky do 20 000 Kč — 19. 11. 2026', note: 'task output', created_at: '2026-11-19T21:49:00Z', is_latest: true, author_agent_id: 'liza' },
  { id: 'dlv_1', revision: 1, title: 'První nálezy', note: null, created_at: '2026-11-18T13:29:00Z', is_latest: false, author_agent_id: 'liza' },
];

describe('RevisionSwitcher menu list', () => {
  it('lays each revision out as name, title and meta, and marks only the current one', async () => {
    const onSelect = vi.fn();
    render(RevisionSwitcher, { menu: true, label: 'Revision 2 of 2', currentId: 'dlv_2', load: async () => revisions, onSelect, testid: 'rev' });
    const trigger = screen.getByTestId('rev-toggle');
    await fireEvent.click(trigger);
    expect(trigger).toHaveAttribute('aria-expanded', 'true');
    const options = await screen.findAllByTestId('rev-option');
    expect(options).toHaveLength(2);
    expect(options[0].querySelector('.revision-name')).toHaveTextContent('Revision 2');
    expect(options[0]).toHaveTextContent('Latest');
    expect(options[0].querySelector('.revision-title')).toHaveTextContent('Kočičky do 20 000 Kč — 19. 11. 2026');
    expect(options[0].querySelector('.revision-meta')?.textContent).toBe('liza · task output');
    expect(options[1].querySelector('.revision-meta')?.textContent).toBe('liza');
    expect(options[1]).not.toHaveTextContent('Latest');
    expect(options.map(option => option.getAttribute('aria-selected'))).toEqual(['true', 'false']);
    expect(options[0].querySelector('svg')).not.toBeNull();
    expect(options[1].querySelector('svg')).toBeNull();
    await fireEvent.click(options[1]);
    expect(onSelect).toHaveBeenCalledWith(revisions[1]);
    expect(screen.queryAllByTestId('rev-option')).toHaveLength(0);
  });
});
