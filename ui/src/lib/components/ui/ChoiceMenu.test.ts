import { fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import { describe, expect, it, vi } from 'vitest';

import ChoiceMenu from './ChoiceMenu.svelte';

const options = [{ value: 'et', label: 'Etiopie' }, { value: 'ke', label: 'Keňa' }, { value: 'co', label: 'Kolumbie' }];

describe('ChoiceMenu', () => {
  it('opens from the keyboard, closes on Escape and returns focus to the trigger', async () => {
    render(ChoiceMenu, { label: 'Původ', options, selected: ['ke', 'co'], multiple: true, onchange: vi.fn() });
    const trigger = screen.getByLabelText('Původ: Keňa +1');
    trigger.focus();
    await fireEvent.keyDown(trigger, { key: 'ArrowDown' });
    const first = await screen.findByRole('menuitemcheckbox', { name: 'Etiopie' });
    await waitFor(() => expect(first).toHaveFocus());
    await fireEvent.keyDown(first, { key: 'ArrowDown' });
    expect(screen.getByRole('menuitemcheckbox', { name: 'Keňa' })).toHaveFocus();
    await fireEvent.keyDown(document.activeElement!, { key: 'Escape' });
    await waitFor(() => expect(screen.queryByRole('menu')).toBeNull());
    expect(trigger).toHaveFocus();
  });

  it('toggles checkboxes, clears the selection and closes on an outside press', async () => {
    const onchange = vi.fn();
    render(ChoiceMenu, { label: 'Původ', options, selected: ['ke'], multiple: true, onchange, locale: 'cs' });
    await fireEvent.click(screen.getByLabelText('Původ: Keňa'));
    await fireEvent.click(await screen.findByRole('menuitemcheckbox', { name: 'Etiopie' }));
    expect(onchange).toHaveBeenLastCalledWith(['ke', 'et']);
    await fireEvent.pointerDown(document.body);
    await waitFor(() => expect(screen.queryByRole('menu')).toBeNull());
    await fireEvent.click(screen.getByRole('button', { name: 'Zrušit výběr: Původ' }));
    expect(onchange).toHaveBeenLastCalledWith([]);
  });
});
