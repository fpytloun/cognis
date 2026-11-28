import { afterEach, describe, expect, it } from 'vitest';
import { ScreenWakeLock } from './utils';

describe('ScreenWakeLock', () => {
  afterEach(() => { Reflect.deleteProperty(navigator, 'wakeLock'); });

  it('does not keep the screen on when released while its request is pending', async () => {
    let grant!: () => void;
    const sentinel = { released: false, release: async () => { sentinel.released = true; }, addEventListener: () => undefined };
    Object.defineProperty(navigator, 'wakeLock', {
      configurable: true,
      value: { request: () => new Promise((resolve) => { grant = () => resolve(sentinel); }) },
    });
    const lock = new ScreenWakeLock();
    const acquiring = lock.acquire();
    await lock.release();
    grant();
    await acquiring;
    expect(sentinel.released).toBe(true);
  });
});
