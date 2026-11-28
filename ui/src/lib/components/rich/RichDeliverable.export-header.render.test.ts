import { cleanup, render, screen } from '@testing-library/svelte';
import { afterEach, beforeAll, describe, expect, it } from 'vitest';
import RichDeliverable from './RichDeliverable.svelte';

const sections = Array.from({ length: 8 }, (_, index) => ({ type: 'markdown', content: `## Section ${index + 1}\n\nText of section ${index + 1}.` }));

// The header loads lazily after the first paint; preload it so the render waits on the component, not the module graph.
beforeAll(async () => {
  await import('../document/DocumentToolbar.svelte');
  await import('../ui/Button.svelte');
});

afterEach(() => cleanup());

describe('static export header', () => {
  it('keeps navigation but shows none of the live document controls', async () => {
    render(RichDeliverable, { props: {
      surface: 'standalone', exportMode: true, title: 'Report',
      payload: { title: 'Report', metadata: { toc: true }, blocks: [{ type: 'markdown', content: '# Report' }, ...sections] },
    } });
    expect(await screen.findByText('Text of section 1.')).toBeTruthy();
    expect(await screen.findByRole('button', { name: /table of contents/i }, { timeout: 5000 })).toBeTruthy();
    for (const name of ['Open fullscreen', 'Search in document', 'Close']) {
      expect(screen.queryByRole('button', { name }), name).toBeNull();
    }
    expect(screen.queryByLabelText('More document actions')).toBeNull();
    expect(screen.queryByRole('navigation', { name: 'Document actions' })).toBeNull();
  }, 20_000);
});
