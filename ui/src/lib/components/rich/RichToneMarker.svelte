<script lang="ts">
  // A status tone as an icon with its localized accessible name: colour is never the only
  // signal, and the raw enum is never shown. Neutral and unknown tones render nothing.
  import CircleCheck from 'lucide-svelte/icons/circle-check';
  import TriangleAlert from 'lucide-svelte/icons/triangle-alert';
  import OctagonAlert from 'lucide-svelte/icons/octagon-alert';
  import Info from 'lucide-svelte/icons/info';
  import { resolveNumberFormat, statusTone, toneLabel } from '$lib/rich-value-tone';
  import { getRichViewerContext } from './viewer-context';

  export let tone: unknown;
  export let size = 16;

  const icons: Record<string, typeof Info> = { positive: CircleCheck, warning: TriangleAlert, critical: OctagonAlert, info: Info };
  const viewer = getRichViewerContext();
  $: canonical = statusTone(tone);
  $: named = toneLabel(tone, resolveNumberFormat(viewer?.numberFormat()).locale);
</script>

{#if canonical && named}
  <span class="rich-tone-marker" role="img" lang={named.lang} aria-label={named.label} title={named.label}><svelte:component this={icons[canonical]} {size} aria-hidden="true" /></span>
{/if}

<style>
  .rich-tone-marker { display: inline-flex; align-self: center; color: var(--rich-tone-fg); }
</style>
