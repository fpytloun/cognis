<script lang="ts">
  import { api, ApiError } from '$lib/api/client';
  import Button from '$lib/components/ui/Button.svelte';
  import TrashedResourceNotice from '$lib/components/library/TrashedResourceNotice.svelte';
  import { apiUrl } from '$lib/config';
  import ResourceReader from '$lib/components/library/ResourceReader.svelte';
  import { readerPresentation, type LibraryItem } from '$lib/library';

  // `resolveRef` picks the revision to open; it runs again on retry.
  let { kind, resolveRef, windowMode = false }: {
    kind: string; resolveRef: () => Promise<string>; windowMode?: boolean;
  } = $props();
  let item = $state<LibraryItem | null>(null);
  let error = $state('');
  let trashed = $state<ApiError | null>(null);
  let retry = $state(0);
  // An image icon becomes the tab icon; declared after app.html's icons, it is the one browsers use.
  const faviconUrl = $derived(
    item?.icon?.kind === 'image' && item.icon.url?.startsWith('/api/v1/deliverables/') ? apiUrl(item.icon.url) : '',
  );
  $effect(() => {
    const currentKind = kind;
    const resolve = resolveRef;
    void retry;
    let cancelled = false;
    item = null; error = ''; trashed = null;
    if (currentKind !== 'artifact' && currentKind !== 'deliverable') { error = 'Unknown resource type.'; return; }
    void resolve().then((ref) => api.library.item(currentKind, ref)).then((result) => {
      if (!cancelled) item = result;
    }).catch((caught) => {
      if (cancelled) return;
      if (caught instanceof ApiError && caught.code === 'in_trash') trashed = caught;
      else error = caught instanceof Error ? caught.message : 'Resource unavailable.';
    });
    return () => { cancelled = true; };
  });
</script>

<svelte:head>
  <title>{item?.title ?? 'Resource'} · Library · Cognis</title>
  {#if faviconUrl}<link rel="icon" href={faviconUrl} sizes="any" data-testid="document-favicon" />{/if}
</svelte:head>
<section class="mx-auto flex h-full min-h-0 w-full max-w-[1500px] flex-col">
  {#if !windowMode}<a href="/library" class="inline-flex min-h-10 items-center text-sm text-accent hover:underline">← Library</a>{/if}
  {#if item}
    <div class="min-h-0 flex-1"><ResourceReader {item} fullscreen={!windowMode && readerPresentation(item) === 'fullscreen'} onRevision={(shown) => { item = shown; }} /></div>
  {:else if trashed}
    <TrashedResourceNotice error={trashed} onRestored={() => retry++} />
  {:else if error}
    <div role="alert" class="rounded-xl border border-separator p-6"><h1 class="text-lg text-foreground">Resource unavailable</h1><p class="mt-2 text-sm text-muted">{error}</p><Button class="mt-4" variant="link" onclick={() => retry++}>Retry</Button></div>
  {:else}<p role="status" class="py-10 text-sm text-muted">Loading resource…</p>{/if}
</section>
