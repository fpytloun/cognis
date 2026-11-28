<script lang="ts">
  import { onDestroy } from 'svelte';
  import Button from '$lib/components/ui/Button.svelte';
  import { AVATAR_MAX_ZOOM, type AvatarFrame, clampFrame, initialFrame, renderAvatar, zoomFrame } from '$lib/avatar-crop';

  /** Frame a chosen image as an avatar; `onApply` receives the cropped square image. */
  let { file, round = true, busy = false, onApply, onCancel, onError }: {
    file: File;
    /** Mask shape only; the uploaded image is always the full square. */
    round?: boolean;
    busy?: boolean;
    onApply: (cropped: File) => void | Promise<void>;
    onCancel: () => void;
    onError: (message: string) => void;
  } = $props();

  const VIEWPORT = 224;
  const PAN_STEP = 12;
  let image = $state<HTMLImageElement | null>(null);
  let frame = $state<AvatarFrame>({ x: 0, y: 0, zoom: 1 });
  let drag: { pointerId: number; x: number; y: number; frame: AvatarFrame } | null = null;
  let objectUrl: string | null = null;

  $effect(() => {
    const url = URL.createObjectURL(file);
    objectUrl = url;
    const next = new Image();
    // An <img> renders SVG inertly, without scripts or external loads.
    next.src = url;
    const unreadable = () => {
      if (objectUrl === url) onError('This image cannot be opened. Use a PNG, JPEG, WebP or SVG image.');
    };
    next.decode().then(() => {
      if (objectUrl !== url) return;
      // An SVG without width/height decodes with no intrinsic size and cannot be framed.
      if (!next.naturalWidth || !next.naturalHeight) return unreadable();
      image = next;
      frame = initialFrame({ width: next.naturalWidth, height: next.naturalHeight }, VIEWPORT);
    }, unreadable);
    return () => {
      URL.revokeObjectURL(url);
      if (objectUrl === url) objectUrl = null;
      image = null;
    };
  });
  onDestroy(() => { objectUrl = null; });

  // Intrinsic pixels: the crop math and canvas source rectangle both use them.
  const size = $derived(image ? { width: image.naturalWidth, height: image.naturalHeight } : null);
  const scale = $derived(size ? (VIEWPORT / Math.min(size.width, size.height)) * frame.zoom : 1);

  function pan(dx: number, dy: number, from = frame): void {
    if (size) frame = clampFrame(size, VIEWPORT, { ...from, x: from.x + dx, y: from.y + dy });
  }

  function zoomTo(zoom: number, cx?: number, cy?: number): void {
    if (size) frame = zoomFrame(size, VIEWPORT, frame, zoom, cx, cy);
  }

  function pointerDown(event: PointerEvent): void {
    (event.currentTarget as HTMLElement).setPointerCapture(event.pointerId);
    drag = { pointerId: event.pointerId, x: event.clientX, y: event.clientY, frame };
  }

  function pointerMove(event: PointerEvent): void {
    if (drag?.pointerId === event.pointerId) pan(event.clientX - drag.x, event.clientY - drag.y, drag.frame);
  }

  function pointerUp(event: PointerEvent): void {
    if (drag?.pointerId === event.pointerId) drag = null;
  }

  function wheel(event: WheelEvent): void {
    event.preventDefault();
    const box = (event.currentTarget as HTMLElement).getBoundingClientRect();
    zoomTo(frame.zoom * Math.exp(-event.deltaY / 400), event.clientX - box.left, event.clientY - box.top);
  }

  function keydown(event: KeyboardEvent): void {
    const moves: Record<string, [number, number]> = {
      ArrowLeft: [PAN_STEP, 0], ArrowRight: [-PAN_STEP, 0], ArrowUp: [0, PAN_STEP], ArrowDown: [0, -PAN_STEP],
    };
    if (moves[event.key]) pan(...moves[event.key]);
    else if (event.key === '+' || event.key === '=') zoomTo(frame.zoom * 1.1);
    else if (event.key === '-') zoomTo(frame.zoom / 1.1);
    else return;
    event.preventDefault();
  }

  async function apply(): Promise<void> {
    if (!image || !size) return;
    try {
      await onApply(await renderAvatar(image, size, VIEWPORT, frame));
    } catch (caughtError) {
      onError(caughtError instanceof Error ? caughtError.message : 'Could not prepare the avatar image');
    }
  }
</script>

<div class="space-y-3">
  <!-- A pan/zoom surface, not a pressable action: it takes focus for arrow-key panning. -->
  <!-- svelte-ignore a11y_no_noninteractive_tabindex, a11y_no_noninteractive_element_interactions -->
  <div
    role="application"
    tabindex="0"
    class="relative mx-auto block cursor-grab touch-none select-none overflow-hidden rounded-xl bg-inset outline-none focus-visible:ring-2 focus-visible:ring-accent active:cursor-grabbing"
    style:width="{VIEWPORT}px"
    style:height="{VIEWPORT}px"
    aria-label="Avatar framing. Drag or use the arrow keys to move, scroll or press plus and minus to zoom."
    onpointerdown={pointerDown}
    onpointermove={pointerMove}
    onpointerup={pointerUp}
    onpointercancel={pointerUp}
    onwheel={wheel}
    onkeydown={keydown}
  >
    {#if image}
      <img
        src={image.src}
        alt=""
        draggable="false"
        class="pointer-events-none absolute left-0 top-0 max-w-none origin-top-left"
        style:width="{size?.width}px"
        style:height="{size?.height}px"
        style:transform="translate({frame.x}px, {frame.y}px) scale({scale})"
      />
      <!-- Dim everything outside the avatar shape. -->
      <div class="pointer-events-none absolute inset-0 shadow-[0_0_0_999px_rgb(0_0_0/0.45)] {round ? 'rounded-full' : 'rounded-[25%]'}"></div>
    {:else}
      <span class="flex h-full items-center justify-center text-sm text-muted">Loading image…</span>
    {/if}
  </div>
  <label class="mx-auto flex max-w-56 items-center gap-2 text-xs text-muted">
    <span>Zoom</span>
    <input
      type="range"
      min="1"
      max={AVATAR_MAX_ZOOM}
      step="0.01"
      value={frame.zoom}
      disabled={!image || busy}
      oninput={(event) => zoomTo(Number(event.currentTarget.value))}
      class="w-full accent-accent"
    />
  </label>
  <div class="flex justify-center gap-2">
    <Button size="sm" disabled={!image || busy} onclick={apply}>{busy ? 'Uploading…' : 'Use this avatar'}</Button>
    <Button variant="secondary" size="sm" disabled={busy} onclick={onCancel}>Cancel</Button>
  </div>
</div>
