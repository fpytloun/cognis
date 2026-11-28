import { cleanup, render, screen } from '@testing-library/svelte';
import { afterEach, expect, it } from 'vitest';
import UserIdentity from './UserIdentity.svelte';

afterEach(cleanup);

it('names a disabled account in words and leaves active accounts unchanged', () => {
  render(UserIdentity, { label: 'gone@example.com', disabled: true });
  render(UserIdentity, { label: 'here@example.com' });
  expect(screen.getByText('gone@example.com (disabled)').classList.contains('!text-quiet')).toBe(true);
  expect(screen.getByText('here@example.com').classList.contains('!text-quiet')).toBe(false);
});
