import { defineConfig } from '@playwright/test';

export default defineConfig({
  testDir: './e2e',
  testMatch: 'dashboard-document-window.spec.ts',
  workers: 1,
  retries: 0,
  timeout: 60_000,
  outputDir: '.doc-window-results',
  use: { baseURL: 'http://127.0.0.1:4179', serviceWorkers: 'block' },
  projects: [
    { name: 'chromium-1440', use: { browserName: 'chromium', viewport: { width: 1440, height: 900 } } },
  ],
  webServer: {
    command: './node_modules/.bin/vite build --config vite.doc-window.config.ts && ./node_modules/.bin/vite preview --config vite.doc-window.config.ts --host 127.0.0.1 --port 4179 --strictPort',
    url: 'http://127.0.0.1:4179',
    reuseExistingServer: false,
    timeout: 240_000,
  },
});
