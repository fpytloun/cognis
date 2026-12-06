<script lang="ts">
  import { onMount, tick } from 'svelte';
  import { fade } from 'svelte/transition';
  import ZoomIn from 'lucide-svelte/icons/zoom-in';
  import ZoomOut from 'lucide-svelte/icons/zoom-out';
  import Maximize from 'lucide-svelte/icons/maximize';
  import House from 'lucide-svelte/icons/house';
  import Crosshair from 'lucide-svelte/icons/crosshair';
  import ChevronUp from 'lucide-svelte/icons/chevron-up';
  import ChevronDown from 'lucide-svelte/icons/chevron-down';
  import Search from 'lucide-svelte/icons/search';
  import Button from '$lib/components/ui/Button.svelte';
  import { blockTitle, type RichBlock, type RichMediaUrlFor } from '$lib/rich-deliverable';
  import { getLiveContext } from '../live-data';
  import { getRichViewerContext } from '../viewer-context';
  import PersonAvatar from './PersonAvatar.svelte';
  import {
    COMPACT_TREE_METRICS, TREE_METRICS, buildGraph, fold, genealogyCopy, layoutTree, lifeSpan, rowsOf,
    type Box, type TreeLayout,
  } from './genealogy';
  import { rememberPeople } from './registry';

  let { block, mediaUrlFor }: { block: RichBlock; mediaUrlFor: RichMediaUrlFor } = $props();
  const live = getLiveContext();
  const liveState = live?.state;
  const viewer = getRichViewerContext();
  const copy = $derived(genealogyCopy(viewer?.language()));
  const focusParam = $derived(String(block.focus_param ?? ''));
  const openParam = $derived(typeof block.open_param === 'string' ? block.open_param : '');
  const status = $derived(String(block.__data_status ?? 'fresh'));
  const graph = $derived(buildGraph(rowsOf(block.people), rowsOf(block.parents), rowsOf(block.partners), copy));
  $effect(() => rememberPeople(live, graph.people.values()));

  let viewport = $state<HTMLDivElement | null>(null);
  let viewWidth = $state(0);
  let viewHeight = $state(0);
  let fillHeight = $state(0);
  const compact = $derived(viewWidth > 0 && viewWidth < 640);
  const metrics = $derived(compact ? COMPACT_TREE_METRICS : TREE_METRICS);
  const requestedFocus = $derived(String($liveState?.params[focusParam] ?? ''));
  // While the focus param is empty (its default should be ''), the tree centres on the `home`
  // query's person: the reader's own, or the document's fallback; else the first person.
  const home = $derived.by(() => {
    const id = rowsOf(block.home)[0]?.id;
    const value = typeof id === 'string' || typeof id === 'number' ? String(id) : '';
    return graph.people.has(value) ? value : '';
  });
  const focus = $derived(graph.people.has(requestedFocus) ? requestedFocus
    : home || (graph.people.keys().next().value ?? ''));
  const selected = $derived(openParam ? String($liveState?.params[openParam] ?? '') : '');
  // A phone shows at most two generations of ancestors, and only one when the grandparents would
  // push the parents apart beyond the screen; the chevrons on the shown parents continue upwards.
  const layout: TreeLayout = $derived.by(() => {
    const options = { ancestors: Number(block.ancestors ?? 3), descendants: Number(block.descendants ?? 2) };
    if (!compact) return layoutTree(graph, focus, options, metrics);
    const two = layoutTree(graph, focus, { ...options, ancestors: Math.min(2, options.ancestors) }, metrics);
    const fits = (two.frame.right - two.frame.left + 32) * PHONE_SCALE <= free.right - free.left;
    return fits || options.ancestors < 2 ? two : layoutTree(graph, focus, { ...options, ancestors: 1 }, metrics);
  });
  const W = $derived(metrics.width);
  const H = $derived(metrics.height);

  // Camera: screen = tree * k + (x, y).
  let k = $state(1);
  let x = $state(0);
  let y = $state(0);
  let animate = $state(false);
  let settleTimer: ReturnType<typeof setTimeout> | undefined;
  function moveCamera(next: { k?: number; x: number; y: number }, smooth: boolean, framing = false) {
    if (!framing) userMoved = true;
    animate = smooth && !matchMedia('(prefers-reduced-motion: reduce)').matches;
    clearTimeout(settleTimer);
    if (animate) settleTimer = setTimeout(() => animate = false, 460);
    k = next.k ?? k; x = next.x; y = next.y;
  }
  const clampZoom = (value: number) => Math.min(1.6, Math.max(0.25, value));
  const PHONE_SCALE = 0.78;
  /** The part of the viewport no control covers: the search (and on phones the buttons) on top,
   * the buttons on the right on wider screens. */
  const free = $derived({ left: 8, top: 64, right: viewWidth - (compact ? 8 : 60), bottom: viewHeight - 8 });
  function boxScale(box: Box, margin = 16) {
    const width = box.right - box.left + 2 * margin, height = box.bottom - box.top + 2 * margin;
    return clampZoom(Math.min(1, (free.right - free.left) / width, (free.bottom - free.top) / height));
  }
  /** Centre a box in the free area; `top` puts it just below the controls instead, so the row
   * above it stays hidden behind them and the space below shows the next generation. */
  function show(box: Box, scale: number, smooth: boolean, top = false) {
    const cx = (box.left + box.right) / 2, cy = (box.top + box.bottom) / 2;
    const y = top ? free.top + 16 - box.top * scale : (free.top + free.bottom) / 2 - cy * scale;
    moveCamera({ k: scale, x: (free.left + free.right) / 2 - cx * scale, y }, smooth, true);
  }
  function fit(smooth = true) {
    userMoved = true;
    show(layout.bounds, boxScale(layout.bounds), smooth);
  }
  /** The whole tree when it fits readably; otherwise the focus and its parents, just below the controls. */
  function frameFocus(smooth: boolean) {
    if (!viewWidth || !viewHeight) return;
    const readable = compact ? PHONE_SCALE : 0.8;
    const whole = boxScale(layout.bounds);
    if (whole >= readable) { show(layout.bounds, whole, smooth); return; }
    show(layout.frame, Math.min(readable, boxScale(layout.frame)), smooth, true);
  }
  function zoomBy(factor: number, cx = viewWidth / 2, cy = viewHeight / 2, smooth = true) {
    const next = clampZoom(k * factor);
    moveCamera({ k: next, x: cx - (cx - x) * (next / k), y: cy - (cy - y) * (next / k) }, smooth);
  }

  // The opening view follows the viewport's size (a phone first measures the authored height,
  // then the larger minimum) until the reader moves the tree; a new focus always reframes.
  let framedFocus = '';
  let framedSize = '';
  let userMoved = false;
  $effect(() => {
    const size = `${viewWidth}x${viewHeight}|${compact}`;
    if (!focus || !viewWidth || !viewHeight) return;
    if (focus === framedFocus && (size === framedSize || userMoved)) return;
    const smooth = focus !== framedFocus && framedFocus !== '';
    if (focus !== framedFocus) userMoved = false;
    framedFocus = focus;
    framedSize = size;
    void tick().then(() => frameFocus(smooth));
  });

  function setParam(name: string, value: string) {
    if (name) live?.change(name, value);
  }
  function refocus(id: string) {
    setParam(focusParam, id);
  }
  function activate(id: string) {
    if (dragged) return;
    if (openParam) setParam(openParam, id);
    else refocus(id);
  }

  // Pointer pan and pinch zoom; a press that moves less than a few pixels stays a click.
  const pointers = new Map<number, { x: number; y: number }>();
  let dragged = false;
  let start: { x: number; y: number; cx: number; cy: number; distance: number; k: number } | null = null;
  function centroid() {
    const list = [...pointers.values()];
    const cx = list.reduce((sum, p) => sum + p.x, 0) / list.length, cy = list.reduce((sum, p) => sum + p.y, 0) / list.length;
    const distance = list.length > 1 ? Math.hypot(list[0].x - list[1].x, list[0].y - list[1].y) : 0;
    return { cx, cy, distance };
  }
  function local(event: PointerEvent | WheelEvent) {
    const box = viewport!.getBoundingClientRect();
    return { x: event.clientX - box.left, y: event.clientY - box.top };
  }
  function pointerdown(event: PointerEvent) {
    if (event.button !== 0 || (event.target as HTMLElement).closest('.tree-toolbar')) return;
    pointers.set(event.pointerId, local(event));
    const c = centroid();
    start = { x, y, cx: c.cx, cy: c.cy, distance: c.distance, k };
    if (pointers.size === 1) dragged = false;
  }
  function pointermove(event: PointerEvent) {
    if (!pointers.has(event.pointerId) || !start) return;
    pointers.set(event.pointerId, local(event));
    const c = centroid();
    if (!dragged && Math.hypot(c.cx - start.cx, c.cy - start.cy) < 5 && pointers.size < 2) return;
    if (!dragged) { dragged = true; viewport?.setPointerCapture(event.pointerId); }
    const scale = pointers.size > 1 && start.distance ? clampZoom(start.k * (c.distance / start.distance)) : start.k;
    // The tree point under the gesture's start centroid follows the centroid.
    const tx = (start.cx - start.x) / start.k, ty = (start.cy - start.y) / start.k;
    moveCamera({ k: scale, x: c.cx - tx * scale, y: c.cy - ty * scale }, false);
  }
  function pointerup(event: PointerEvent) {
    pointers.delete(event.pointerId);
    if (pointers.size) {
      const c = centroid();
      start = { x, y, cx: c.cx, cy: c.cy, distance: c.distance, k };
    } else {
      start = null;
      // The click that ends a drag arrives after this event; forget the drag afterwards.
      setTimeout(() => dragged = false);
    }
  }
  function wheel(event: WheelEvent) {
    event.preventDefault();
    const point = local(event);
    if (event.ctrlKey || event.metaKey) zoomBy(Math.exp(-event.deltaY * 0.01), point.x, point.y, false);
    else moveCamera({ x: x - event.deltaX, y: y - event.deltaY }, false);
  }
  function keydown(event: KeyboardEvent) {
    if (event.target !== viewport) return;
    const step = 60;
    const moves: Record<string, [number, number]> = { ArrowLeft: [step, 0], ArrowRight: [-step, 0], ArrowUp: [0, step], ArrowDown: [0, -step] };
    if (moves[event.key]) { event.preventDefault(); moveCamera({ x: x + moves[event.key][0], y: y + moves[event.key][1] }, true); }
    else if (event.key === '+' || event.key === '=') zoomBy(1.25);
    else if (event.key === '-') zoomBy(0.8);
    else if (event.key === '0') fit();
  }

  // Search jumps to a person in the tree.
  const resultsId = `tree-search-${crypto.randomUUID()}`;
  let query = $state('');
  let searchOpen = $state(false);
  const matches = $derived.by(() => {
    const needle = fold(query.trim());
    if (!needle) return [];
    return [...graph.people.values()].filter((person) => fold(person.name).includes(needle)).slice(0, 8);
  });
  function choose(id: string) {
    query = ''; searchOpen = false;
    refocus(id);
  }

  function measure() {
    if (!viewport) return;
    viewWidth = viewport.clientWidth;
    viewHeight = viewport.clientHeight;
    if (block.fill === true) {
      const scope = viewport.closest('.rich-full, .rich-deliverable');
      const bar = scope?.querySelector<HTMLElement>('.rich-page-navigation');
      const stickyBottom = bar ? (parseFloat(getComputedStyle(bar).top) || 0) + bar.offsetHeight : 0;
      fillHeight = Math.max(420, Math.round((window.visualViewport?.height ?? window.innerHeight) - stickyBottom - 24));
    }
  }
  onMount(() => {
    measure();
    const observer = new ResizeObserver(measure);
    if (viewport) observer.observe(viewport);
    window.addEventListener('resize', measure);
    return () => { observer.disconnect(); window.removeEventListener('resize', measure); clearTimeout(settleTimer); };
  });
  // On phones a tree is at least tall enough for the focus and its parents at a readable size.
  const PHONE_MIN_HEIGHT = 440;
  const height = $derived(Math.max(
    block.fill === true ? fillHeight || 560 : Number(block.height ?? 560), compact ? PHONE_MIN_HEIGHT : 0,
  ));
  const title = $derived(blockTitle(block) || copy.treeLabel);
</script>

<section class="family-tree" data-rich-block-type="family_tree" aria-label={title}>
  <!-- svelte-ignore a11y_no_noninteractive_tabindex, a11y_no_noninteractive_element_interactions (The canvas pans with arrow keys and zooms with +, - and 0.) -->
  <div class="tree-viewport" bind:this={viewport} style:height={`${height}px`} class:compact
    role="application" aria-roledescription={copy.treeLabel} aria-label={title} tabindex="0"
    onpointerdown={pointerdown} onpointermove={pointermove} onpointerup={pointerup} onpointercancel={pointerup}
    onwheel={wheel} onkeydown={keydown}>
    {#if status === 'failed' || status === 'unavailable'}
      <p class="tree-message" role="status">{status === 'failed' ? 'Data evaluation failed.' : 'Source unavailable.'}</p>
    {:else if !graph.people.size}
      <p class="tree-message" role="status">{status === 'loading' ? copy.loading : copy.empty}</p>
    {:else}
      <div class="tree-canvas" class:animate style:transform={`translate(${x}px, ${y}px) scale(${k})`}>
        {#key layout}
          <svg class="tree-edges" aria-hidden="true" in:fade={{ duration: 220, delay: animate ? 260 : 0 }}>
            <!-- Family lines bridge each other over a halo; couple lines and their marks go on top. -->
            {#each layout.lines.filter(line => line.family) as line, index (index)}
              <path class="halo" d={line.d} /><path d={line.d} class:dashed={line.dashed} />
            {/each}
            {#each layout.lines.filter(line => !line.family) as line, index (index)}<path class="couple" d={line.d} />{/each}
            {#each layout.couples as mark, index (index)}
              <g class="couple-mark" transform={`translate(${mark.x} ${mark.y})`}>
                <circle cx="-2.6" r="4.2" /><circle cx="2.6" r="4.2" />
              </g>
            {/each}
          </svg>
          <div class="tree-labels" in:fade={{ duration: 220, delay: animate ? 260 : 0 }}>
            {#each layout.labels as label, index (index)}
              <span class="tree-relation" style:transform={`translate(${label.x}px, ${label.y}px) translate(-50%, -50%)`}>{copy.relations[label.relation]}</span>
            {/each}
          </div>
        {/key}
        {#each layout.nodes as node (node.key)}
          {@const person = graph.people.get(node.id)}
          {#if person}
            <div class="tree-card" class:focus={node.kind === 'focus'} class:selected={selected === node.id}
              data-person={node.id} style:width={`${W}px`} style:height={`${H}px`}
              style:transform={`translate(${node.x - W / 2}px, ${node.y}px)`}
              in:fade={{ duration: 260, delay: animate ? 180 : 0 }} out:fade={{ duration: 120 }}>
              <Button class="tree-card-main" variant="ghost" size="inline" onclick={() => activate(node.id)}
                aria-label={`${person.name}${lifeSpan(person) ? `, ${lifeSpan(person)}` : ''}`} aria-current={node.kind === 'focus' ? 'true' : undefined}>
                <PersonAvatar photo={person.photo} crop={person.crop} gender={person.gender} size={compact ? 52 : 54} {mediaUrlFor} />
                <span class="tree-card-text">
                  <span class="tree-card-name">{person.name}</span>
                  {#if lifeSpan(person)}<span class="tree-card-years">{lifeSpan(person)}</span>{/if}
                </span>
              </Button>
              {#if node.kind !== 'focus'}
                <Button class="tree-card-center" variant="ghost" size="inline" aria-label={`${copy.center}: ${person.name}`} title={copy.center}
                  onclick={() => { if (!dragged) refocus(node.id); }}><Crosshair size={14} aria-hidden="true" /></Button>
              {/if}
              {#if node.moreUp}
                <Button class="tree-card-more up" variant="ghost" size="inline" aria-label={`${copy.moreUp}: ${person.name}`} title={copy.moreUp}
                  onclick={() => { if (!dragged) refocus(node.id); }}><ChevronUp size={14} aria-hidden="true" /></Button>
              {/if}
              {#if node.moreDown}
                <Button class="tree-card-more down" variant="ghost" size="inline" aria-label={`${copy.moreDown}: ${person.name}`} title={copy.moreDown}
                  onclick={() => { if (!dragged) refocus(node.id); }}><ChevronDown size={14} aria-hidden="true" /></Button>
              {/if}
            </div>
          {/if}
        {/each}
      </div>
    {/if}
    <div class="tree-toolbar">
      <div class="tree-search">
        <Search size={16} aria-hidden="true" />
        <input type="search" bind:value={query} placeholder={copy.searchTree} aria-label={copy.searchTree}
          role="combobox" aria-expanded={searchOpen && matches.length > 0} aria-autocomplete="list" aria-controls={resultsId}
          onfocus={() => searchOpen = true} onblur={() => setTimeout(() => searchOpen = false, 150)}
          onkeydown={(event) => { if (event.key === 'Enter' && matches[0]) choose(matches[0].id); if (event.key === 'Escape') { query = ''; searchOpen = false; } }} />
        {#if searchOpen && query.trim()}
          <div class="tree-search-results" id={resultsId} role="listbox" aria-label={copy.searchTree}>
            {#each matches as person (person.id)}
              <Button class="tree-search-result" variant="ghost" size="inline" role="option" aria-selected="false"
                onclick={() => choose(person.id)}>
                <PersonAvatar photo={person.photo} crop={person.crop} gender={person.gender} size={28} {mediaUrlFor} round />
                <span>{person.name}</span><span class="tree-card-years">{lifeSpan(person)}</span>
              </Button>
            {:else}
              <p class="tree-search-empty">{copy.noMatch}</p>
            {/each}
          </div>
        {/if}
      </div>
      <div class="tree-buttons">
        <Button variant="secondary" size="icon" aria-label={copy.zoomIn} title={copy.zoomIn} onclick={() => zoomBy(1.25)}><ZoomIn size={16} aria-hidden="true" /></Button>
        <Button variant="secondary" size="icon" aria-label={copy.zoomOut} title={copy.zoomOut} onclick={() => zoomBy(0.8)}><ZoomOut size={16} aria-hidden="true" /></Button>
        <Button variant="secondary" size="icon" aria-label={copy.fit} title={copy.fit} onclick={() => fit()}><Maximize size={16} aria-hidden="true" /></Button>
        {#if home && home !== focus}
          <Button variant="secondary" size="icon" aria-label={copy.home} title={copy.home} onclick={() => refocus(home)}><House size={16} aria-hidden="true" /></Button>
        {/if}
      </div>
    </div>
  </div>
</section>

<style>
  .family-tree { min-width: 0; }
  .tree-viewport {
    position: relative; overflow: hidden; touch-action: none; user-select: none; cursor: grab;
    border: 1px solid var(--rich-line); border-radius: var(--rich-radius-lg, .75rem);
    background:
      radial-gradient(circle at 1px 1px, color-mix(in srgb, var(--rich-muted) 22%, transparent) 1px, transparent 0) 0 0 / 22px 22px,
      var(--rich-surface-wash);
  }
  .tree-viewport:active { cursor: grabbing; }
  .tree-viewport:focus-visible { outline: 2px solid var(--rich-accent); outline-offset: 2px; }
  .tree-message { position: absolute; inset: 0; display: grid; place-items: center; margin: 0; color: var(--rich-text-secondary); }
  .tree-canvas { position: absolute; left: 0; top: 0; transform-origin: 0 0; will-change: transform; }
  .tree-canvas.animate { transition: transform 440ms cubic-bezier(.2, .8, .2, 1); }
  .tree-edges { position: absolute; left: 0; top: 0; width: 1px; height: 1px; overflow: visible; pointer-events: none; }
  .tree-edges path { fill: none; stroke: color-mix(in srgb, var(--rich-muted) 70%, var(--rich-surface-wash)); stroke-width: 1.5; }
  /* Each line is drawn over a gap in the lines before it, so crossing families bridge. */
  .tree-edges path.halo { stroke: var(--rich-surface-wash); stroke-width: 7; }
  /* Parents other than birth parents: dashed, with the relation named on the line. */
  .tree-edges path.dashed { stroke-dasharray: 5 4; }
  .tree-edges path.couple { stroke: color-mix(in srgb, var(--rich-accent) 55%, var(--rich-muted)); stroke-width: 2; }
  .tree-edges .couple-mark circle {
    fill: var(--rich-surface-wash); stroke: color-mix(in srgb, var(--rich-accent) 70%, var(--rich-muted)); stroke-width: 1.6;
  }
  .tree-labels { position: absolute; left: 0; top: 0; width: 1px; height: 1px; overflow: visible; pointer-events: none; }
  .tree-relation {
    position: absolute; left: 0; top: 0; padding: .05rem .4rem; white-space: nowrap;
    border: 1px dashed color-mix(in srgb, var(--rich-muted) 70%, transparent); border-radius: var(--rich-radius-pill, 999px);
    background: var(--rich-surface-raised); color: var(--rich-text-secondary); font-size: .6875rem; line-height: 1.3;
  }
  .tree-card {
    position: absolute; left: 0; top: 0; box-sizing: border-box;
    border: 1px solid var(--rich-line); border-radius: var(--rich-radius-md, .5rem);
    background: var(--rich-surface-raised); color: var(--rich-text);
    transition: transform 440ms cubic-bezier(.2, .8, .2, 1), border-color 160ms;
  }
  .tree-card.focus {
    border: 2px solid var(--rich-accent);
    background: color-mix(in srgb, var(--rich-accent) 9%, var(--rich-surface-raised));
    box-shadow: 0 0 0 4px color-mix(in srgb, var(--rich-accent) 16%, transparent);
  }
  .tree-card.selected { outline: 2px solid var(--rich-accent); outline-offset: 2px; }
  .tree-card :global(.tree-card-main) {
    display: flex; align-items: center; justify-content: flex-start; gap: .6rem; width: 100%; height: 100%;
    padding: .55rem 1.6rem .55rem .55rem; border-radius: inherit; color: inherit; text-align: start; cursor: pointer;
  }
  .tree-card :global(.tree-card-main:hover) { background: color-mix(in srgb, var(--rich-accent) 7%, transparent); }
  .tree-card-text { display: flex; min-width: 0; flex-direction: column; gap: .15rem; }
  .tree-card-name {
    display: -webkit-box; overflow: hidden; -webkit-box-orient: vertical; -webkit-line-clamp: 2; line-clamp: 2;
    font-size: var(--rich-fs-sm, .875rem); font-weight: var(--rich-fw-semibold, 600); line-height: 1.2; overflow-wrap: break-word;
  }
  .tree-card-years { color: var(--rich-text-secondary); font-size: var(--rich-fs-xs, .75rem); font-variant-numeric: tabular-nums; white-space: nowrap; }
  /* Phones: photo above the name, so names keep whole words in a narrow card. */
  .compact .tree-card :global(.tree-card-main) { flex-direction: column; justify-content: flex-start; gap: .35rem; padding: .5rem .4rem .45rem; text-align: center; }
  .compact .tree-card-text { align-items: center; gap: .1rem; }
  .compact .tree-card-name { font-size: var(--rich-fs-xs, .75rem); }
  .compact .tree-card :global(.tree-card-center) { top: .15rem; right: .15rem; }
  .tree-card :global(.tree-card-center) {
    position: absolute; top: .3rem; right: .3rem; display: grid; place-items: center; width: 1.35rem; height: 1.35rem;
    border-radius: 50%; color: var(--rich-muted); opacity: .55;
  }
  .tree-card:hover :global(.tree-card-center), .tree-card :global(.tree-card-center:focus-visible) { opacity: 1; color: var(--rich-accent); }
  .tree-card :global(.tree-card-more) {
    position: absolute; left: 50%; display: grid; place-items: center; width: 1.6rem; height: 1.1rem; transform: translateX(-50%);
    border: 1px solid var(--rich-line); border-radius: var(--rich-radius-pill, 999px); background: var(--rich-surface-raised); color: var(--rich-text-secondary);
  }
  .tree-card :global(.tree-card-more.up) { top: -.6rem; }
  .tree-card :global(.tree-card-more.down) { bottom: -.6rem; }
  .tree-toolbar { position: absolute; inset: .75rem; pointer-events: none; }
  .tree-toolbar > * { pointer-events: auto; }
  .tree-search {
    position: relative; display: flex; align-items: center; gap: .4rem; width: min(18rem, calc(100% - 3.25rem)); padding: 0 .65rem;
    border: 1px solid var(--rich-line); border-radius: var(--rich-radius-md, .5rem); background: var(--rich-surface-raised); color: var(--rich-muted);
  }
  .tree-search input {
    flex: 1; min-width: 0; min-height: 2.5rem; border: 0; background: transparent; color: var(--rich-text); font-size: max(16px, var(--rich-fs-sm, .875rem)); outline: none;
  }
  .tree-search:focus-within { border-color: var(--rich-accent); }
  .tree-search-results {
    position: absolute; top: calc(100% + .35rem); left: 0; right: 0; z-index: 2; display: flex; flex-direction: column; padding: .3rem;
    border: 1px solid var(--rich-line); border-radius: var(--rich-radius-md, .5rem); background: var(--rich-surface-raised);
  }
  .tree-search-results :global(.tree-search-result) {
    display: flex; align-items: center; justify-content: flex-start; gap: .5rem; width: 100%; min-height: 2.5rem; padding: .25rem .4rem;
    border-radius: var(--rich-radius-sm, .375rem); color: var(--rich-text); text-align: start;
  }
  .tree-search-results :global(.tree-search-result:hover) { background: var(--rich-accent-soft); }
  .tree-search-results :global(.tree-search-result span:first-of-type) { flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .tree-search-empty { margin: 0; padding: .5rem; color: var(--rich-text-secondary); font-size: var(--rich-fs-sm, .875rem); }
  /* Top right, so the controls stay on screen when a filled tree is taller than the window. */
  .tree-buttons {
    position: absolute; top: 0; right: 0; display: flex; flex-direction: column; gap: .35rem; pointer-events: auto;
  }
  /* Phones: search across the top, buttons in a row at the bottom; the opening view avoids both. */
  .compact .tree-toolbar {
    inset: 0 0 auto 0; z-index: 1; display: flex; align-items: center; gap: .4rem; padding: .5rem;
    border-bottom: 1px solid var(--rich-line); background: var(--rich-surface-raised);
  }
  .compact .tree-search { flex: 1 1 0; width: auto; min-width: 0; }
  .compact .tree-search input { width: 100%; }
  .compact .tree-buttons { position: static; flex-direction: row; }
  @media (prefers-reduced-motion: reduce) {
    .tree-card, .tree-canvas.animate { transition: none; }
  }
</style>
