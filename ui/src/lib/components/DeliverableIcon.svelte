<script lang="ts">
  import type { Snippet } from 'svelte';
  // The same modules as RichIcon, so the icon set is bundled once.
  import { Activity, AlertTriangle, ArrowUpRight, Calendar, Check, Clock, ExternalLink, Info, TrendingDown, TrendingUp } from 'lucide-svelte';
  import { apiUrl } from '$lib/config';
  import { richMediaDisplayUrl } from '$lib/rich-deliverable';
  import type { DeliverableIcon } from '$lib/types/api';

  /**
   * A deliverable's identity icon in a fixed rounded square. The fallback (the
   * type icon) holds the space until an image loads and returns if it fails, so
   * nothing around it moves. Images render only as `<img>`: SVG never runs.
   */
  let { icon = null, src = '', size = 'inline', accessorConversationId = '', fallback, class: className = '' }: {
    icon?: DeliverableIcon | null;
    /** An already-authorized image URL (the viewer resolves it from the payload). */
    src?: string;
    /** `fill` takes the size and shape of an existing square, such as the Library thumbnail. */
    size?: 'inline' | 'card' | 'fill';
    accessorConversationId?: string;
    fallback?: Snippet;
    class?: string;
  } = $props();

  const named = {
    activity: Activity, alert: AlertTriangle, arrow_up_right: ArrowUpRight, calendar: Calendar, check: Check,
    clock: Clock, external: ExternalLink, info: Info, trend_down: TrendingDown, trend_up: TrendingUp,
  } as const;
  const Named = $derived(icon?.kind === 'name' && icon.name && icon.name in named ? named[icon.name as keyof typeof named] : null);
  // A resolved media URL from the hosting surface: the app or API origin, or the
  // sanitized data URLs an offline export embeds. Nothing else may load.
  function trustedSource(value: string): boolean {
    if (/^data:image\/(?:png|jpeg|webp|svg\+xml)[;,]/i.test(value)) return true;
    try {
      const origin = new URL(value, location.href).origin;
      return origin === location.origin || origin === new URL(apiUrl('/'), location.href).origin;
    } catch {
      return false;
    }
  }
  const imageUrl = $derived.by(() => {
    if (src) return trustedSource(src) ? richMediaDisplayUrl(src, 160) : '';
    if (icon?.kind !== 'image' || !icon.url?.startsWith('/api/v1/deliverables/')) return '';
    const url = accessorConversationId
      ? `${icon.url}${icon.url.includes('?') ? '&' : '?'}accessor_conversation_id=${encodeURIComponent(accessorConversationId)}`
      : icon.url;
    return apiUrl(url);
  });
  const label = $derived(icon?.alt?.trim() || '');
  let failed = $state<string | null>(null);
  let loaded = $state<string | null>(null);
  const showImage = $derived(Boolean(imageUrl) && failed !== imageUrl);
  const pixels = $derived(size === 'inline' ? 22 : 44);
</script>

<span class={`deliverable-icon deliverable-icon-${size} ${className}`} data-testid="deliverable-icon"
  style={icon?.accent ? `--icon-accent:${icon.accent}` : undefined} data-accent={icon?.accent ? '' : undefined}
  data-icon-state={Named ? 'named' : showImage ? (loaded === imageUrl ? 'image' : 'loading') : 'fallback'}
  role={label && (Named || loaded === imageUrl) ? 'img' : undefined} aria-label={label && (Named || loaded === imageUrl) ? label : undefined}>
  {#if Named}
    <Named size={size === 'inline' ? 15 : 22} strokeWidth={2} aria-hidden="true" />
  {:else}
    {#if fallback && loaded !== imageUrl}{@render fallback()}{/if}
    {#if showImage}
      <img src={imageUrl} alt="" width={pixels} height={pixels} decoding="async" draggable="false"
        class:visible={loaded === imageUrl} data-testid="deliverable-icon-image"
        onload={() => { loaded = imageUrl; }} onerror={() => { failed = imageUrl; }} />
    {/if}
  {/if}
</span>

<style>
  .deliverable-icon {
    position: relative;
    display: inline-flex;
    flex: 0 0 auto;
    align-items: center;
    justify-content: center;
    overflow: hidden;
    color: var(--rich-accent-soft, rgb(var(--color-accent)));
    vertical-align: middle;
  }
  /* 21/42 px at the app's 14 px root, 24/48 px on 16 px standalone pages. */
  .deliverable-icon-inline { width: 1.5rem; height: 1.5rem; border-radius: .375rem; }
  .deliverable-icon-card { width: 3rem; height: 3rem; border-radius: .5rem; }
  .deliverable-icon-fill { width: 100%; height: 100%; border-radius: inherit; }
  .deliverable-icon[data-icon-state='named'] {
    background: color-mix(in srgb, var(--icon-accent, var(--rich-accent, rgb(var(--color-accent)))) 12%, transparent);
  }
  .deliverable-icon[data-accent]::after { content: ''; position: absolute; inset: auto 0 0; height: 3px; background: var(--icon-accent); }
  img {
    position: absolute;
    inset: 0;
    width: 100%;
    height: 100%;
    object-fit: cover;
    opacity: 0;
    transition: opacity .15s ease-out;
  }
  img.visible { opacity: 1; }
</style>
