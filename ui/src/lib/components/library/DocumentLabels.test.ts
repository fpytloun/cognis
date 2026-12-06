import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
import { afterEach, beforeEach, describe, expect, it, vi, type Mock } from 'vitest';
import DocumentLabels from './DocumentLabels.svelte';

// A spy created inside each test: Vitest fails a test when a spy created at module
// level returns a rejected promise, even when the component handles it.
const mocks = vi.hoisted(() => ({ labels: undefined as unknown as Mock<(...args: unknown[]) => Promise<unknown>> }));
vi.mock('$lib/api/client', async (importOriginal) => {
  const actual = await importOriginal<typeof import('$lib/api/client')>();
  return { ApiError: actual.ApiError, api: { library: { labels: (...args: unknown[]) => mocks.labels(...args) } } };
});

const item = { id: 'art_plan', kind: 'artifact' as const, labels: { app: 'journal' }, labels_version: 'v1' };

beforeEach(() => { mocks.labels = vi.fn(); });
afterEach(cleanup);

describe('document labels', () => {
  it('shows labels read-only to people who cannot edit the document', () => {
    render(DocumentLabels, { item, canEdit: false });
    expect(within(screen.getByRole('list', { name: 'Labels' })).getByText('app')).toBeInTheDocument();
    expect(screen.getByText(': journal', { exact: false })).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Edit' })).toBeNull();
  });

  it('saves the whole edited set against the version it was read at', async () => {
    const onSaved = vi.fn();
    mocks.labels.mockResolvedValue({ ...item, labels: { app: 'journal', keep: 'yes' }, labels_version: 'v2' });
    render(DocumentLabels, { item, canEdit: true, onSaved });
    await fireEvent.click(screen.getByRole('button', { name: 'Edit' }));
    await fireEvent.click(screen.getByRole('button', { name: 'Add label' }));
    await fireEvent.input(screen.getByRole('textbox', { name: 'Label 2 key' }), { target: { value: 'keep' } });
    await fireEvent.input(screen.getByRole('textbox', { name: 'Label 2 value' }), { target: { value: 'yes' } });
    await fireEvent.click(screen.getByRole('button', { name: 'Save labels' }));
    await waitFor(() => expect(mocks.labels).toHaveBeenCalledWith('artifact', 'art_plan', { app: 'journal', keep: 'yes' }, 'v1'));
    await waitFor(() => expect(onSaved).toHaveBeenCalledWith(expect.objectContaining({ labels_version: 'v2' })));
    expect(screen.queryByRole('button', { name: 'Save labels' })).toBeNull();
  });

  it('keeps the version the draft started from when the item refreshes while editing', async () => {
    mocks.labels.mockResolvedValue({ ...item, labels_version: 'v2' });
    const view = render(DocumentLabels, { item, canEdit: true });
    await fireEvent.click(screen.getByRole('button', { name: 'Edit' }));
    await view.rerender({ item: { ...item, labels: { app: 'journal', team: 'ops' }, labels_version: 'v2' }, canEdit: true });
    await fireEvent.click(screen.getByRole('button', { name: 'Save labels' }));
    await waitFor(() => expect(mocks.labels).toHaveBeenCalledWith('artifact', 'art_plan', { app: 'journal' }, 'v1'));
  });

  it('refuses an invalid key before sending it', async () => {
    render(DocumentLabels, { item, canEdit: true });
    await fireEvent.click(screen.getByRole('button', { name: 'Edit' }));
    await fireEvent.input(screen.getByRole('textbox', { name: 'Label 1 key' }), { target: { value: 'Keep Me' } });
    expect(screen.getByRole('alert')).toHaveTextContent('“Keep Me” is not a valid key');
    expect(screen.getByRole('button', { name: 'Save labels' })).toBeDisabled();
    expect(mocks.labels).not.toHaveBeenCalled();
  });

  it('loads the current labels when someone else changed them meanwhile', async () => {
    const { ApiError } = await import('$lib/api/client');
    const onSaved = vi.fn();
    mocks.labels.mockImplementation(async () => {
      throw new ApiError('changed', {
        status: 409, code: 'labels_version_conflict', details: { labels: { app: 'diary' }, labels_version: 'v3' },
      });
    });
    render(DocumentLabels, { item, canEdit: true, onSaved });
    await fireEvent.click(screen.getByRole('button', { name: 'Edit' }));
    await fireEvent.click(screen.getByRole('button', { name: 'Remove label app' }));
    await fireEvent.click(screen.getByRole('button', { name: 'Save labels' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('Someone changed the labels meanwhile');
    expect(onSaved).toHaveBeenCalledWith(expect.objectContaining({ labels: { app: 'diary' }, labels_version: 'v3' }));
    expect(screen.getByRole('textbox', { name: 'Label 1 value' })).toHaveValue('diary');
  });
});
