// Loaded only by documents that can have an accent: the hue tokens' theme renditions, the accent rules,
// and the logic that resolves and applies the accent, so the chat's critical path carries none of it.
import { CHART_HUE_TOKENS } from '$lib/rich-chart-colors';
import './rich-chart-hues.css';
import './rich-accent.css';

const HEX = /^#[0-9a-fA-F]{6}$/;
const isToken = (value: unknown): value is string => (CHART_HUE_TOKENS as readonly string[]).includes(value as string);

/** `viewer_identity.accent`, else the hue the server derived from an image icon at write time; "none" turns it off. */
function resolveAccent(identity: Record<string, unknown>, manifest?: Record<string, Record<string, unknown>>): string | null {
  const accent = identity.accent;
  if (accent === 'none') return null;
  if (isToken(accent) || (typeof accent === 'string' && HEX.test(accent))) return accent;
  const icon = identity.icon as { key?: unknown } | undefined;
  const derived = typeof icon?.key === 'string' ? manifest?.[icon.key]?.dominant_hue : undefined;
  return isToken(derived) ? derived : null;
}

/**
 * Marks viewer roots with their document's accent. The hue tokens hold RGB channels that each theme renders
 * in its own shade, so a token becomes `rgb(var(--chart-hue-<token>))`; an exact colour renders as written.
 */
export function applyAccent(roots: (HTMLElement | null | undefined | false)[], identity: Record<string, unknown>, manifest?: Record<string, Record<string, unknown>>) {
  const accent = resolveAccent(identity, manifest);
  for (const root of roots) {
    if (!root) continue;
    if (accent) root.setAttribute('data-doc-accent', identity.header === 'plain' ? 'plain' : 'tint');
    else root.removeAttribute('data-doc-accent');
    root.style.setProperty('--doc-accent', accent && (HEX.test(accent) ? accent : `rgb(var(--chart-hue-${accent}))`) || '');
  }
}
