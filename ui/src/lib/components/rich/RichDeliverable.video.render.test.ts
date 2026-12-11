import { cleanup, render, screen, waitFor } from '@testing-library/svelte';
import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { afterEach, describe, expect, it } from 'vitest';
import RichDeliverable from './RichDeliverable.svelte';
import { parseVideoSource, videoEmbedUrl, videoWatchUrl } from '$lib/rich-video';

type Expected = { provider: string; id: string; hash: string | null; start: number | null; embed: string; watch: string } | null;
const cases = JSON.parse(
  readFileSync(resolve(process.cwd(), '../tests/fixtures/rich_video_sources.json'), 'utf8'),
) as { input: string; expected: Expected }[];

afterEach(cleanup);

describe('video sources', () => {
  it.each(cases)('parse %j like the server', ({ input, expected }) => {
    const source = parseVideoSource(input);
    if (expected === null) {
      expect(source).toBeNull();
      return;
    }
    expect(source).toEqual({ provider: expected.provider, id: expected.id, hash: expected.hash, start: expected.start });
    expect(videoEmbedUrl(source!)).toBe(expected.embed);
    expect(videoWatchUrl(source!)).toBe(expected.watch);
  });
});

const blocks = [
  { type: 'video', title: 'Day 1', video: 'https://youtu.be/dQw4w9WgXcQ', start: 42, caption: 'Washed **Kenya**' },
  { type: 'video', title: 'Day 2', video: 'https://vimeo.com/76979871', aspect_ratio: '4:3' },
  { type: 'video', title: 'Day 3', video: null },
];

describe('video block', () => {
  it('embeds privacy-enhanced players with a link to the provider', async () => {
    render(RichDeliverable, { props: { surface: 'standalone', payload: { title: 'Advent', blocks } } });
    await waitFor(() => expect(document.querySelectorAll('.rich-video iframe')).toHaveLength(2), { timeout: 15_000 });
    const [youtube, vimeo] = [...document.querySelectorAll<HTMLIFrameElement>('.rich-video iframe')];
    expect(youtube.src).toBe('https://www.youtube-nocookie.com/embed/dQw4w9WgXcQ?rel=0&start=42');
    expect(youtube.title).toBe('Day 1');
    expect(youtube.getAttribute('referrerpolicy')).toBe('strict-origin-when-cross-origin');
    expect(youtube.getAttribute('sandbox')?.split(' ')).not.toContain('allow-top-navigation');
    expect(vimeo.src).toBe('https://player.vimeo.com/video/76979871?dnt=1');
    expect(vimeo.parentElement?.style.aspectRatio).toBe('4 / 3');
    const watch = screen.getByRole('link', { name: 'Watch on YouTube' });
    expect(watch.getAttribute('href')).toBe('https://www.youtube.com/watch?v=dQw4w9WgXcQ&t=42s');
    expect(watch.getAttribute('rel')).toContain('noopener');
    expect(screen.getByText('Kenya').tagName).toBe('STRONG');
    // A block without a video is a quiet note, not an error.
    expect(screen.getByText('No video.')).toBeTruthy();
    expect(document.querySelector('[data-rich-block-error]')).toBeNull();
    // The first test pays the cold transform of the lazily loaded block.
  }, 20_000);

  it('shows only the link in offline copies, which cannot load a player', async () => {
    render(RichDeliverable, { props: { surface: 'standalone', exportMode: true, payload: { title: 'Advent', language: 'cs', blocks } } });
    await waitFor(() => expect(screen.getByRole('link', { name: 'Přehrát na Vimeo' })).toBeTruthy());
    expect(document.querySelector('.rich-video iframe')).toBeNull();
    expect(screen.getByRole('link', { name: 'Přehrát na YouTube' }).getAttribute('href'))
      .toBe('https://www.youtube.com/watch?v=dQw4w9WgXcQ&t=42s');
    expect(screen.getByText('Žádné video.')).toBeTruthy();
  });
});
