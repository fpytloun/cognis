<script lang="ts">
  import { page } from '$app/state';
  import LibraryResourceView from '$lib/components/library/LibraryResourceView.svelte';
  import { documentRevisionRef } from '$lib/document-links';

  // A document link opens the newest revision the reader may read; ?rev=N pins one.
  const id = $derived(page.params.id ?? '');
  const kind = $derived(id.startsWith('dlv_') ? 'deliverable' : id.startsWith('art_') ? 'artifact' : '');
  const revision = $derived(page.url.searchParams.get('rev'));
  const resolveRef = $derived(() => documentRevisionRef(id, revision));
</script>

<LibraryResourceView {kind} {resolveRef} />
