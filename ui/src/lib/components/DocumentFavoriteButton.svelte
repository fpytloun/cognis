<script lang="ts">
  import Star from 'lucide-svelte/icons/star';
  import { auth } from '$lib/stores/auth';
  import { favoriteItems, favoriteKey, loadFavorite, saveFavorite } from '$lib/document-favorites';
  import type { LibraryItem, LibraryKind } from '$lib/library';
  import Button from '$lib/components/ui/Button.svelte';
  import { cn } from '$lib/utils';
  import './rich/document-actions.css';
  /** `compact` is the unframed list-row star. */
  let { kind, id, initial, showLabel = false, compact = false }: { kind: LibraryKind; id: string; initial?: LibraryItem; showLabel?: boolean; compact?: boolean } = $props();
  let busy = $state(false);
  let error = $state('');
  const item = $derived($favoriteItems[favoriteKey(kind, id)]);
  // A primitive: session refreshes publish a new auth state for the same user.
  const userEmail = $derived($auth.user?.email ?? null);
  $effect(() => {
    if (!userEmail) return;
    const currentKind = kind, currentId = id, seed = initial;
    let cancelled = false;
    error = '';
    void loadFavorite(currentKind, currentId, seed).catch(() => { if (!cancelled) error = 'Could not load favorite state. Click to retry.'; });
    return () => { cancelled = true; };
  });
  async function toggle() {
    busy = true; error = '';
    try {
      if (!item) await loadFavorite(kind, id, initial, true);
      else await saveFavorite(kind, id, !item.is_favorite);
    } catch { error = 'Could not update favorite. Please retry.'; }
    finally { busy = false; }
  }
</script>
{#if $auth.user?.email}
  <!-- Labelled, it is a row of the surrounding ⋯ menu; only the icon form owns the header frame. -->
  <Button variant="ghost" size={showLabel ? 'sm' : 'icon'}
    class={cn('document-favorite-action', !showLabel && !compact && 'document-icon-action',
      compact && 'h-7 w-7 min-h-0 rounded-md hover:text-foreground md:h-7 md:w-7', item?.is_favorite && 'favorite')}
    aria-label={item?.is_favorite ? 'Remove from favorites' : 'Add to favorites'}
    aria-pressed={item?.is_favorite ?? false} disabled={busy || (!item && !error)}
    title={error || (item?.is_favorite ? 'Remove from favorites' : 'Add to favorites')} onclick={toggle}>
    <Star size={compact ? 16 : 18} fill={item?.is_favorite ? 'currentColor' : 'none'} aria-hidden="true" />
    {#if showLabel}<span>{item?.is_favorite ? 'Remove from favorites' : 'Add to favorites'}</span>{/if}
  </Button>
  {#if error}<span role="status" class="sr-only">{error}</span>{/if}
{/if}
<style>
  :global(.document-favorite-action.favorite) { color: rgb(var(--color-orange-tone)); }
  :global(.document-favorite-action svg) { flex: none; }
  :global(.document-favorite-action:focus-visible) {
    outline: 2px solid var(--rich-accent, rgb(var(--color-accent))); outline-offset: 2px;
  }
  :global(.document-favorite-action:disabled) { opacity: .45; cursor: default; }
  @media (prefers-reduced-motion: reduce) {
    :global(.document-favorite-action) { transition: none; }
  }
</style>
