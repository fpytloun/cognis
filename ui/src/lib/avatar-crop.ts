/** Square avatar framing: the image always covers the viewport, so the crop never shows empty space. */

export const AVATAR_OUTPUT_SIZE = 512;
export const AVATAR_MAX_ZOOM = 4;

export interface AvatarFrame {
  /** Image top-left corner relative to the viewport, in viewport pixels. */
  x: number;
  y: number;
  zoom: number;
}

export interface SourceRect {
  x: number;
  y: number;
  size: number;
}

interface Size {
  width: number;
  height: number;
}

function scale(image: Size, viewport: number, zoom: number): number {
  return (viewport / Math.min(image.width, image.height)) * zoom;
}

function clamp(value: number, min: number, max: number): number {
  return Math.min(max, Math.max(min, value));
}

/** Keep the image covering the viewport after a pan or zoom. */
export function clampFrame(image: Size, viewport: number, frame: AvatarFrame): AvatarFrame {
  const zoom = clamp(frame.zoom, 1, AVATAR_MAX_ZOOM);
  const s = scale(image, viewport, zoom);
  return {
    zoom,
    x: clamp(frame.x, viewport - image.width * s, 0),
    y: clamp(frame.y, viewport - image.height * s, 0),
  };
}

/** The centred frame shown when an image is first loaded. */
export function initialFrame(image: Size, viewport: number): AvatarFrame {
  const s = scale(image, viewport, 1);
  return { zoom: 1, x: (viewport - image.width * s) / 2, y: (viewport - image.height * s) / 2 };
}

/** Change zoom while keeping the viewport point (`cx`, `cy`) on the same image pixel. */
export function zoomFrame(
  image: Size,
  viewport: number,
  frame: AvatarFrame,
  zoom: number,
  cx = viewport / 2,
  cy = viewport / 2,
): AvatarFrame {
  const next = clamp(zoom, 1, AVATAR_MAX_ZOOM);
  const ratio = scale(image, viewport, next) / scale(image, viewport, frame.zoom);
  return clampFrame(image, viewport, {
    zoom: next,
    x: cx - (cx - frame.x) * ratio,
    y: cy - (cy - frame.y) * ratio,
  });
}

/** The square of source pixels the viewport shows. */
export function sourceRect(image: Size, viewport: number, frame: AvatarFrame): SourceRect {
  const s = scale(image, viewport, frame.zoom);
  // `0 - v` rather than `-v`, so an unpanned edge is 0 and not -0.
  return { x: 0 - frame.x / s, y: 0 - frame.y / s, size: viewport / s };
}

/** Render the framed square into an avatar image of at most 512×512 pixels. */
export async function renderAvatar(
  image: CanvasImageSource,
  size: Size,
  viewport: number,
  frame: AvatarFrame,
): Promise<File> {
  const rect = sourceRect(size, viewport, frame);
  const output = Math.max(1, Math.min(AVATAR_OUTPUT_SIZE, Math.round(rect.size)));
  const canvas = document.createElement('canvas');
  canvas.width = canvas.height = output;
  const context = canvas.getContext('2d');
  if (!context) throw new Error('Could not prepare the avatar image');
  context.imageSmoothingQuality = 'high';
  context.drawImage(image, rect.x, rect.y, rect.size, rect.size, 0, 0, output, output);
  // Browsers without WebP encoding return PNG; the file type follows the actual blob.
  const blob = await new Promise<Blob>((resolve, reject) =>
    canvas.toBlob((value) => (value ? resolve(value) : reject(new Error('Could not prepare the avatar image'))), 'image/webp', 0.9),
  );
  const type = blob.type === 'image/webp' ? 'image/webp' : 'image/png';
  return new File([blob], type === 'image/webp' ? 'avatar.webp' : 'avatar.png', { type });
}
