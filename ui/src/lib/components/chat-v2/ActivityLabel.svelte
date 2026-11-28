<script lang="ts">
  import { settledActivityLabel } from '$lib/chat-v2/tool-groups';

  let { label, active = false } = $props<{ label: string; active?: boolean }>();
  // Finished activity states what happened instead of reading as still in progress.
  const shown = $derived(active ? label : settledActivityLabel(label));
</script>

{#if active}
  <span class="running-label"><span class="running-label-base">{shown}</span><span class="running-label-glint" aria-hidden="true"><span>{shown}</span></span></span>
{:else}
  <span>{shown}</span>
{/if}

<style>
  /* The sweep moves only transforms so WebKit runs it on the compositor; an
     animated background-position repaints and restyles the whole page every frame. */
  .running-label {
    position: relative;
    display: inline-block;
    max-width: 100%;
    overflow: hidden;
    vertical-align: bottom;
    white-space: nowrap;
    text-overflow: ellipsis;
  }

  .running-label-base { opacity: 0.4; }

  .running-label-glint,
  .running-label-glint > span {
    position: absolute;
    inset-block: 0;
    left: 0;
    animation-duration: var(--chat-motion-activity, 1.6s);
    animation-timing-function: linear;
    animation-iteration-count: infinite;
  }

  /* A 40%-wide window crosses the label while its copy of the text moves the
     opposite way, so the bright glyphs stay aligned with the dimmed ones. */
  .running-label-glint {
    width: 40%;
    overflow: hidden;
    pointer-events: none;
    user-select: none;
    mask-image: linear-gradient(90deg, transparent, #000 45%, #000 55%, transparent);
    animation-name: activity-glint;
  }

  .running-label-glint > span {
    width: 250%;
    overflow: hidden;
    text-overflow: ellipsis;
    animation-name: activity-glint-text;
  }

  @keyframes activity-glint {
    from { transform: translateX(-100%); }
    to { transform: translateX(250%); }
  }

  @keyframes activity-glint-text {
    from { transform: translateX(40%); }
    to { transform: translateX(-100%); }
  }

  @media (prefers-reduced-motion: reduce), (forced-colors: active) {
    .running-label-base { opacity: 1; }
    .running-label-glint { display: none; }
  }
</style>
