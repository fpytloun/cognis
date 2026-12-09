import { getContext, setContext } from 'svelte';
import { CONTENT_IMAGE_ATTR } from '$lib/markdown';

/** Resolves a stored file ID to an image URL the current reader may load. */
export type ContentImageResolver = (id: string, signal: AbortSignal) => Promise<string>;

/**
 * The app injects the resolver (the reader's signed URLs); portable exports such as
 * the standalone viewer never import the SPA API client and keep the alt text.
 */
export const CONTENT_IMAGE_RESOLVER_CONTEXT = Symbol('content-image-resolver');

const contentImageId = /^(?:art|att|img)_[0-9a-f]{32}$/;

export function provideContentImageResolver(resolver: ContentImageResolver): void {
  setContext(CONTENT_IMAGE_RESOLVER_CONTEXT, resolver);
}

export function contentImageResolver(): ContentImageResolver | undefined {
  return getContext<ContentImageResolver | undefined>(CONTENT_IMAGE_RESOLVER_CONTEXT);
}

export interface ContentImagesOptions {
  /** The rendered HTML, so a re-render hydrates its new placeholders. */
  html?: string | null;
  resolve?: ContentImageResolver;
  /** Called with the file IDs whose inline image has loaded, whenever that set changes. */
  onShown?: (ids: Set<string>) => void;
}

/**
 * Loads the inline images rendered Markdown names by file ID (`![alt](art_…)`).
 *
 * Each placeholder becomes an image once the resolver returns a URL; without a
 * resolver, or when the reader cannot open the file, the alt text stays.
 */
export function contentImages(root: HTMLElement, options: ContentImagesOptions = {}) {
  let controller = new AbortController();
  let current = options;
  let reported = '';

  function report(): void {
    const ids = new Set<string>();
    for (const image of root.querySelectorAll<HTMLImageElement>(`img[${CONTENT_IMAGE_ATTR}][data-state="shown"]`)) {
      ids.add(image.getAttribute(CONTENT_IMAGE_ATTR)!);
    }
    const key = [...ids].sort().join(',');
    if (key === reported) return;
    reported = key;
    current.onShown?.(ids);
  }

  function hydrate(): void {
    controller.abort();
    controller = new AbortController();
    const { signal } = controller;
    report();
    const resolve = current.resolve;
    if (!resolve) return;
    for (const placeholder of root.querySelectorAll<HTMLElement>(`span[${CONTENT_IMAGE_ATTR}]`)) {
      const id = placeholder.getAttribute(CONTENT_IMAGE_ATTR) ?? '';
      if (!contentImageId.test(id) || placeholder.dataset.state === 'unavailable') continue;
      const unavailable = () => { placeholder.dataset.state = 'unavailable'; };
      const alt = placeholder.dataset.alt ?? placeholder.textContent ?? '';
      resolve(id, signal).then(
        (url) => {
          if (signal.aborted || !placeholder.isConnected) return;
          const image = document.createElement('img');
          image.className = 'markdown-content-image';
          image.setAttribute(CONTENT_IMAGE_ATTR, id);
          image.alt = alt;
          image.decoding = 'async';
          image.addEventListener('load', () => {
            image.dataset.state = 'shown';
            report();
          }, { once: true });
          image.addEventListener('error', () => {
            unavailable();
            image.replaceWith(placeholder);
            report();
          }, { once: true });
          image.src = url;
          placeholder.replaceWith(image);
        },
        () => {
          if (!signal.aborted) unavailable();
        },
      );
    }
  }

  hydrate();
  return {
    update(next: ContentImagesOptions = {}): void {
      current = next;
      hydrate();
    },
    destroy(): void {
      controller.abort();
    },
  };
}
