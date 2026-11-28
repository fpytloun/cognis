import { defineConfig, devices } from '@playwright/test';
import base from './playwright.config';

export default defineConfig({
  ...base,
  testMatch: ['time-range-consumers.spec.ts'],
  testIgnore: [],
  grepInvert: undefined,
  retries: 0,
  reporter: 'list',
  use: { ...base.use, baseURL: 'http://127.0.0.1:6131', locale: 'cs-CZ', timezoneId: 'Europe/Prague' },
  webServer: {
    command: 'npm run dev -- --config e2e/fixtures/time-range/vite.config.ts --host 127.0.0.1 --port 6131 --strictPort',
    url: 'http://127.0.0.1:6131/e2e/fixtures/time-range/index.html',
    reuseExistingServer: false,
    timeout: 180_000,
  },
  projects: [
    { name: 'chromium', use: { ...devices['Desktop Chrome'], viewport: { width: 1440, height: 900 } } },
    { name: 'webkit', use: { ...devices['Desktop Safari'], viewport: { width: 1440, height: 900 } } },
    { name: 'chromium-phone', use: { ...devices['Pixel 7'], viewport: { width: 390, height: 844 } } },
    { name: 'webkit-phone', use: { ...devices['iPhone 13'] } },
  ],
});
