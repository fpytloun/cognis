<script lang="ts">
  import { onDestroy } from 'svelte';
  import { api, ApiError } from '$lib/api/client';
  import TrashedResourceNotice from './TrashedResourceNotice.svelte';
  import BlockingDialog from '$lib/components/ui/BlockingDialog.svelte';
  import ResourceReader from './ResourceReader.svelte';
  import { readerPresentation, type LibraryItem, type LibraryKind } from '$lib/library';

  let { kind, ref, onClose, onChanged, onTrashed }: {
    kind: LibraryKind; ref: string; onClose: () => void; onChanged?: (item: LibraryItem) => void; onTrashed?: () => void;
  } = $props();
  let item = $state<LibraryItem | null>(null);
  let error = $state('');
  let trashed = $state<ApiError | null>(null);
  let retry = $state(0);
  let dirty = $state(false);
  let busy = $state(false);
  // The fullscreen reader has no dialog frame to hand focus back, so the opener is restored here.
  const opener = typeof document !== 'undefined' && document.activeElement instanceof HTMLElement ? document.activeElement : null;
  onDestroy(() => { if (opener?.isConnected) queueMicrotask(() => opener.focus({ preventScroll: true })); });
  const presentation = $derived(item ? readerPresentation(item) : 'content');
  function close() { if (!busy && (!dirty || confirm('Discard unsaved artifact changes?'))) onClose(); }
  $effect(() => {
    const id = ref;
    const type = kind;
    void retry;
    let cancelled = false;
    item = null; error = ''; trashed = null;
    void api.library.item(type, id).then((value) => {
      if (!cancelled) item = value;
    }).catch((caught) => {
      if (cancelled) return;
      if (caught instanceof ApiError && caught.code === 'in_trash') trashed = caught;
      else error = caught instanceof Error ? caught.message : 'Resource unavailable.';
    });
    return () => { cancelled = true; };
  });
</script>

{#snippet reader(loaded: LibraryItem, fullscreen: boolean)}
  {#key loaded.id}<ResourceReader item={loaded} {fullscreen} onClose={close} {onTrashed} onDirtyChange={(value) => { dirty = value; }} onBusyChange={(value) => { busy = value; }} onRevision={(updated) => { item = updated; onChanged?.(updated); }} />{/key}
{/snippet}

{#if item && presentation === 'fullscreen'}
  <!-- A Rich document is an app: its reader paints the whole screen itself, with no frame and no backdrop. -->
  <div class="contents" data-testid="library-resource-modal" data-presentation="fullscreen">{@render reader(item, true)}</div>
{:else}
<BlockingDialog label={item?.title || 'Resource'} onClose={close} backdropDismissible={!dirty} dismissible={!busy}
  panelClass={`${presentation === 'reading' ? 'w-[min(96vw,60rem)]' : 'w-[min(96vw,1480px)]'} max-w-none h-[90dvh] max-sm:h-full max-sm:w-full max-sm:rounded-2xl`} bodyClass="!p-0 !overflow-hidden"
  viewportClass="max-sm:px-[max(.375rem,env(safe-area-inset-left))] max-sm:pr-[max(.375rem,env(safe-area-inset-right))] [--resource-modal-gap:1rem] max-sm:[--resource-modal-gap:.375rem]"
  viewportStyle="padding-top: calc(var(--app-shell-top-offset, 0px) + env(safe-area-inset-top) + var(--resource-modal-gap)); padding-bottom: calc(var(--app-shell-bottom-offset, 0px) + var(--app-safe-area-bottom) + var(--resource-modal-gap));">
  <div class="h-full min-h-0" data-testid="library-resource-modal" data-presentation={presentation}>
    {#if item}
      {@render reader(item, false)}
    {:else if trashed}
      <TrashedResourceNotice error={trashed} onRestored={() => { retry += 1; }} />
    {:else if error}
      <div role="alert"><p class="text-danger">{error}</p><button class="min-h-11 text-accent" onclick={() => retry++}>Retry</button></div>
    {:else}<p role="status" class="text-sm text-muted">Loading resource…</p>{/if}
  </div>
</BlockingDialog>
{/if}
