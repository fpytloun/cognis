import { cleanup, render, screen, waitFor } from '@testing-library/svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import ChatMessage from './ChatMessage.svelte';
import { renderMarkdown } from '$lib/markdown';
import { CONTENT_IMAGE_RESOLVER_CONTEXT, type ContentImageResolver } from '$lib/content-images';
import type { MessageTimelineItem } from '$lib/timeline-render-model';

const resolve = vi.fn<ContentImageResolver>();
const context = new Map([[CONTENT_IMAGE_RESOLVER_CONTEXT, resolve]]);
// The attachment list signs its own thumbnails.
vi.mock('$lib/attachments/signed-urls', () => ({
  signedArtifactUrl: async (id: string) => `https://files.example.test/${id}.png`,
}));

const qr = `art_${'a'.repeat(32)}`;
const invoice = `art_${'b'.repeat(32)}`;
const chart = `art_${'c'.repeat(32)}`;
const content = `Zaplať prosím zálohu.\n\n![QR Platba](${qr})\n\nFaktura je v příloze.`;

function message(): MessageTimelineItem {
  return {
    id: 'msg-inline-image', kind: 'message', sessionId: 'sess_inline', role: 'assistant',
    content, html: renderMarkdown(content), seq: 1, timestamp: null,
    attachments: [
      { artifact_id: qr, kind: 'image', mime_type: 'image/png', filename: 'qr-platba.png', size_bytes: 512 },
      { artifact_id: invoice, kind: 'file', mime_type: 'application/pdf', filename: 'faktura.pdf', size_bytes: 2048 },
      { artifact_id: chart, kind: 'image', mime_type: 'image/png', filename: 'graf.png', size_bytes: 1024 },
    ],
  };
}

afterEach(() => cleanup());
beforeEach(() => {
  resolve.mockReset().mockImplementation(async (id: string) => `https://files.example.test/${id}.png`);
});

describe('chat message images referenced by file ID', () => {
  it('shows the referenced image where the text names it and lists it only once', async () => {
    const view = render(ChatMessage, { props: { item: message() }, context });

    const inline = await screen.findByRole('img', { name: 'QR Platba' });
    expect(inline).toHaveAttribute('src', `https://files.example.test/${qr}.png`);
    // Listed until the inline image has actually loaded.
    expect(await screen.findByRole('button', { name: 'View qr-platba.png' })).toBeInTheDocument();
    inline.dispatchEvent(new Event('load'));
    // In reading order the image sits between the two paragraphs it was written between.
    const markdown = view.container.querySelector('.chat-markdown');
    expect(markdown?.textContent).toMatch(/Zaplať prosím zálohu\.\s*Faktura je v příloze\./);
    expect(markdown?.contains(inline)).toBe(true);

    // Only the attachments the text does not show stay in the attachment list.
    await waitFor(() => expect(screen.queryByRole('button', { name: 'View qr-platba.png' })).not.toBeInTheDocument());
    expect(await screen.findByRole('button', { name: 'View graf.png' })).toBeInTheDocument();
    expect(screen.getByText('faktura.pdf')).toBeInTheDocument();
  });

  it('keeps the alt text when the reader cannot open the file', async () => {
    resolve.mockRejectedValue(new Error('Artifact not found'));
    const view = render(ChatMessage, { props: { item: message() }, context });

    await waitFor(() => expect(resolve).toHaveBeenCalled());
    expect(view.container.querySelector('.chat-markdown')).toHaveTextContent('QR Platba');
    expect(view.container.querySelector('.chat-markdown img')).toBeNull();
    expect(await screen.findByRole('button', { name: 'View qr-platba.png' })).toBeInTheDocument();
  });

  it('falls back to the alt text and the attachment when the image does not load', async () => {
    const view = render(ChatMessage, { props: { item: message() }, context });

    const inline = await screen.findByRole('img', { name: 'QR Platba' });
    inline.dispatchEvent(new Event('error'));

    await waitFor(() => expect(view.container.querySelector('.chat-markdown img')).toBeNull());
    expect(view.container.querySelector('.chat-markdown')).toHaveTextContent('QR Platba');
    expect(await screen.findByRole('button', { name: 'View qr-platba.png' })).toBeInTheDocument();
  });

  it('ignores a signed URL that arrives after the message changed', async () => {
    let release: (url: string) => void = () => {};
    resolve.mockImplementationOnce(() => new Promise<string>((done) => { release = done; }));
    const item = message();
    const view = render(ChatMessage, { props: { item }, context });
    await waitFor(() => expect(resolve).toHaveBeenCalledTimes(1));

    const text = 'Platba je hotová.';
    await view.rerender({ item: { ...item, content: text, html: renderMarkdown(text) } });
    release(`https://files.example.test/${qr}.png`);

    await waitFor(() => expect(view.container.querySelector('.chat-markdown')).toHaveTextContent(text));
    expect(view.container.querySelector('.chat-markdown img')).toBeNull();
    expect(await screen.findByRole('button', { name: 'View qr-platba.png' })).toBeInTheDocument();
  });

  it('keeps the image in the attachment list where the host cannot show it inline', async () => {
    const view = render(ChatMessage, { props: { item: message() } });

    expect(await screen.findByRole('button', { name: 'View qr-platba.png' })).toBeInTheDocument();
    expect(view.container.querySelector('.chat-markdown')).toHaveTextContent('QR Platba');
    expect(resolve).not.toHaveBeenCalled();
  });
});
