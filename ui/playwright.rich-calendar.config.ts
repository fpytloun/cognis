import { defineConfig, devices } from '@playwright/test';
import base from './playwright.config';

// The Rich calendar block on a fixture page with fake data and action clients (dev server, no controller).
export default defineConfig({
  ...base,
  testMatch: ['rich-calendar.spec.ts'],
  testIgnore: [],
  grepInvert: undefined,
  retries: 0,
  // The first page load compiles the dev bundle.
  timeout: 90_000,
  reporter: [['list']],
  use: { ...base.use, baseURL: 'http://127.0.0.1:6132', serviceWorkers: 'block' },
  webServer: {
    command: 'npm run dev -- --config e2e/fixtures/rich-calendar/vite.config.ts --host 127.0.0.1 --port 6132 --strictPort',
    url: 'http://127.0.0.1:6132/e2e/fixtures/rich-calendar/index.html',
    reuseExistingServer: false,
    timeout: 120_000,
  },
  projects: [
    { name: 'chromium-1440', use: { browserName: 'chromium', viewport: { width: 1440, height: 900 } } },
    { name: 'webkit-iphone-390', use: { ...devices['iPhone 14'], viewport: { width: 390, height: 844 } } },
  ],
});
