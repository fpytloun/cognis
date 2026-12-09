<script lang="ts">
  import { onMount, tick, untrack, type ComponentType } from 'svelte';
  import { get } from 'svelte/store';
  import { overlayStack } from '$lib/stores/overlays';
  import type * as Leaflet from 'leaflet';
  import 'leaflet/dist/leaflet.css';
  import 'leaflet.markercluster/dist/MarkerCluster.css';
  import '../rich-chart-hues.css';
  import Search from 'lucide-svelte/icons/search';
  import Maximize from 'lucide-svelte/icons/maximize';
  import Plus from 'lucide-svelte/icons/plus';
  import Move from 'lucide-svelte/icons/move';
  import X from 'lucide-svelte/icons/x';
  import Button from '$lib/components/ui/Button.svelte';
  import Sheet from '$lib/components/ui/Sheet.svelte';
  import { isCompactViewport } from '$lib/stores/viewport';
  import { blockTitle, type RichBlock, type RichMediaUrlFor } from '$lib/rich-deliverable';
  import { getActionsContext, rowActionValues, rowActionVisible, type TableRowAction } from '../actions';
  import { getLiveContext } from '../live-data';
  import { getRichViewerContext } from '../viewer-context';
  import ProfileAction from '../genealogy/ProfileAction.svelte';
  import ActionControl from '../ActionControl.svelte';
  import {
    located, mapCopy, mapKinds, photoUrl, pointBounds, positionedRow, rowsOf, searchPoints, tileUrlTemplate, toPoints,
    visiblePoints, type MapKind, type MapPoint, type Row,
  } from './map';
  import { loadMapIcons } from './map-icons';

  let { block, mediaUrlFor }: { block: RichBlock; mediaUrlFor: RichMediaUrlFor } = $props();
  const live = getLiveContext();
  const liveState = live?.state;
  const actionState = getActionsContext()?.state;
  const viewer = getRichViewerContext();
  const copy = $derived(mapCopy(viewer?.language()));
  const status = $derived(String(block.__data_status ?? 'fresh'));
  const points = $derived(toPoints(rowsOf(block.points), copy));
  const kinds = $derived(mapKinds(block.kinds, points));
  const kindOf = $derived(new Map(kinds.map(kind => [kind.value, kind])));
  let hidden = $state(new Set<string>());
  const shown = $derived(visiblePoints(points, hidden));
  const missing = $derived(points.filter(point => !located(point)).length);
  const title = $derived(blockTitle(block) || copy.map);
  const link = $derived(block.link && typeof block.link === 'object' ? block.link as { param?: string; value?: string; label?: string } : null);
  const pointActions = $derived(Array.isArray(block.point_actions) ? block.point_actions as TableRowAction[] : []);
  const addAction = $derived(block.add_action && typeof block.add_action === 'object' ? block.add_action as TableRowAction : null);
  const moveAction = $derived(block.move_action && typeof block.move_action === 'object' ? block.move_action as TableRowAction : null);
  // Add and move open an action form; offer them only where the reader can run that action.
  const canRun = (action: TableRowAction | null): action is TableRowAction =>
    !!action && !!$actionState?.interactive && !!$actionState?.canAct && !!$actionState?.definitions[action.run];
  // Tiles are served for the revision shown, like its photos; a followed head moves them along.
  const tiles = $derived(viewer?.mapTileUrl
    || tileUrlTemplate(key => viewer?.mediaRoute(key, viewer.revision() || undefined) ?? ''));

  let selectedId = $state('');
  const selected = $derived(points.find(point => point.id === selectedId) ?? null);
  let query = $state('');
  let searchOpen = $state(false);
  const matches = $derived(searchPoints(points, kinds, query));
  const resultsId = `map-search-${Math.random().toString(36).slice(2)}`;
  let addMode = $state(false);
  let movingId = $state('');
  /** The open add or move form: the action and the row it is prefilled from. */
  let pending = $state<{ kind: 'add' | 'move'; action: TableRowAction; row: Row; label: string } | null>(null);

  let wrapper = $state<HTMLElement | null>(null);
  let container = $state<HTMLDivElement | null>(null);
  let iconTemplates = $state<HTMLDivElement | null>(null);
  let icons = $state<Record<string, ComponentType>>({});
  let iconHtml = $state<Record<string, string>>({});
  let failed = $state(false);
  let ready = $state(false);
  let tilesUnavailable = $state(false);
  let fillHeight = $state(0);
  const height = $derived(block.fill === true ? fillHeight || 560 : Number(block.height ?? 480));

  let L: typeof Leaflet | null = null;
  let map: Leaflet.Map | null = null;
  let layer: Leaflet.LayerGroup | null = null;
  let tileLayer = null as Leaflet.TileLayer | null;
  let draft: Leaflet.Marker | null = null;
  let markers = new Map<string, Leaflet.Marker>();

  $effect(() => {
    const names = kinds.map(kind => kind.icon).filter(Boolean);
    if (names.length) void loadMapIcons(names).then(loaded => icons = loaded);
  });
  // Marker icons are the legend's icon components, copied as markup into Leaflet's div icons.
  $effect(() => {
    if (!Object.keys(icons).length || !iconTemplates) return;
    void tick().then(() => {
      const next: Record<string, string> = {};
      for (const element of iconTemplates?.querySelectorAll<HTMLElement>('[data-map-icon]') ?? []) {
        next[element.dataset.mapIcon ?? ''] = element.innerHTML;
      }
      iconHtml = next;
    });
  });

  $effect(() => {
    const url = tiles;
    if (ready && tileLayer && url) tileLayer.setUrl(url);
  });

  function markerHtml(kind: MapKind | undefined, active: boolean): string {
    const hue = kind ? `rgb(var(--chart-hue-${kind.color}))` : 'var(--rich-muted)';
    const glyph = kind?.icon ? iconHtml[kind.icon] ?? '' : '';
    return `<span class="rich-map-marker${active ? ' active' : ''}${glyph ? ' has-icon' : ''}" style="--marker:${hue}">${glyph}</span>`;
  }
  function pointIcon(point: MapPoint, active: boolean): Leaflet.DivIcon {
    return L!.divIcon({ html: markerHtml(kindOf.get(point.kind), active), className: 'rich-map-pin', iconSize: [28, 28], iconAnchor: [14, 14] });
  }
  function clusterIcon(cluster: Leaflet.MarkerCluster): Leaflet.DivIcon {
    const count = cluster.getChildCount();
    const size = count < 10 ? 34 : count < 100 ? 40 : 48;
    return L!.divIcon({
      html: `<span class="rich-map-cluster" aria-hidden="true">${count}</span>`, className: 'rich-map-pin',
      iconSize: [size, size],
    });
  }
  function labelMarker(marker: Leaflet.Marker, label: string) {
    const element = marker.getElement();
    if (!element) return;
    element.setAttribute('role', 'button');
    element.setAttribute('aria-label', label);
  }

  function rebuild() {
    if (!L || !map || !layer) return;
    layer.clearLayers();
    markers = new Map();
    const active = untrack(() => selectedId);
    for (const point of shown) {
      // A moved point stays where its row says until the run's data refresh arrives.
      if (!located(point) || point.id === movingId) continue;
      const marker = L.marker([point.lat, point.lon], { icon: pointIcon(point, point.id === active), keyboard: true, title: point.label });
      marker.on('click', () => select(point.id));
      marker.on('add', () => labelMarker(marker, point.label));
      markers.set(point.id, marker);
      layer.addLayer(marker);
    }
  }
  $effect(() => {
    // Rebuild whenever what is drawn changes.
    void [shown, iconHtml, movingId, kindOf, ready];
    rebuild();
  });
  let highlighted = '';
  $effect(() => {
    const id = selectedId;
    if (!ready) return;
    for (const key of [highlighted, id]) {
      const point = points.find(item => item.id === key);
      const marker = markers.get(key);
      if (point && marker) marker.setIcon(pointIcon(point, key === id));
    }
    highlighted = id;
  });

  function fit(smooth = true) {
    if (!map || !L) return;
    const bounds = pointBounds(shown);
    if (!bounds) { map.setView([20, 0], 2, { animate: smooth }); return; }
    if (bounds.south === bounds.north && bounds.west === bounds.east) {
      map.setView([bounds.south, bounds.west], 12, { animate: smooth });
      return;
    }
    map.fitBounds([[bounds.south, bounds.west], [bounds.north, bounds.east]], { padding: [32, 32], maxZoom: 14, animate: smooth });
  }
  // The view fits the data once located points first arrive (an empty map starts on the world);
  // later data refreshes keep the reader's view, a filter change refits.
  let fitted = false;
  let fittedFilter = '';
  $effect(() => {
    const filter = [...hidden].sort().join('\u0000');
    if (!ready || !points.some(located)) return;
    if (fitted && filter === fittedFilter) return;
    const first = !fitted;
    fitted = true; fittedFilter = filter;
    fit(!first);
  });

  // Escape ends a mode or closes the detail card only while no dialog opened from it is on top.
  let overlaysBelow = 0;
  function select(id: string) {
    if (addMode || movingId) return;
    overlaysBelow = get(overlayStack).length;
    selectedId = id;
  }
  function close() {
    selectedId = '';
  }
  function choose(point: MapPoint) {
    query = ''; searchOpen = false;
    overlaysBelow = get(overlayStack).length;
    if (hidden.has(point.kind)) { const next = new Set(hidden); next.delete(point.kind); hidden = next; }
    selectedId = point.id;
    void tick().then(() => {
      const marker = markers.get(point.id);
      if (!marker || !layer || !map) return;
      const cluster = layer as Leaflet.MarkerClusterGroup;
      if (typeof cluster.zoomToShowLayer === 'function') cluster.zoomToShowLayer(marker, () => marker.getElement()?.focus());
      else map.setView(marker.getLatLng(), Math.max(map.getZoom(), 14));
    });
  }
  function toggleKind(value: string) {
    const next = new Set(hidden);
    if (next.has(value)) next.delete(value); else next.add(value);
    hidden = next;
    if (selected && next.has(selected.kind)) close();
  }
  function setParam(name: string, value: unknown) {
    if (name && (typeof value === 'string' || typeof value === 'number')) live?.change(name, String(value));
  }

  function startAdd() {
    if (pending) return;
    close();
    if (movingId) cancelModes();
    overlaysBelow = get(overlayStack).length;
    addMode = !addMode;
  }
  function placed(event: Leaflet.LeafletMouseEvent) {
    // While moving, a tap or click on the map is the new place (dragging is hard on phones).
    if (movingId && draft && !pending) {
      draft.setLatLng(event.latlng);
      draft.fire('dragend');
      return;
    }
    if (!addMode || !addAction || !L || !map) return;
    addMode = false;
    const row = positionedRow({}, event.latlng.lat, event.latlng.lng);
    draft = L.marker([event.latlng.lat, event.latlng.lng], { icon: L.divIcon({ html: markerHtml(undefined, true), className: 'rich-map-pin', iconSize: [28, 28], iconAnchor: [14, 14] }), interactive: false }).addTo(map);
    pending = { kind: 'add', action: addAction, row, label: `${row.lat}, ${row.lon}` };
  }
  function startMove(point: MapPoint) {
    if (!L || !map || !moveAction || !located(point) || pending) return;
    const origin = { lat: point.lat, lon: point.lon };
    addMode = false;
    close();
    overlaysBelow = get(overlayStack).length;
    movingId = point.id;
    draft = L.marker([origin.lat, origin.lon], { icon: pointIcon(point, true), draggable: true, autoPan: true, keyboard: true, title: point.label }).addTo(map);
    labelMarker(draft, `${copy.move}: ${point.label}`);
    map.setView([origin.lat, origin.lon], Math.max(map.getZoom(), 15));
    draft.on('dragend', () => {
      const position = draft!.getLatLng();
      pending = { kind: 'move', action: moveAction!, row: positionedRow(point.row, position.lat, position.lng), label: point.label };
    });
  }
  function cancelModes() {
    addMode = false;
    if (movingId && !pending) { draft?.remove(); draft = null; movingId = ''; }
  }
  function formClosed() {
    pending = null;
    draft?.remove(); draft = null;
    movingId = '';
  }
  function keydown(event: KeyboardEvent) {
    if (event.key !== 'Escape' || get(overlayStack).length > overlaysBelow) return;
    if (addMode || (movingId && !pending)) { event.preventDefault(); cancelModes(); }
    else if (selectedId && !$isCompactViewport) { event.preventDefault(); close(); }
  }

  function measure() {
    if (block.fill !== true || !wrapper) return;
    const scope = wrapper.closest('.rich-full, .rich-deliverable');
    const bar = scope?.querySelector<HTMLElement>('.rich-page-navigation');
    const stickyBottom = bar ? (parseFloat(getComputedStyle(bar).top) || 0) + bar.offsetHeight : 0;
    fillHeight = Math.max(420, Math.round((window.visualViewport?.height ?? window.innerHeight) - stickyBottom - 24));
  }

  onMount(() => {
    let disposed = false;
    measure();
    window.addEventListener('resize', measure);
    let observer: ResizeObserver | null = null;
    (async () => {
      const leaflet = (await import('leaflet')).default;
      // The cluster plugin extends the global Leaflet namespace.
      (globalThis as { L?: typeof Leaflet }).L = leaflet;
      await import('leaflet.markercluster');
      if (disposed || !container) return;
      L = leaflet;
      map = leaflet.map(container, {
        zoomControl: true, worldCopyJump: true, attributionControl: true, minZoom: 1, maxZoom: 19, center: [20, 0], zoom: 2,
      });
      map.attributionControl.setPrefix(false);
      tilesUnavailable = !tiles;
      if (tiles) {
        let loaded = 0, errors = 0;
        tileLayer = leaflet.tileLayer(tiles, {
          maxZoom: 19,
          attribution: '© <a href="https://www.openstreetmap.org/copyright" target="_blank" rel="noopener noreferrer">OpenStreetMap</a> contributors',
        })
          .on('tileload', () => { loaded++; tilesUnavailable = false; })
          .on('tileerror', () => { errors++; if (!loaded && errors >= 4) tilesUnavailable = true; })
          .addTo(map);
      }
      layer = block.cluster === false ? leaflet.layerGroup() : leaflet.markerClusterGroup({
        iconCreateFunction: clusterIcon, showCoverageOnHover: false, spiderfyOnMaxZoom: true, maxClusterRadius: 48,
      });
      layer.addTo(map);
      map.on('click', placed);
      observer = new ResizeObserver(() => map?.invalidateSize());
      observer.observe(container);
      ready = true;
    })().catch(() => { failed = true; });
    return () => {
      disposed = true;
      window.removeEventListener('resize', measure);
      observer?.disconnect();
      map?.remove();
      map = null; layer = null; L = null;
    };
  });
</script>

<svelte:window onkeydown={keydown} />

<section class="rich-map" data-rich-block-type="map" aria-label={title} bind:this={wrapper}>
  <div class="map-toolbar">
    <div class="map-search">
      <Search size={16} aria-hidden="true" />
      <input type="search" bind:value={query} placeholder={copy.search} aria-label={copy.search}
        role="combobox" aria-expanded={searchOpen && !!query.trim()} aria-autocomplete="list" aria-controls={resultsId}
        onfocus={() => searchOpen = true} onblur={() => setTimeout(() => searchOpen = false, 150)}
        onkeydown={(event) => { if (event.key === 'Enter' && matches[0]) choose(matches[0]); if (event.key === 'Escape') { query = ''; searchOpen = false; } }} />
      {#if searchOpen && query.trim()}
        <div class="map-search-results" id={resultsId} role="listbox" aria-label={copy.search}>
          {#each matches as point (point.id)}
            {@const kind = kindOf.get(point.kind)}
            <Button class="map-search-result" variant="ghost" size="inline" role="option" aria-selected="false" onclick={() => choose(point)}>
              <span class="map-dot" style:--marker={kind ? `rgb(var(--chart-hue-${kind.color}))` : 'var(--rich-muted)'} aria-hidden="true"></span>
              <span class="map-result-label">{point.label}</span>
              <span class="map-result-meta">{located(point) ? kind?.label ?? '' : copy.noCoordinates}</span>
            </Button>
          {:else}
            <p class="map-search-empty">{copy.noMatch}</p>
          {/each}
        </div>
      {/if}
    </div>
    {#if canRun(addAction)}
      <Button class="gap-1.5" variant={addMode ? 'primary' : 'secondary'} size="sm" aria-pressed={addMode} disabled={!!pending} onclick={startAdd}>
        <Plus size={16} aria-hidden="true" /><span>{addAction.label ?? copy.add}</span>
      </Button>
    {/if}
  </div>
  {#if kinds.length >= 2}
    <div class="map-kinds" role="group" aria-label={copy.filter}>
      {#each kinds as kind (kind.value)}
        <Button class="map-kind" variant="ghost" size="inline" aria-pressed={!hidden.has(kind.value)} onclick={() => toggleKind(kind.value)}>
          <span class="map-dot" style:--marker={`rgb(var(--chart-hue-${kind.color}))`} aria-hidden="true">
            {#if kind.icon && icons[kind.icon]}{@const Icon = icons[kind.icon]}<Icon size={11} aria-hidden="true" />{/if}
          </span>
          <span>{kind.label}</span><span class="map-kind-count">{kind.count}</span>
        </Button>
      {/each}
    </div>
  {/if}

  <div class="map-frame" style:height={`${height}px`}>
    <div class="map-canvas" class:adding={addMode} bind:this={container} role="application" aria-label={title}></div>
    {#if failed}
      <p class="map-message" role="status">{copy.failed}</p>
    {:else if status === 'failed' || status === 'unavailable'}
      <p class="map-message" role="status">{status === 'failed' ? 'Data evaluation failed.' : 'Source unavailable.'}</p>
    {:else if !ready || (status === 'loading' && !points.length)}
      <p class="map-message" role="status">{copy.loading}</p>
    {/if}
    <div class="map-overlay">
      <Button variant="secondary" size="icon" aria-label={copy.fit} title={copy.fit} onclick={() => fit()}><Maximize size={16} aria-hidden="true" /></Button>
    </div>
    {#if addMode || (movingId && !pending)}
      <div class="map-hint" role="status">
        <span>{addMode ? copy.addHint : copy.moveHint}</span>
        <Button variant="secondary" size="sm" onclick={cancelModes}>{copy.cancel}</Button>
      </div>
    {/if}
    {#if selected && !$isCompactViewport}
      <div class="map-details-card" role="dialog" aria-label={selected.label}>
        {@render details(selected)}
      </div>
    {/if}
  </div>
  <p class="map-footer">
    <span>{copy.points(points.length - missing)}</span>
    {#if missing}<span>· {copy.missing(missing)}</span>{/if}
    {#if tilesUnavailable}<span>· {copy.tilesUnavailable}</span>{/if}
  </p>

  <div hidden bind:this={iconTemplates}>
    {#each Object.entries(icons) as [name, Icon] (name)}<span data-map-icon={name}><Icon size={14} aria-hidden="true" /></span>{/each}
  </div>
</section>

{#if selected && $isCompactViewport}
  <Sheet open label={selected.label} onClose={close} side="bottom" maxHeight="70dvh">
    {#snippet children()}{@render details(selected)}{/snippet}
  </Sheet>
{/if}

<!-- Each form is its own item, so an outgoing form never reads the next (or no) pending form. -->
{#each pending ? [pending] : [] as form (form)}
  <ActionControl name={form.action.run} launcher autoOpen rowLabel={form.label}
    rowValues={rowActionValues($actionState?.definitions[form.action.run], form.action, form.row, $liveState?.result?.action_options?.[form.action.run])}
    onclose={formClosed} />
{/each}

{#snippet details(point: MapPoint)}
  {@const kind = kindOf.get(point.kind)}
  {@const photo = photoUrl(point.photo, mediaUrlFor, 320)}
  <div class="map-details">
    <div class="map-details-head">
      <div>
        <h3>{point.label}</h3>
        {#if kind}<p class="map-details-kind"><span class="map-dot" style:--marker={`rgb(var(--chart-hue-${kind.color}))`} aria-hidden="true"></span>{kind.label}</p>{/if}
        {#if !located(point)}<p class="map-details-kind">{copy.noCoordinates}</p>{/if}
      </div>
      {#if !$isCompactViewport}<Button variant="ghost" size="icon" aria-label={copy.close} title={copy.close} onclick={close}><X size={16} aria-hidden="true" /></Button>{/if}
    </div>
    {#if photo}<img class="map-details-photo" src={photo} alt={point.label} loading="lazy" />{/if}
    {#if point.detail}<p class="map-details-text">{point.detail}</p>{/if}
    <div class="map-details-actions">
      {#if link?.param && link.value && point.row[link.value] !== null && point.row[link.value] !== undefined}
        <Button variant="primary" size="sm" onclick={() => setParam(link.param ?? '', point.row[link.value ?? ''])}>{link.label || copy.open}</Button>
      {/if}
      {#if canRun(moveAction) && located(point) && rowActionVisible(moveAction, point.row)}
        <Button class="gap-1.5" variant="secondary" size="sm" onclick={() => startMove(point)}><Move size={16} aria-hidden="true" /><span>{moveAction.label ?? copy.move}</span></Button>
      {/if}
      {#each pointActions as action, index (index)}
        <ProfileAction {action} row={point.row} label={point.label} launcher />
      {/each}
    </div>
  </div>
{/snippet}

<style>
  .rich-map { display: flex; min-width: 0; flex-direction: column; gap: .6rem; }
  .map-toolbar { display: flex; flex-wrap: wrap; align-items: center; gap: .5rem; }
  .map-search {
    position: relative; display: flex; flex: 1 1 14rem; align-items: center; gap: .4rem; max-width: 22rem; padding: 0 .65rem;
    border: 1px solid var(--rich-line); border-radius: var(--rich-radius-md, .5rem); background: var(--rich-surface-raised); color: var(--rich-muted);
  }
  .map-search input {
    flex: 1; min-width: 0; min-height: 2.5rem; border: 0; background: transparent; color: var(--rich-text); font-size: max(16px, var(--rich-fs-sm, .875rem)); outline: none;
  }
  .map-search:focus-within { border-color: var(--rich-accent); }
  .map-search-results {
    position: absolute; top: calc(100% + .35rem); left: 0; right: 0; z-index: 1001; display: flex; max-height: 18rem; flex-direction: column;
    overflow-y: auto; padding: .3rem; border: 1px solid var(--rich-line); border-radius: var(--rich-radius-md, .5rem); background: var(--rich-surface-raised);
  }
  .map-search-results :global(.map-search-result) {
    display: flex; align-items: center; justify-content: flex-start; gap: .5rem; width: 100%; min-height: 2.5rem; padding: .25rem .4rem;
    border-radius: var(--rich-radius-sm, .375rem); color: var(--rich-text); text-align: start;
  }
  .map-search-results :global(.map-search-result:hover) { background: var(--rich-accent-soft); }
  .map-result-label { flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .map-result-meta, .map-kind-count { color: var(--rich-text-secondary); font-size: var(--rich-fs-xs, .75rem); white-space: nowrap; }
  .map-search-empty { margin: 0; padding: .5rem; color: var(--rich-text-secondary); font-size: var(--rich-fs-sm, .875rem); }
  .map-kinds { display: flex; flex-wrap: wrap; gap: .35rem; }
  .map-kinds :global(.map-kind) {
    display: inline-flex; align-items: center; gap: .4rem; min-height: 2rem; padding: .2rem .65rem;
    border: 1px solid var(--rich-line); border-radius: var(--rich-radius-pill, 999px); color: var(--rich-text); font-size: var(--rich-fs-sm, .875rem);
  }
  .map-kinds :global(.map-kind[aria-pressed='false']) { opacity: .5; }
  .map-kinds :global(.map-kind[aria-pressed='false'] .map-dot) { background: transparent; }
  .map-dot {
    display: inline-grid; flex: none; place-items: center; width: .95rem; height: .95rem; border: 2px solid var(--marker); border-radius: 50%;
    background: var(--marker); color: white;
  }
  .map-frame { position: relative; overflow: hidden; border: 1px solid var(--rich-line); border-radius: var(--rich-radius-lg, .75rem); background: var(--rich-surface-wash); }
  .map-canvas { position: absolute; inset: 0; z-index: 0; background: var(--rich-surface-wash); font: inherit; }
  .map-canvas.adding, .map-canvas.adding :global(.leaflet-interactive) { cursor: crosshair; }
  .map-message {
    position: absolute; inset: 0; z-index: 500; display: grid; place-items: center; margin: 0; color: var(--rich-text-secondary); pointer-events: none;
  }
  .map-overlay { position: absolute; top: .75rem; right: .75rem; z-index: 1000; }
  .map-hint :global(button) { white-space: nowrap; }
  .map-hint {
    position: absolute; left: 50%; bottom: 1.5rem; z-index: 1000; display: flex; align-items: center; gap: .6rem; max-width: calc(100% - 2rem);
    padding: .45rem .5rem .45rem .85rem; transform: translateX(-50%); border: 1px solid var(--rich-line); border-radius: var(--rich-radius-md, .5rem);
    background: var(--rich-surface-raised); color: var(--rich-text); font-size: var(--rich-fs-sm, .875rem);
  }
  .map-details-card {
    position: absolute; top: .75rem; left: .75rem; z-index: 1000; width: min(20rem, calc(100% - 4.5rem)); max-height: calc(100% - 1.5rem);
    overflow-y: auto; padding: .85rem; border: 1px solid var(--rich-line); border-radius: var(--rich-radius-md, .5rem);
    background: var(--rich-surface-raised); color: var(--rich-text);
  }
  .map-details { display: flex; flex-direction: column; gap: .65rem; min-width: 0; }
  .map-details-head { display: flex; align-items: flex-start; justify-content: space-between; gap: .5rem; }
  .map-details h3 { margin: 0; font-size: var(--rich-fs-md, 1rem); font-weight: var(--rich-fw-semibold, 600); overflow-wrap: anywhere; }
  .map-details-kind { display: flex; align-items: center; gap: .4rem; margin: .2rem 0 0; color: var(--rich-text-secondary); font-size: var(--rich-fs-sm, .875rem); }
  .map-details-photo { width: 100%; max-height: 12rem; object-fit: contain; border-radius: var(--rich-radius-sm, .375rem); background: var(--rich-surface-wash); }
  .map-details-text { margin: 0; white-space: pre-line; overflow-wrap: anywhere; font-size: var(--rich-fs-sm, .875rem); }
  .map-details-actions { display: flex; flex-wrap: wrap; align-items: center; gap: .5rem; }
  .map-footer { display: flex; flex-wrap: wrap; gap: .35rem; margin: 0; color: var(--rich-text-secondary); font-size: var(--rich-fs-xs, .75rem); }
  .map-canvas :global(.rich-map-pin) { background: none; border: 0; }
  .map-canvas :global(.rich-map-marker) {
    display: grid; place-items: center; box-sizing: border-box; width: 22px; height: 22px; margin: 3px; border: 2px solid var(--rich-surface-raised, white);
    border-radius: 50%; background: var(--marker); color: white; box-shadow: 0 0 0 1px color-mix(in srgb, var(--rich-text) 30%, transparent);
  }
  .map-canvas :global(.rich-map-marker.has-icon) { width: 26px; height: 26px; margin: 1px; }
  .map-canvas :global(.rich-map-marker.active) { outline: 3px solid var(--rich-accent); outline-offset: 1px; }
  .map-canvas :global(.rich-map-pin:focus-visible) { outline: 2px solid var(--rich-accent); outline-offset: 2px; border-radius: 50%; }
  .map-canvas :global(.rich-map-cluster) {
    display: grid; place-items: center; width: 100%; height: 100%; box-sizing: border-box; border: 3px solid color-mix(in srgb, var(--rich-accent) 35%, transparent);
    border-radius: 50%; background: var(--rich-accent); background-clip: padding-box; color: var(--rich-on-accent, white);
    font-size: .8rem; font-weight: 600; font-variant-numeric: tabular-nums;
  }
  .map-canvas :global(.leaflet-control-attribution) { font-size: .7rem; }
  :global(.rich-map) :global(.leaflet-container) { font: inherit; }
</style>
