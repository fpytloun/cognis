<script lang="ts">
  import { renderInlineMarkdown, renderMarkdown } from '$lib/markdown';
  import { blockText, blockTitle, richMediaDisplayUrl, safeImageUrl, type RichBlock, type RichMediaUrlFor } from '$lib/rich-deliverable';
  import {
    parseVideoSource, videoEmbedUrl, videoEmptyNote, videoLinkLabel, videoProviderLabel, videoWatchUrl,
  } from '$lib/rich-video';
  import type { RichViewerContext } from '../viewer-context';

  /**
   * An embedded YouTube (privacy-enhanced) or Vimeo player. Offline copies cannot load a
   * player, so they show the thumbnail, if any, and a link, like the static exports.
   */
  let { block, mediaUrlFor, viewer }: {
    block: RichBlock; mediaUrlFor: RichMediaUrlFor; viewer: RichViewerContext | undefined;
  } = $props();

  // The same sandbox and features as a YouTube embed in Markdown, plus popups so the
  // player's own "watch on" link opens the provider in a new tab.
  const SANDBOX = 'allow-scripts allow-same-origin allow-presentation allow-popups allow-popups-to-escape-sandbox';
  const ALLOW = 'accelerometer; autoplay; clipboard-write; encrypted-media; gyroscope; picture-in-picture; web-share; fullscreen';

  const source = $derived(parseVideoSource(block.video));
  const start = $derived(typeof block.start === 'number' && Number.isInteger(block.start) && block.start >= 0 ? block.start : null);
  const title = $derived(blockTitle(block));
  const caption = $derived(blockText(block, 'caption'));
  const language = $derived(viewer?.language());
  const ratio = $derived(typeof block.aspect_ratio === 'string' && /^\d{1,2}:\d{1,2}$/.test(block.aspect_ratio)
    ? block.aspect_ratio.replace(':', ' / ') : '16 / 9');
  const media = $derived(block.media && typeof block.media === 'object' && !Array.isArray(block.media)
    ? block.media as Record<string, unknown> : {});
  const thumbnail = $derived.by(() => {
    const raw = media.src ?? (typeof media.key === 'string' ? mediaUrlFor(media.key) : undefined);
    return typeof raw === 'string' && raw ? safeImageUrl(raw) : '';
  });
</script>

<figure class="rich-video" data-rich-block-type="video" data-video-provider={source?.provider ?? null}>
  {#if title}<h4>{@html renderInlineMarkdown(title)}</h4>{/if}
  {#if !source}
    <p class="rich-video-empty" role="status">{videoEmptyNote(language)}</p>
  {:else if viewer?.exportMode}
    {#if thumbnail}
      <img class="rich-video-thumbnail" src={richMediaDisplayUrl(thumbnail, 1280)}
        alt={typeof media.alt === 'string' ? media.alt : ''} loading="lazy" decoding="async" />
    {/if}
    <p class="rich-video-link"><a href={videoWatchUrl(source, start)} target="_blank" rel="noopener noreferrer">{videoLinkLabel(source, language)}</a></p>
  {:else}
    <div class="rich-video-frame" style:aspect-ratio={ratio}>
      <!-- Keyed by URL: a param change replaces the player instead of navigating it. -->
      {#key videoEmbedUrl(source, start)}
        <iframe src={videoEmbedUrl(source, start)} title={title || `${videoProviderLabel(source)} video player`}
          loading="lazy" referrerpolicy="strict-origin-when-cross-origin" sandbox={SANDBOX} allow={ALLOW}
          allowfullscreen></iframe>
      {/key}
    </div>
    <p class="rich-video-link"><a href={videoWatchUrl(source, start)} target="_blank" rel="noopener noreferrer">{videoLinkLabel(source, language)}</a></p>
  {/if}
  {#if caption}<figcaption class="rich-markdown">{@html renderMarkdown(caption)}</figcaption>{/if}
</figure>

<style>
  .rich-video { display: grid; gap: var(--rich-space-2, .5rem); min-width: 0; margin: 0; }
  .rich-video-frame { position: relative; width: 100%; overflow: hidden; border-radius: var(--rich-radius-md, .5rem);
    background: var(--rich-surface-wash, transparent); }
  .rich-video-frame iframe { position: absolute; inset: 0; width: 100%; height: 100%; border: 0; }
  .rich-video-thumbnail { display: block; width: 100%; max-width: 42rem; height: auto; border-radius: var(--rich-radius-md, .5rem); }
  .rich-video-link, .rich-video-empty { margin: 0; font-size: var(--rich-fs-sm, .875rem); color: var(--rich-text-secondary); }
</style>
