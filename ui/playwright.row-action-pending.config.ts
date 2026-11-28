import { defineConfig, devices } from '@playwright/test';
import base from './playwright.config';

export default defineConfig({
  ...base,
  testMatch: ['rich-row-action-pending.spec.ts'],
  testIgnore: [],
  grepInvert: undefined,
  retries: 0,
  reporter: 'list',
  use: { ...base.use, baseURL: 'http://127.0.0.1:6129', colorScheme: 'dark' },
  webServer: {
    command: 'npm run dev -- --config e2e/fixtures/row-action-pending/vite.config.ts --host 127.0.0.1 --port 6129 --strictPort',
    url: 'http://127.0.0.1:6129/e2e/fixtures/row-action-pending/index.html',
    reuseExistingServer: false,
  },
  projects: [
    { name: 'chromium', use: { ...devices['Desktop Chrome'] } },
    { name: 'webkit', use: { ...devices['Desktop Safari'] } },
  ],
});
