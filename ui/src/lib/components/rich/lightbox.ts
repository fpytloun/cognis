import { mount, onDestroy, unmount } from 'svelte';

export interface LightboxImage {
  /** Image URL. Empty when `svg` carries the image. */
  src: string;
  /** Trusted, self-contained SVG markup that the viewer renders inline, so its text and styles survive. */
  svg?: string;
  alt: string;
  caption?: string;
  credit?: string;
  sourceUrl?: string;
}

export const LIGHTBOX_LOAD_ERROR = 'Image preview could not load. Reload the page to retry.';

export type OpenLightbox = (
  images: LightboxImage[],
  index: number,
  options?: { label?: string; returnFocus?: HTMLElement | null },
) => Promise<void>;

/** Bind the shared Rich image viewer to the calling component. Call during
 * component initialisation; the returned opener mounts the viewer over
 * `document.body`, and the viewer closes when the owning block is destroyed.
 * The viewer chunk loads on first use; a rejected import propagates so the
 * caller can keep its inline image and report {@link LIGHTBOX_LOAD_ERROR}. */
export function lightboxOwner(): OpenLightbox {
  let viewer: ReturnType<typeof mount> | null = null;
  let destroyed = false;
  const close = () => {
    if (viewer) void unmount(viewer);
    viewer = null;
  };
  onDestroy(() => {
    destroyed = true;
    close();
  });
  return async (images, index, options = {}) => {
    if (!images.length) return;
    const ImageViewer = (await import('./ImageViewer.svelte')).default;
    if (destroyed) return;
    close();
    const start = Math.min(Math.max(0, index), images.length - 1);
    viewer = mount(ImageViewer, {
      target: document.body,
      props: {
        images,
        index: start,
        label: options.label || images[start]?.alt || 'Image preview',
        returnFocus: options.returnFocus ?? null,
        onclose: close,
      },
    });
  };
}
