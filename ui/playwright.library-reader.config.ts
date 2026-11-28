import { defineConfig, devices } from '@playwright/test';
import base from './playwright.config';

// The Library reader specs intercept every API call, so they run on the static preview build.
export default defineConfig({
  ...base,
  testMatch: ['library.spec.ts', 'document-favorites.spec.ts', 'library-authoring.spec.ts', 'recordings.spec.ts'],
  testIgnore: [],
  grepInvert: undefined,
  fullyParallel: true,
  workers: 4,
  retries: 0,
  reporter: 'list',
  use: { ...base.use, baseURL: 'http://127.0.0.1:4237', serviceWorkers: 'block', bypassCSP: true },
  webServer: {
    command: 'npx vite preview --config vite.spa-preview.config.mjs --host 127.0.0.1 --port 4237 --strictPort',
    url: 'http://127.0.0.1:4237',
    reuseExistingServer: false,
  },
  projects: [
    { name: 'chromium', use: { ...devices['Desktop Chrome'], viewport: { width: 1440, height: 900 } } },
    { name: 'webkit', use: { ...devices['Desktop Safari'], viewport: { width: 1440, height: 900 } } },
    { name: 'chromium-phone', use: { ...devices['Pixel 7'], viewport: { width: 390, height: 844 } } },
    { name: 'webkit-phone', use: { ...devices['iPhone 13'], viewport: { width: 390, height: 844 } } },
  ],
});
