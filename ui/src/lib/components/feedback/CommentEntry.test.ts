import { cleanup, render, screen } from '@testing-library/svelte';
import { afterEach, expect, it } from 'vitest';
import type { FeedbackEntryVersion } from '$lib/feedback/types';
import CommentEntry from './CommentEntry.svelte';

const entry = (author: FeedbackEntryVersion['author']): FeedbackEntryVersion => ({
  entry_id: crypto.randomUUID(), entry_version_id: crypto.randomUUID(), thread_id: crypto.randomUUID(), version: 1,
  body: 'Changed the IAM role.', author, audience: 'internal', created_at: '2026-01-01T00:00:00Z',
  reply_to_entry_id: null, delivery: [],
});
afterEach(cleanup);

it("shows the author's avatar image when the comment carries one", () => {
  const avatar = 'https://cognis.test/api/v1/artifacts/view/avatars/img_lumi/image?exp=1&sig=s';
  const { container } = render(CommentEntry, { entry: entry({ kind: 'agent', label: 'Lumi', is_self: false, avatar_url: avatar }) });
  expect(container.querySelector('img')).toHaveAttribute('src', avatar);
  expect(screen.queryByText('L')).not.toBeInTheDocument();
});

it('falls back to initials without an avatar', () => {
  const { container } = render(CommentEntry, { entry: entry({ kind: 'verified_user', label: 'filip@pytloun.cz', is_self: true }) });
  expect(container.querySelector('img')).toBeNull();
  expect(screen.getByText('F')).toBeInTheDocument();
});
