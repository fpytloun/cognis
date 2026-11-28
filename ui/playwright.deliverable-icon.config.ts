import { defineConfig, devices } from '@playwright/test';
import base from './playwright.config';

// Library and chat run on the SPA preview; the standalone test serves the
// production standalone bundle (npm run build:standalone) through routed requests.
export default defineConfig({
  ...base,
  testMatch: ['deliverable-icon.spec.ts'],
  testIgnore: [],
  grepInvert: undefined,
  retries: 0,
  reporter: 'list',
  use: { ...base.use, baseURL: 'http://127.0.0.1:4237', serviceWorkers: 'block', bypassCSP: true },
  webServer: {
    command: 'npx vite preview --config vite.spa-preview.config.mjs --host 127.0.0.1 --port 4237 --strictPort',
    url: 'http://127.0.0.1:4237',
    reuseExistingServer: false,
  },
  projects: [
    { name: 'chromium-desktop', use: { ...devices['Desktop Chrome'], viewport: { width: 1440, height: 900 } } },
    { name: 'chromium-phone', use: { ...devices['Pixel 7'], viewport: { width: 390, height: 844 } } },
    { name: 'webkit-iphone', use: { ...devices['iPhone 13'], viewport: { width: 390, height: 844 } } },
  ],
});
