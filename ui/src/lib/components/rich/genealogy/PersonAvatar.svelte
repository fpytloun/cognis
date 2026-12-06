<script lang="ts">
  import type { RichMediaUrlFor, RichMediaWidth } from '$lib/rich-deliverable';
  import { cropLayout, cropMediaWidth, cropRegion } from '../image-crop';
  import { photoUrl } from './genealogy';

  /**
   * A person's photo in a square: its `crop` (percent of the photo) when given, else the
   * photo's upper middle; a neutral silhouette when there is no photo.
   */
  let { photo = '', crop = null, gender = '', size = 48, width = 160, mediaUrlFor, round = false, label = '' }: {
    photo?: string; crop?: unknown; gender?: string; size?: number; width?: RichMediaWidth; mediaUrlFor: RichMediaUrlFor;
    round?: boolean; label?: string;
  } = $props();
  let failed = $state(false);
  let natural = $state<{ width: number; height: number } | null>(null);
  const region = $derived(cropRegion(crop));
  const src = $derived(photo ? photoUrl(photo, mediaUrlFor, cropMediaWidth(region, size, width)) : '');
  // The crop is placed from the loaded image's proportions, so it stays hidden until then.
  const layout = $derived(region && natural ? cropLayout(region, natural.width, natural.height) : null);
  $effect(() => { void src; failed = false; natural = null; });
</script>

<span class="genealogy-avatar" class:round data-gender={gender || undefined} style:--avatar-size={`${size}px`}
  role={label ? 'img' : undefined} aria-label={label || undefined} aria-hidden={label ? undefined : 'true'}>
  {#if src && !failed}
    <img {src} alt="" loading="lazy" decoding="async" class:cropped={!!region} class:pending={!!region && !layout}
      style:width={layout ? `${layout.width}%` : undefined} style:height={layout ? `${layout.height}%` : undefined}
      style:left={layout ? `${layout.left}%` : undefined} style:top={layout ? `${layout.top}%` : undefined}
      onload={(event) => { const image = event.currentTarget as HTMLImageElement; natural = { width: image.naturalWidth, height: image.naturalHeight }; }}
      onerror={() => failed = true} />
  {:else}
    <svg viewBox="0 0 48 48" aria-hidden="true" focusable="false">
      <circle cx="24" cy="18" r="9" />
      <path d="M8 46c0-9.4 7.2-16 16-16s16 6.6 16 16z" />
      {#if gender === 'F'}<path class="hair" d="M14 21c0-8 4.5-13 10-13s10 5 10 13c0 5-1.5 8-3 9.5 0-4-1-7-2-8.5-1.5 1.5-3.2 2-5 2s-3.5-.5-5-2c-1 1.5-2 4.5-2 8.5-1.5-1.5-3-4.5-3-9.5z" />{/if}
    </svg>
  {/if}
</span>

<style>
  .genealogy-avatar {
    position: relative; display: inline-grid; flex: none; place-items: center; width: var(--avatar-size); height: var(--avatar-size);
    overflow: hidden; border-radius: var(--rich-radius-md, .5rem); background: var(--rich-surface-wash-deep, var(--rich-surface-wash));
    color: var(--rich-muted);
  }
  .genealogy-avatar.round { border-radius: 50%; }
  .genealogy-avatar img { display: block; width: 100%; height: 100%; object-fit: cover; object-position: 50% 22%; }
  .genealogy-avatar img.cropped { position: absolute; max-width: none; object-fit: fill; }
  .genealogy-avatar img.pending { visibility: hidden; }
  .genealogy-avatar svg { width: 78%; height: 78%; margin-top: 22%; fill: currentColor; opacity: .55; }
  .genealogy-avatar svg .hair { opacity: .7; }
</style>
