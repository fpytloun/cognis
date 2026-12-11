import { defineConfig } from '@playwright/test';
import base from './playwright.config';

// The controller's real frame shell served through routed requests; no server.
export default defineConfig({
  ...base,
  testMatch: ['custom-frame-backdrop.spec.ts'],
  testIgnore: [],
  grepInvert: undefined,
  retries: 0,
  use: { ...base.use, serviceWorkers: 'block' },
  projects: [
    { name: 'chromium', use: { browserName: 'chromium' } },
    { name: 'webkit', use: { browserName: 'webkit' } },
  ],
});
