import { defineConfig, devices } from '@playwright/test';
import base from './playwright.config';

// Embedded document chat in the Library and chat-fullscreen viewers, on the static preview with intercepted APIs.
export default defineConfig({
  ...base,
  testMatch: ['document-chat.spec.ts'],
  testIgnore: [],
  grepInvert: undefined,
  retries: 0,
  reporter: [['list']],
  use: { ...base.use, baseURL: 'http://127.0.0.1:4241', serviceWorkers: 'block', bypassCSP: true },
  webServer: {
    command: 'npx vite preview --config vite.spa-preview.config.mjs --host 127.0.0.1 --port 4241 --strictPort',
    url: 'http://127.0.0.1:4241',
    reuseExistingServer: false,
  },
  projects: [
    { name: 'chromium-390', use: { ...devices['Pixel 7'], viewport: { width: 390, height: 844 } } },
    { name: 'webkit-iphone-390', use: { ...devices['iPhone 14'], viewport: { width: 390, height: 844 } } },
    { name: 'chromium-1440', use: { browserName: 'chromium', viewport: { width: 1440, height: 900 } } },
  ],
});
