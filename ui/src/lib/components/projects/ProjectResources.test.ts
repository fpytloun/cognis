import { render, waitFor } from '@testing-library/svelte';
import { expect, it, vi } from 'vitest';
import ProjectResources from './ProjectResources.svelte';
import type { ProjectActivity } from '$lib/types/api';

const mocks = vi.hoisted(() => ({ commentCounts: vi.fn(), signedUrl: vi.fn() }));
vi.mock('$lib/api/client', () => ({
  api: { library: { commentCounts: mocks.commentCounts }, artifacts: { signedUrl: mocks.signedUrl } },
}));
vi.mock('$lib/stores/auth', async () => {
  const { writable } = await import('svelte/store');
  return { auth: writable({ status: 'authenticated', user: { email: 'owner@test.local' } }) };
});

const artifactId = `art_${'a'.repeat(32)}`;
const activity = (mime_type = 'application/pdf'): ProjectActivity => ({
  deliverables: [],
  artifacts: [{ artifact_id: artifactId, filename: 'plan', mime_type, size_bytes: 2048 }],
} as unknown as ProjectActivity);

// Thumbnails are in view immediately.
vi.stubGlobal('IntersectionObserver', class {
  constructor(private readonly callback: (entries: { isIntersecting: boolean }[]) => void) {}
  observe() { this.callback([{ isIntersecting: true }]); }
  disconnect() {}
});

it('keeps comment counts when the project activity reloads with the same files', async () => {
  mocks.commentCounts.mockResolvedValue({ counts: { [artifactId]: 2 } });
  const { rerender, findByText } = render(ProjectResources, { activity: activity(), onOpen: () => {} });
  expect(await findByText('2 open')).toBeInTheDocument();
  // Every reload returns fresh objects for unchanged files.
  for (let index = 0; index < 3; index++) await rerender({ activity: activity(), onOpen: () => {} });
  await waitFor(() => expect(mocks.commentCounts).toHaveBeenCalledTimes(1));
  expect(await findByText('2 open')).toBeInTheDocument();
});

it('marks a deliverable with its small icon variant, named by its title', async () => {
  mocks.commentCounts.mockResolvedValue({ counts: {} });
  const url = '/api/v1/deliverables/dlv_cars/media/media_abc?w=160';
  const { getByRole, getByTestId } = render(ProjectResources, {
    activity: {
      deliverables: [{ deliverable_id: 'dlv_cars', title: 'Auta', format: 'rich', status: 'approved', conversation_id: null, task_id: null, created_at: null, icon: { kind: 'image', url, alt: 'Car' } }],
      artifacts: [],
    } as ProjectActivity,
    onOpen: () => {},
  });
  expect(getByTestId('deliverable-icon-image').getAttribute('src')).toBe(url);
  expect(getByRole('button', { name: /^Auta/ })).toBeInTheDocument();
});

it('keeps the type icon for a deliverable without an icon', () => {
  const { getByTestId } = render(ProjectResources, {
    activity: {
      deliverables: [{ deliverable_id: 'dlv_plain', title: 'Plain', format: 'markdown', status: 'approved', conversation_id: null, task_id: null, created_at: null }],
      artifacts: [],
    } as ProjectActivity,
    onOpen: () => {},
  });
  expect(getByTestId('deliverable-icon')).toHaveAttribute('data-icon-state', 'fallback');
  expect(getByTestId('deliverable-icon').querySelector('svg')).not.toBeNull();
});

it('signs an image preview once per file and retries one that failed on the next reload', async () => {
  mocks.commentCounts.mockResolvedValue({ counts: {} });
  mocks.signedUrl.mockReset().mockRejectedValueOnce(new Error('offline')).mockResolvedValue({ url: 'https://files.test/plan.png' });
  const { rerender, container } = render(ProjectResources, { activity: activity('image/png'), onOpen: () => {} });
  await waitFor(() => expect(mocks.signedUrl).toHaveBeenCalledTimes(1));
  expect(container.querySelector('img')).toBeNull();
  await rerender({ activity: activity('image/png'), onOpen: () => {} });
  await waitFor(() => expect(container.querySelector('img')?.getAttribute('src')).toBe('https://files.test/plan.png'));
  for (let index = 0; index < 3; index++) await rerender({ activity: activity('image/png'), onOpen: () => {} });
  expect(mocks.signedUrl).toHaveBeenCalledTimes(2);
});
