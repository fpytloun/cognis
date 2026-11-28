import { afterEach, describe, expect, it } from 'vitest';
import { renderMarkdown } from '$lib/markdown';
import { textDigest } from '$lib/feedback/annotations/digest';
import { resolveAnchorRange } from './range';
import type { SideThreadAnchor } from './types';

const text = '# Plan\n\nRoll out to **staging** first, then production.\n\nKeep approval separate.';
afterEach(() => document.body.replaceChildren());

async function anchorFor(quote: string, source = text): Promise<SideThreadAnchor> {
  const start = source.indexOf(quote);
  return { source_item_id: 'm1', source_event_id: null, field_path: ['content'], start, end: start + quote.length,
    text_digest: await textDigest(source) };
}
function mount(source = text) {
  const root = document.createElement('div');
  root.innerHTML = renderMarkdown(source);
  document.body.append(root);
  return root;
}

describe('resolveAnchorRange', () => {
  it('finds the rendered text of a source range, across inline markup', async () => {
    const range = await resolveAnchorRange(mount(), text, await anchorFor('Roll out to **staging** first'));
    expect(range?.toString()).toBe('Roll out to staging first');
  });

  it('finds a plain paragraph range', async () => {
    const range = await resolveAnchorRange(mount(), text, await anchorFor('Keep approval separate.'));
    expect(range?.toString()).toBe('Keep approval separate.');
  });

  it('returns null when the message text is not the text the anchor was made on', async () => {
    const anchor = await anchorFor('Keep approval separate.');
    const edited = text.replace('Keep', 'Hold');
    expect(await resolveAnchorRange(mount(edited), edited, anchor)).toBeNull();
  });

  it('returns null when the rendered DOM does not match the source', async () => {
    const root = mount();
    root.append(' extra');
    expect(await resolveAnchorRange(root, text, await anchorFor('Keep approval separate.'))).toBeNull();
  });
});
