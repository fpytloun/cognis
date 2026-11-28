import { mapRenderedMarkdown } from '$lib/markdown';
import { canonicalText } from '$lib/feedback/annotations/text';
import { textDigest } from '$lib/feedback/annotations/digest';
import { bodyText, sourceRange } from '$lib/feedback/chat-text-adapter';
import type { SideThreadAnchor } from './types';

/**
 * The rendered range an Explain anchor points at, or null when the message no longer
 * matches the text the anchor was made on or generated content crosses the range.
 */
export async function resolveAnchorRange(root: HTMLElement, text: string, anchor: SideThreadAnchor): Promise<Range | null> {
  const source = canonicalText(text);
  if (anchor.end > source.length || anchor.start >= anchor.end) return null;
  if (await textDigest(source) !== anchor.text_digest) return null;
  const mapped = await mapRenderedMarkdown(source);
  if (!root.isConnected || bodyText(root) !== mapped.text) return null;
  return sourceRange(root, mapped, anchor.start, anchor.end);
}
