<script lang="ts">
  import { page } from '$app/state';
  import LibraryResourceView from '$lib/components/library/LibraryResourceView.svelte';
  // This page opens the exact revision; /d/<id> is the shareable link to the newest one.
  const ref = $derived(page.params.ref ?? '');
  const resolveRef = $derived(() => (ref ? Promise.resolve(ref) : Promise.reject(new Error('Unknown resource.'))));
</script>

<LibraryResourceView kind={page.params.kind ?? ''} {resolveRef} windowMode={page.params.kind === 'deliverable' && page.url.searchParams.get('window') === '1'} />
