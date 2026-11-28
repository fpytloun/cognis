import { defineConfig } from '@playwright/test';
import base from './playwright.config';

export default defineConfig({
  ...base,
  testMatch: ['rich-product-comparison.spec.ts'],
  testIgnore: [],
  grepInvert: undefined,
  retries: 0,
  // Serves the production standalone bundle (npm run build:standalone) and a
  // shell rendered by the controller through routed requests; no server.
  use: { ...base.use, serviceWorkers: 'block' },
  projects: [
    { name: 'chromium', use: { browserName: 'chromium' } },
    { name: 'webkit', use: { browserName: 'webkit' } },
  ],
});
