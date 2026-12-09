import { defineConfig } from '@playwright/test';
import base from './playwright.config';

export default defineConfig({
  ...base,
  testMatch: ['rich-viewer-chrome.spec.ts', 'rich-page-header.spec.ts', 'rich-links.spec.ts', 'content-images.spec.ts'],
  testIgnore: [],
  grepInvert: undefined,
  retries: 0,
  // Fixture routes with intercepted API responses on the static preview.
  use: { ...base.use, baseURL: 'http://127.0.0.1:4228', serviceWorkers: 'block', bypassCSP: true },
  webServer: {
    command: 'npx vite preview --config vite.spa-preview.config.mjs --host 127.0.0.1 --port 4228 --strictPort',
    url: 'http://127.0.0.1:4228',
    reuseExistingServer: false,
  },
  projects: [
    { name: 'chromium', use: { browserName: 'chromium' } },
    { name: 'webkit', use: { browserName: 'webkit' } },
  ],
});
