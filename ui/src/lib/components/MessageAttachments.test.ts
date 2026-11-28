import { fireEvent, render, screen } from '@testing-library/svelte';
import { tick } from 'svelte';
import { beforeEach, describe, expect, it, vi } from 'vitest';

import MessageAttachments from './MessageAttachments.svelte';
import { resetSignedArtifactUrlsForTest } from '$lib/attachments/signed-urls';
// Lazily imported by the component under test; load it during collection.
import '$lib/components/AttachmentPreviewModal.svelte';
import '$lib/components/HtmlPreview.svelte';

const mocks = vi.hoisted(() => ({
  signedUrl: vi.fn(),
  textPreview: vi.fn(),
  capture: vi.fn(),
  owner: 'reader' as string | null,
  sharedEpoch: '1',
  invalidated: new Set<() => void>(),
}));
vi.mock('$lib/config', () => ({ apiUrl: (path: string) => `https://cognis.test${path}` }));
vi.mock('$lib/document-coordination', () => ({
  documentCoordination: () => ({
    capture: mocks.capture,
    get owner() { return mocks.owner; },
    onInvalidated: (listener: () => void) => {
      mocks.invalidated.add(listener);
      return () => mocks.invalidated.delete(listener);
    },
  }),
}));

const uploads = vi.hoisted(() => {
  const listeners = new Set<(localId: string, patch: Record<string, unknown>) => void>();
  return {
    listeners,
    state: new Map<string, Record<string, unknown>>(),
    emit(localId: string, patch: Record<string, unknown>) {
      for (const listener of listeners) listener(localId, patch);
    },
  };
});

vi.mock('$lib/chat-v2/attachment-uploads', () => ({
  attachmentUploads: {
    uploadState: (localId: string) => uploads.state.get(localId) ?? null,
    onChange: (listener: (localId: string, patch: Record<string, unknown>) => void) => {
      uploads.listeners.add(listener);
      return () => uploads.listeners.delete(listener);
    },
  },
}));

vi.mock('$lib/api/client', () => ({
  api: {
    artifacts: {
      signedUrl: mocks.signedUrl,
      textPreview: mocks.textPreview,
    },
  },
}));

describe('MessageAttachments', () => {
  beforeEach(() => {
    resetSignedArtifactUrlsForTest();
    mocks.owner = 'reader';
    mocks.sharedEpoch = '1';
    mocks.signedUrl.mockReset();
    mocks.textPreview.mockReset().mockResolvedValue({ content: '', truncated: false, rich_payload: null });
    mocks.capture.mockReset().mockImplementation(() => ({
      owner: 'reader', epoch: '1', signal: new AbortController().signal,
      assertCurrent() {},
      async validate() { if (mocks.sharedEpoch !== '1') throw new Error('Document account changed'); },
    }));
  });

  it.each(['account change', 'unmount', 'newer preview'])(
    'does not authorize a stale HTML preview after %s during lazy loading',
    async (reason) => {
      let release!: () => void;
      const validation = new Promise<void>(resolve => { release = resolve; });
      const controller = new AbortController();
      const validate = vi.fn(() => validation);
      mocks.capture.mockReturnValueOnce({
        owner: 'reader', epoch: '1', signal: controller.signal,
        assertCurrent() {}, validate,
      });
      const view = render(MessageAttachments, {
        attachments: [
          { artifact_id: 'att_html', kind: 'file', mime_type: 'text/html', filename: 'report.html', size_bytes: 42 },
          { artifact_id: 'att_text', kind: 'file', mime_type: 'text/plain', filename: 'notes.txt', size_bytes: 42 },
        ],
      });
      await fireEvent.click(screen.getByRole('button', { name: 'Preview report.html' }));
      await vi.waitFor(() => expect(validate).toHaveBeenCalledOnce());
      if (reason === 'account change') controller.abort();
      else if (reason === 'unmount') view.unmount();
      else await fireEvent.click(screen.getByRole('button', { name: 'Preview notes.txt' }));
      release();
      await validation;
      await tick();
      expect(mocks.signedUrl).not.toHaveBeenCalled();
      expect(screen.queryByTitle('Artifact preview')).toBeNull();
    },
  );

  it('shows a remounted image from the URL it was already given', async () => {
    let minted = 0;
    mocks.signedUrl.mockImplementation(async (id: string) => ({
      artifact_id: id,
      url: `https://cognis.test/content/${id}?token=${++minted}`,
      expires_at: null,
    }));
    const attachments = [{ artifact_id: 'att_png', kind: 'image', mime_type: 'image/png', filename: 'shot.png', size_bytes: 42 }];

    const first = render(MessageAttachments, { attachments });
    const firstSrc = await vi.waitFor(() => {
      const image = first.container.querySelector('img');
      expect(image).toBeTruthy();
      return image!.getAttribute('src');
    });
    first.unmount();
    const second = render(MessageAttachments, { attachments });
    const secondSrc = await vi.waitFor(() => {
      const image = second.container.querySelector('img');
      expect(image).toBeTruthy();
      return image!.getAttribute('src');
    });

    expect(firstSrc).toBe('https://cognis.test/content/att_png?token=1');
    expect(secondSrc).toBe(firstSrc);
  });

  it('signs again for another account, also when the earlier signing was still pending', async () => {
    let minted = 0;
    let releasePending!: () => void;
    mocks.signedUrl.mockImplementationOnce(async (id: string) => {
      const token = ++minted;
      await new Promise<void>((resolve) => { releasePending = resolve; });
      return { artifact_id: id, url: `https://cognis.test/content/${id}?token=${token}`, expires_at: null };
    }).mockImplementation(async (id: string) => (
      { artifact_id: id, url: `https://cognis.test/content/${id}?token=${++minted}`, expires_at: null }
    ));
    const attachments = [{ artifact_id: 'att_png', kind: 'image', mime_type: 'image/png', filename: 'shot.png', size_bytes: 42 }];
    const imageSrc = (container: HTMLElement) => vi.waitFor(() => {
      const image = container.querySelector('img');
      expect(image).toBeTruthy();
      return image!.getAttribute('src');
    });

    const formerAccount = render(MessageAttachments, { attachments });
    await vi.waitFor(() => expect(mocks.signedUrl).toHaveBeenCalledOnce());
    mocks.owner = 'next-account';
    for (const listener of mocks.invalidated) listener();
    const nextAccount = render(MessageAttachments, { attachments });
    releasePending();

    expect(await imageSrc(formerAccount.container)).toBe('https://cognis.test/content/att_png?token=1');
    expect(await imageSrc(nextAccount.container)).toBe('https://cognis.test/content/att_png?token=2');
    expect(mocks.signedUrl).toHaveBeenCalledTimes(2);
  });

  it('does not hand out a kept URL after another tab signed out', async () => {
    mocks.signedUrl.mockImplementation(async (id: string) => (
      { artifact_id: id, url: `https://cognis.test/content/${id}?token=1`, expires_at: null }
    ));
    const attachments = [{ artifact_id: 'att_png', kind: 'image', mime_type: 'image/png', filename: 'shot.png', size_bytes: 42 }];
    const first = render(MessageAttachments, { attachments });
    await vi.waitFor(() => expect(first.container.querySelector('img')).toBeTruthy());
    first.unmount();

    // The shared epoch moved; this tab has not processed the change yet.
    mocks.sharedEpoch = '2';
    const second = render(MessageAttachments, { attachments });

    await vi.waitFor(() => expect(second.container.textContent).toContain('shot.png'));
    await new Promise((resolve) => setTimeout(resolve, 50));
    expect(second.container.querySelector('img[src*="token=1"]')).toBeNull();
  });

  it('preserves unavailable-preview fallback if capturing the account lease fails', async () => {
    mocks.capture.mockImplementationOnce(() => { throw new Error('Document lease is unavailable'); });
    render(MessageAttachments, {
      attachments: [{
        artifact_id: 'att_html', kind: 'file', mime_type: 'text/html', filename: 'report.html', size_bytes: 42,
      }],
    });
    await fireEvent.click(screen.getByRole('button', { name: 'Preview report.html' }));
    expect(await screen.findByRole('dialog', { name: 'report.html' })).toBeTruthy();
    expect(mocks.signedUrl).not.toHaveBeenCalled();
    expect(screen.queryByTitle('Artifact preview')).toBeNull();
  });

  it('opens HTML preview in the chat modal instead of a new tab', async () => {
    mocks.signedUrl.mockResolvedValue({
      artifact_id: 'att_html',
      url: `https://cognis.test/api/v1/artifacts/view/attachments/att_html/report.html?exp=9999999999&sig=${'a'.repeat(64)}`,
      mode: 'view',
      expires_at: null,
    });
    const open = vi.spyOn(window, 'open').mockImplementation(() => null);
    vi.stubGlobal('fetch', vi.fn(async (url) => {
      if (String(url).endsWith('/api/v1/feedback/sources/resolve')) {
        return new Response('{}', { status: 404 });
      }
      if (String(url).includes('/api/v1/artifacts/view/attachments/att_html/')) {
        return new Response('<h1>Report</h1>', { headers: { 'content-type': 'text/html' } });
      }
      throw new Error(`Unexpected preview fixture request: ${url}`);
    }));
    URL.createObjectURL = vi.fn(() => 'blob:https://cognis.test/6b3a438a-2580-491f-a51e-d7e0bbdc8fd5');
    URL.revokeObjectURL = vi.fn();

    const view = render(MessageAttachments, {
      attachments: [{
        artifact_id: 'att_html',
        kind: 'file',
        mime_type: 'text/html',
        filename: 'report.html',
        size_bytes: 42,
      }],
    });

    const filename = screen.getByRole('button', { name: /^report\.html$/ });
    const row = filename.closest('.bg-surface');
    expect(row).toHaveClass('text-foreground');
    expect(row).not.toHaveClass('bg-inset/40');
    expect(row).toContainElement(screen.getByRole('button', { name: 'Preview report.html' }));
    await fireEvent.click(screen.getByRole('button', { name: 'Preview report.html' }));

    const iframe = await screen.findByTitle('Artifact preview');
    expect(iframe.getAttribute('src')).toMatch(/^blob:/);
    expect(iframe).toHaveAttribute('sandbox', 'allow-scripts');
    expect(mocks.signedUrl).toHaveBeenCalledWith('att_html', 3600, 'view', expect.any(AbortSignal));
    expect(open).not.toHaveBeenCalled();
    open.mockRestore();
    view.unmount(); vi.unstubAllGlobals();
  });

  it('keeps showing live upload progress for a sent message until the upload finishes', async () => {
    uploads.state.set('loc-1', { upload_state: 'uploading', upload_progress: 0.2, upload_error: null });
    render(MessageAttachments, {
      attachments: [{
        artifact_id: 'local:loc-1',
        local_id: 'loc-1',
        kind: 'image',
        mime_type: 'image/png',
        filename: 'photo.png',
        size_bytes: 1000,
        url: 'blob:preview',
        // Snapshot taken at send time: stale progress.
        upload_state: 'uploading',
        upload_progress: 0,
      }],
    });

    expect(await screen.findByRole('status', { name: 'Uploading 20%' })).toBeTruthy();
    expect(mocks.signedUrl).not.toHaveBeenCalled();

    uploads.emit('loc-1', { upload_progress: 0.75 });
    expect(await screen.findByRole('status', { name: 'Uploading 75%' })).toBeTruthy();

    uploads.emit('loc-1', { upload_state: 'uploaded', upload_progress: 1, upload_error: null });
    await vi.waitFor(() => expect(screen.queryByRole('status')).toBeNull());
  });
});
