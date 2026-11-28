import { defineConfig, devices } from '@playwright/test';
import base from './playwright.config';

export default defineConfig({
  ...base,
  testMatch: ['rich-data-table-detail.spec.ts', 'rich-table-layout.spec.ts'],
  testIgnore: [],
  grepInvert: undefined,
  retries: 0,
  reporter: 'list',
  use: { ...base.use, baseURL: 'http://127.0.0.1:6128', colorScheme: 'dark' },
  webServer: {
    command: 'npm run dev -- --config e2e/fixtures/data-table/vite.config.ts --host 127.0.0.1 --port 6128 --strictPort',
    url: 'http://127.0.0.1:6128/e2e/fixtures/data-table/index.html',
    reuseExistingServer: false,
  },
  projects: [
    { name: 'chromium', use: { ...devices['Desktop Chrome'] } },
    { name: 'webkit', use: { ...devices['Desktop Safari'] } },
  ],
});
