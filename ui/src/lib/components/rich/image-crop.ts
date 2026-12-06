/**
 * Image crops as Rich documents exchange them: `[x1, y1, x2, y2]` in percent of the
 * image, top left to bottom right (the `<photo column>_crop` row column and the
 * `image_crop` action input). Mirrors `crop_region` on the server.
 */
import type { RichMediaWidth } from '$lib/rich-deliverable';

export type Crop = [number, number, number, number];
const WIDTHS: RichMediaWidth[] = [160, 320, 640, 960, 1280, 1920];
/** Deepest zoom of the crop editor: the crop side as a fraction of the image's shorter side. */
export const MIN_CROP_FRACTION = 1 / 8;

/** The value as a crop, or null when it is not a valid one. */
export function cropRegion(value: unknown): Crop | null {
  if (!Array.isArray(value) || value.length !== 4) return null;
  if (!value.every(item => typeof item === 'number' && Number.isFinite(item) && item >= 0 && item <= 100)) return null;
  const [x1, y1, x2, y2] = value as Crop;
  return x1 < x2 && y1 < y2 ? [x1, y1, x2, y2] : null;
}

/**
 * Placement of an image of `width` x `height` pixels in a square frame so that the
 * crop covers the frame (its shorter side fills it, centred on the crop), in percent
 * of the frame. The image never leaves a gap at the frame's edges.
 */
export function cropLayout(crop: Crop, width: number, height: number) {
  const [x1, y1, x2, y2] = crop;
  const side = Math.min((x2 - x1) / 100 * width, (y2 - y1) / 100 * height);
  const imageWidth = width / side * 100;
  const imageHeight = height / side * 100;
  const clamp = (value: number, size: number) => Math.min(0, Math.max(100 - size, value));
  return {
    width: imageWidth,
    height: imageHeight,
    left: clamp(50 - (x1 + x2) / 200 * imageWidth, imageWidth),
    top: clamp(50 - (y1 + y2) / 200 * imageHeight, imageHeight),
  };
}

/** Image width to request for a frame of `frame` pixels that shows only `crop` of it. */
export function cropMediaWidth(crop: Crop | null, frame: number, minimum: RichMediaWidth): RichMediaWidth {
  const zoom = crop ? 100 / Math.min(crop[2] - crop[0], crop[3] - crop[1]) : 1;
  const needed = Math.max(minimum, frame * 2 * zoom);
  return WIDTHS.find(width => width >= needed) ?? 1920;
}

/** A square crop in image pixels: centre and side. */
export interface SquareCrop { x: number; y: number; side: number }

/** The square the editor starts from: inside the crop, else the largest one, a little above centre. */
export function squareCrop(crop: Crop | null, width: number, height: number): SquareCrop {
  if (crop) {
    const [x1, y1, x2, y2] = crop;
    const side = Math.min((x2 - x1) / 100 * width, (y2 - y1) / 100 * height);
    return clampSquare({ x: (x1 + x2) / 200 * width, y: (y1 + y2) / 200 * height, side }, width, height);
  }
  // Portraits usually have the face in the upper part.
  return clampSquare({ x: width / 2, y: height * .4, side: Math.min(width, height) }, width, height);
}

/** Keep the square inside the image and within the editor's zoom range. */
export function clampSquare(square: SquareCrop, width: number, height: number): SquareCrop {
  const shorter = Math.min(width, height);
  const side = Math.min(shorter, Math.max(shorter * MIN_CROP_FRACTION, square.side));
  const within = (value: number, size: number) => Math.min(size - side / 2, Math.max(side / 2, value));
  return { x: within(square.x, width), y: within(square.y, height), side };
}

/** The square as a crop in percent, rounded to hundredths. */
export function squareToCrop(square: SquareCrop, width: number, height: number): Crop {
  const percent = (value: number, size: number) => Math.min(100, Math.max(0, Math.round(value / size * 10000) / 100));
  const half = square.side / 2;
  return [
    percent(square.x - half, width), percent(square.y - half, height),
    percent(square.x + half, width), percent(square.y + half, height),
  ];
}
