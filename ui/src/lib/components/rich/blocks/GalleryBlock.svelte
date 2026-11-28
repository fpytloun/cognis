<script lang="ts">
  import { renderInlineMarkdown } from '$lib/markdown';
  import {
    blockChildren, blockText, blockTitle, richMediaDisplayUrl, safeImageUrl, safeUrl, type RichBlock, type RichMediaUrlFor,
  } from '$lib/rich-deliverable';
  import { LIGHTBOX_LOAD_ERROR, lightboxOwner, type LightboxImage } from '../lightbox';
  import type { Component } from 'svelte';
  const openLightbox = lightboxOwner();

  const text = (value: unknown): string => typeof value === 'string' ? value : '';

  // The image a gallery figure displays, with its caption and provenance.
  function figureImage(figure: RichBlock): LightboxImage | null {
    const media = figure.media && typeof figure.media === 'object' && !Array.isArray(figure.media)
      ? figure.media as Record<string, unknown> : {};
    const key = text(media.key);
    const source = figure.src ?? figure.url ?? media.src ?? (key ? mediaUrlFor(key) : undefined);
    const src = typeof source === 'string' && source ? safeImageUrl(source) : '';
    if (!src) return null;
    return {
      src,
      alt: blockText(figure, 'alt') || text(media.alt),
      caption: blockText(figure, 'caption') || blockTitle(figure) || undefined,
      credit: blockText(figure, 'source') || blockText(figure, 'source_label') || text(media.credit)
        || text(media.source) || text(media.source_label) || undefined,
      sourceUrl: safeUrl(figure.source_url ?? media.source_url) || undefined,
    };
  }

  export let block: RichBlock;
  export let sources: Record<string, unknown>[] = [];
  export let mediaUrlFor: RichMediaUrlFor = () => '';
  // RichBlockView for non-figure items, passed in so this lazily loaded block
  // does not import its parent back into a separate chunk.
  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  export let blockView: Component<any> | null = null;
  let previewError = '';

  // Gallery items default to figures when the author omits their type.
  let children: RichBlock[] = [];
  $: children = blockChildren(block).map((child) => ({ ...child, type: String(child.type ?? child.kind ?? 'figure') }));
  $: items = children.map((child) => ({
    child,
    image: child.type === 'figure' ? figureImage(child) : null,
  }));
  $: images = items.flatMap((item) => item.image ? [item.image] : []);

  async function open(image: LightboxImage, event: Event) {
    previewError = '';
    try {
      await openLightbox(images, images.indexOf(image), {
        label: blockTitle(block) || image.caption || image.alt || 'Image preview',
        returnFocus: event.currentTarget as HTMLElement,
      });
    } catch {
      previewError = LIGHTBOX_LOAD_ERROR;
    }
  }
</script>

<section class="rich-gallery" data-rich-block-type="gallery" aria-label={blockTitle(block) || 'Gallery'}>
  {#if blockTitle(block)}<h4>{@html renderInlineMarkdown(blockTitle(block))}</h4>{/if}
  <ul class="rich-gallery-track">
    {#each items as { child, image }, index (index)}
      <li class="rich-gallery-item">
        {#if image}
          <figure class="rich-gallery-figure">
            <a class="rich-gallery-open" href={image.src} aria-label={`Enlarge image: ${image.alt || image.caption || 'Image'}`} on:click|preventDefault={(event) => open(image, event)}>
              <img src={richMediaDisplayUrl(image.src, 960)} alt={image.alt} loading="lazy" decoding="async" />
            </a>
            {#if blockText(child, 'caption') || blockTitle(child) || child.__figure_number}
              <figcaption>
                {#if child.__figure_number}<strong>Figure {String(child.__figure_number)}.</strong>{' '}{/if}{@html renderInlineMarkdown(blockText(child, 'caption') || blockTitle(child))}
              </figcaption>
            {/if}
          </figure>
        {:else}
          <svelte:component this={blockView} block={child} {sources} {mediaUrlFor} />
        {/if}
      </li>
    {/each}
  </ul>
  {#if previewError}<p role="status">{previewError}</p>{/if}
</section>

<style>
  /* A responsive thumbnail grid on wide screens and a horizontal swipe strip
     with snap points on phones. Every image opens the shared viewer, which
     pages through the whole gallery. */
  .rich-gallery { min-width: 0; max-width: 100%; }
  .rich-gallery > h4 { margin: 0 0 var(--rich-space-3); }
  .rich-gallery-track {
    display: grid; grid-template-columns: repeat(auto-fill, minmax(min(100%, 12rem), 1fr));
    gap: var(--rich-space-3); margin: 0; padding: 0; list-style: none;
  }
  .rich-gallery-item { min-width: 0; }
  .rich-gallery-figure { margin: 0; }
  .rich-gallery-open {
    display: grid; place-items: center; min-height: 6rem; overflow: hidden; border: 1px solid var(--rich-line);
    border-radius: var(--rich-radius-md); background: var(--rich-surface-wash); cursor: zoom-in;
  }
  .rich-gallery-open:focus-visible { outline: 2px solid var(--rich-accent); outline-offset: 2px; }
  /* Thumbnails keep their intrinsic size and ratio; the viewer shows full size. */
  .rich-gallery-open img { display: block; width: auto; height: auto; max-width: 100%; max-height: 16rem; }
  .rich-gallery-figure figcaption {
    margin-top: var(--rich-space-2); color: var(--rich-text-secondary); font-size: var(--rich-fs-sm); line-height: var(--rich-lh-snug);
  }
  @media (max-width: 640px) {
    .rich-gallery-track {
      display: flex; overflow-x: auto; overscroll-behavior-x: contain; scroll-snap-type: x mandatory; scrollbar-width: none;
    }
    .rich-gallery-track::-webkit-scrollbar { display: none; }
    .rich-gallery-item { flex: 0 0 82%; scroll-snap-align: start; }
  }
</style>
