import { defineConfig, devices } from '@playwright/test';
import base from './playwright.config';

// Rich chart legends, tooltips and colours on the gallery fixture route (dev server, no controller).
export default defineConfig({
  ...base,
  testMatch: ['rich-charts.spec.ts', 'rich-chart-colors.spec.ts'],
  testIgnore: [],
  grepInvert: undefined,
  retries: 0,
  // The first page load compiles the dev bundle.
  timeout: 90_000,
  reporter: [['list']],
  use: { ...base.use, baseURL: 'http://127.0.0.1:4243', serviceWorkers: 'block', bypassCSP: true },
  webServer: {
    command: 'npx vite dev --host 127.0.0.1 --port 4243 --strictPort',
    url: 'http://127.0.0.1:4243/rich-deliverable-fixture?scenario=chart-quality',
    reuseExistingServer: false,
    timeout: 120_000,
  },
  projects: [
    { name: 'chromium-390', use: { ...devices['Pixel 7'], viewport: { width: 390, height: 844 } } },
    { name: 'webkit-iphone-390', use: { ...devices['iPhone 14'], viewport: { width: 390, height: 844 } } },
    { name: 'chromium-1440', use: { browserName: 'chromium', viewport: { width: 1440, height: 900 } } },
  ],
});
