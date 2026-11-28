<script lang="ts">
  import { onDestroy } from 'svelte';

  import Button from '$lib/components/ui/Button.svelte';

  /**
   * A provider authorization URL the user opens or copies.
   *
   * Opening is a real link activation rather than `window.open`: the native app
   * hands activated links to the system browser and ignores script-opened windows,
   * and browsers do not block an activated link as a popup.
   */
  let { url, label = 'Open authorization' }: { url: string; label?: string } = $props();

  let copyState = $state<'idle' | 'copied' | 'failed'>('idle');
  let resetTimer: ReturnType<typeof setTimeout> | null = null;
  const canCopy = typeof navigator !== 'undefined' && !!navigator.clipboard?.writeText;

  async function copy(): Promise<void> {
    try {
      await navigator.clipboard.writeText(url);
      copyState = 'copied';
    } catch {
      copyState = 'failed';
    }
    if (resetTimer) clearTimeout(resetTimer);
    resetTimer = setTimeout(() => { copyState = 'idle'; }, 2_500);
  }

  onDestroy(() => {
    if (resetTimer) clearTimeout(resetTimer);
  });
</script>

<div class="min-w-0 space-y-2">
  <div class="flex flex-wrap items-center gap-2">
    <a
      class="inline-flex min-h-[36px] items-center justify-center rounded-xl bg-accent px-3 py-1.5 text-xs font-medium text-on-accent hover:bg-accent-hover focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent md:min-h-[30px] md:py-1"
      href={url}
      target="_blank"
      rel="noopener noreferrer"
    >{label}</a>
    {#if canCopy}
      <Button variant="secondary" size="sm" onclick={() => void copy()}>
        {copyState === 'copied' ? 'Copied' : copyState === 'failed' ? 'Copy failed' : 'Copy link'}
      </Button>
    {/if}
  </div>
  <a
    class="block truncate font-mono text-xs text-secondary hover:underline"
    href={url}
    target="_blank"
    rel="noopener noreferrer"
    title={url}
  >{url}</a>
</div>
