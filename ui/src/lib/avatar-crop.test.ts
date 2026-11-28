import { describe, expect, it } from 'vitest';
import { clampFrame, initialFrame, sourceRect, zoomFrame } from './avatar-crop';

// A 400×200 landscape photo shown in a 200 px viewport: at zoom 1 it is 400×200 on screen.
const photo = { width: 400, height: 200 };

describe('avatar crop', () => {
  it('starts with the centred square of the shorter side', () => {
    expect(sourceRect(photo, 200, initialFrame(photo, 200))).toEqual({ x: 100, y: 0, size: 200 });
  });

  it('never pans the image off the viewport', () => {
    expect(sourceRect(photo, 200, clampFrame(photo, 200, { x: 50, y: 30, zoom: 1 }))).toEqual({ x: 0, y: 0, size: 200 });
    expect(sourceRect(photo, 200, clampFrame(photo, 200, { x: -900, y: 0, zoom: 1 }))).toEqual({ x: 200, y: 0, size: 200 });
  });

  it('zooms around the viewport centre and limits the zoom range', () => {
    const zoomed = zoomFrame(photo, 200, initialFrame(photo, 200), 2);
    expect(sourceRect(photo, 200, zoomed)).toEqual({ x: 150, y: 50, size: 100 });
    expect(zoomFrame(photo, 200, zoomed, 10).zoom).toBe(4);
    expect(sourceRect(photo, 200, zoomFrame(photo, 200, zoomed, 0.1))).toEqual({ x: 100, y: 0, size: 200 });
  });

  it('keeps the pointer position on the same pixel when zooming there', () => {
    const zoomed = zoomFrame(photo, 200, initialFrame(photo, 200), 2, 0, 0);
    expect(sourceRect(photo, 200, zoomed)).toEqual({ x: 100, y: 0, size: 100 });
  });
});
