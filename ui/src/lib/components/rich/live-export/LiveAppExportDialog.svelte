<script lang="ts">
  import Button from '$lib/components/ui/Button.svelte';
  import BlockingDialog from '$lib/components/ui/BlockingDialog.svelte';

  let { url, sources, hasMap, onClose }: {
    /** `download-live.html` of the shown revision, with the current filters. */
    url: string;
    /** Names of the document's data sources, all of which the file contains. */
    sources: string[];
    hasMap: boolean;
    onClose: () => void;
  } = $props();
  let liveClock = $state(false);
  let basemap = $state(false);

  function download() {
    const target = new URL(url, location.origin);
    if (liveClock) target.searchParams.set('live_clock', 'true');
    if (basemap) target.searchParams.set('basemap', 'true');
    const link = document.createElement('a');
    link.href = target.toString();
    link.download = '';
    document.body.append(link);
    link.click();
    link.remove();
    onClose();
  }
</script>

<BlockingDialog label="Download live app" titleId="live-app-export-title" {onClose} class="z-[2147483100]">
  {#snippet header()}
    <h2 class="text-xl font-semibold text-strong" id="live-app-export-title">Download live app</h2>
  {/snippet}
  {#snippet children()}
    <div class="space-y-4 text-sm leading-6 text-secondary">
      <p>
        One HTML file that works without Cognis, also offline: pages, filters, search, charts and tables
        recompute in the browser. Actions, comments and document chat are not included.
      </p>
      <p>
        The file contains all data of the document's sources ({sources.join(', ')}), not only what the
        document shows, and the images it uses. Anyone with the file can read them.
      </p>
      <label class="flex items-start gap-2">
        <input type="checkbox" class="mt-1 h-4 w-4 shrink-0 accent-[rgb(var(--color-accent))]" bind:checked={liveClock} />
        <span>Keep the clock running. Without it, dates such as "this month" and "today" stay as they are now.</span>
      </label>
      {#if hasMap}
        <label class="flex items-start gap-2">
          <input type="checkbox" class="mt-1 h-4 w-4 shrink-0 accent-[rgb(var(--color-accent))]" bind:checked={basemap} />
          <span>Show the OpenStreetMap basemap. The map loads it online, which tells OpenStreetMap the shown area.</span>
        </label>
      {/if}
    </div>
  {/snippet}
  {#snippet footer()}
    <div class="flex flex-wrap justify-end gap-3">
      <Button variant="secondary" onclick={onClose}>Cancel</Button>
      <Button variant="primary" onclick={download}>Download</Button>
    </div>
  {/snippet}
</BlockingDialog>
