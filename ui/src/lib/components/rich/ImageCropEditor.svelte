<script lang="ts">
  import {
    clampSquare, cropLayout, squareCrop, squareToCrop, type Crop, type SquareCrop,
  } from './image-crop';

  /**
   * Square crop of a photo: drag (or arrow keys) moves the photo under the frame, the wheel,
   * a pinch, the slider or +/- zoom. The frame shows exactly what an avatar will show.
   */
  let { src, value = null, seed = null, label, description = '', disabled = false, onchange, oninit, onerror }: {
    /** The form's crop: null until this editor showed one on the loaded photo. */
    src: string; value?: Crop | null; seed?: Crop | null; label: string; description?: string; disabled?: boolean;
    onchange: (crop: Crop) => void;
    /** The exact square shown once the photo loaded (or the form was reset): it becomes the form's crop. */
    oninit: (crop: Crop) => void;
    /** The photo could not be loaded, so nothing was shown. */
    onerror: () => void;
  } = $props();

  let frame = $state<HTMLDivElement>();
  let natural = $state<{ width: number; height: number } | null>(null);
  let square = $state<SquareCrop | null>(null);
  let failed = $state(false);
  const pointers = new Map<number, { x: number; y: number }>();
  let pinch: { distance: number; side: number } | null = null;

  const shorter = $derived(natural ? Math.min(natural.width, natural.height) : 1);
  const crop = $derived(natural && square ? squareToCrop(square, natural.width, natural.height) : null);
  const layout = $derived(natural && crop ? cropLayout(crop, natural.width, natural.height) : null);
  // Zoom 1 shows the photo's whole shorter side; the slider works on its logarithm.
  const zoom = $derived(square ? shorter / square.side : 1);

  function loaded(event: Event) {
    const image = event.currentTarget as HTMLImageElement;
    natural = { width: image.naturalWidth, height: image.naturalHeight };
    start(value ?? seed);
  }
  function start(from: Crop | null) {
    if (!natural) return;
    square = squareCrop(from, natural.width, natural.height);
    oninit(squareToCrop(square, natural.width, natural.height));
  }
  // A form reset clears the crop: show the seed again and hand back what is shown.
  $effect(() => { if (natural && value === null) start(seed); });
  function update(next: SquareCrop) {
    if (!natural || disabled) return;
    square = clampSquare(next, natural.width, natural.height);
    onchange(squareToCrop(square, natural.width, natural.height));
  }
  /** Move the photo by screen pixels: the crop moves the other way. */
  function pan(dx: number, dy: number) {
    if (!square || !frame) return;
    const scale = square.side / frame.clientWidth;
    update({ ...square, x: square.x - dx * scale, y: square.y - dy * scale });
  }
  function zoomTo(next: number) {
    if (square) update({ ...square, side: shorter / next });
  }
  function down(event: PointerEvent) {
    if (disabled || !square) return;
    frame?.setPointerCapture(event.pointerId);
    pointers.set(event.pointerId, { x: event.clientX, y: event.clientY });
    if (pointers.size === 2) {
      const [a, b] = [...pointers.values()];
      pinch = { distance: Math.hypot(a.x - b.x, a.y - b.y), side: square.side };
    }
  }
  function move(event: PointerEvent) {
    const previous = pointers.get(event.pointerId);
    if (!previous || !square) return;
    pointers.set(event.pointerId, { x: event.clientX, y: event.clientY });
    if (pinch && pointers.size === 2) {
      const [a, b] = [...pointers.values()];
      const distance = Math.hypot(a.x - b.x, a.y - b.y);
      if (distance > 0) update({ ...square, side: pinch.side * pinch.distance / distance });
    } else if (pointers.size === 1) {
      pan(event.clientX - previous.x, event.clientY - previous.y);
    }
  }
  function up(event: PointerEvent) {
    pointers.delete(event.pointerId);
    if (pointers.size < 2) pinch = null;
  }
  function wheel(event: WheelEvent) {
    if (disabled || !square) return;
    event.preventDefault();
    update({ ...square, side: square.side * Math.exp(event.deltaY * .002) });
  }
  function key(event: KeyboardEvent) {
    const step = event.shiftKey ? 40 : 10;
    const moves: Record<string, [number, number]> = {
      ArrowLeft: [step, 0], ArrowRight: [-step, 0], ArrowUp: [0, step], ArrowDown: [0, -step],
    };
    if (moves[event.key]) pan(...moves[event.key]);
    else if (event.key === '+' || event.key === '=') zoomTo(zoom * 1.15);
    else if (event.key === '-') zoomTo(zoom / 1.15);
    else return;
    event.preventDefault();
  }
</script>

<div class="crop-field" role="group" aria-label={label}>
  <span class="text-sm">{label}</span>
  {#if description}<p class="text-xs text-secondary">{description}</p>{/if}
  {#if failed}
    <p class="text-sm text-danger" role="alert">Could not load the photo.</p>
  {:else}
    <!-- svelte-ignore a11y_no_noninteractive_tabindex, a11y_no_noninteractive_element_interactions -->
    <div bind:this={frame} class="crop-frame" class:disabled tabindex={disabled ? -1 : 0} role="application"
      aria-label={`${label}: drag to move the photo, scroll or pinch to zoom`} aria-roledescription="crop editor"
      onpointerdown={down} onpointermove={move} onpointerup={up} onpointercancel={up} onwheel={wheel} onkeydown={key}>
      <img {src} alt="" draggable="false" class:pending={!layout} onload={loaded} onerror={() => { failed = true; natural = null; square = null; onerror(); }}
        style:width={layout ? `${layout.width}%` : undefined} style:height={layout ? `${layout.height}%` : undefined}
        style:left={layout ? `${layout.left}%` : undefined} style:top={layout ? `${layout.top}%` : undefined} />
      <span class="crop-guide" aria-hidden="true"></span>
    </div>
    <label class="crop-zoom text-xs text-secondary">
      <span>Zoom</span>
      <input type="range" min="0" max={Math.log(8)} step="any" value={Math.log(zoom)} disabled={disabled || !square}
        oninput={(event) => zoomTo(Math.exp(Number(event.currentTarget.value)))} />
    </label>
  {/if}
</div>

<style>
  .crop-field { display: flex; flex-direction: column; gap: .5rem; }
  .crop-frame {
    position: relative; width: min(100%, 18rem); aspect-ratio: 1; overflow: hidden; align-self: center;
    border-radius: var(--rich-radius-md, .75rem); background: var(--rich-surface-wash-deep, var(--rich-surface-wash, #8882));
    cursor: grab; touch-action: none; user-select: none; -webkit-user-select: none;
  }
  .crop-frame:active { cursor: grabbing; }
  .crop-frame.disabled { cursor: default; opacity: .7; }
  .crop-frame:focus-visible { outline: 2px solid var(--rich-accent); outline-offset: 2px; }
  .crop-frame img { position: absolute; display: block; max-width: none; pointer-events: none; }
  .crop-frame img.pending { visibility: hidden; }
  /* The round avatar inside the square one; both shapes show the same crop. */
  .crop-guide { position: absolute; inset: 0; border-radius: 50%; box-shadow: 0 0 0 100vmax rgb(var(--color-scrim) / .32); pointer-events: none; }
  .crop-zoom { display: flex; align-items: center; gap: .6rem; width: min(100%, 18rem); align-self: center; }
  .crop-zoom input { flex: 1; accent-color: var(--rich-accent); }
</style>
