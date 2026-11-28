import { defineConfig, devices } from '@playwright/test';
import base from './playwright.config';

// A shared host can run several worktrees' browsers: DOC_TOOLBAR_PORT keeps this run off another checkout's server.
const port = process.env.DOC_TOOLBAR_PORT ?? '4229';
const origin = `http://127.0.0.1:${port}`;

// Fixture-backed document toolbar checks on the static preview; no live API.
export default defineConfig({
  ...base,
  testMatch: ['document-toolbar.spec.ts', 'rich-header-accent.spec.ts', 'document-toolbar-shots.spec.ts', 'export-srcdoc.spec.ts'],
  testIgnore: [],
  grepInvert: undefined,
  retries: 0,
  reporter: [['list']],
  use: { ...base.use, baseURL: origin, serviceWorkers: 'block', bypassCSP: true },
  webServer: {
    // DOC_TOOLBAR_DEV=1 reuses (or starts) the dev server for fast iteration; qualification uses the build.
    command: process.env.DOC_TOOLBAR_DEV
      ? `npx vite dev --host 127.0.0.1 --port ${port} --strictPort`
      : `npx vite preview --config vite.spa-preview.config.mjs --host 127.0.0.1 --port ${port} --strictPort`,
    url: origin,
    reuseExistingServer: Boolean(process.env.DOC_TOOLBAR_DEV),
  },
  projects: [
    { name: 'chromium-390', use: { ...devices['Pixel 7'], viewport: { width: 390, height: 844 } } },
    { name: 'webkit-iphone-390', use: { ...devices['iPhone 14'], viewport: { width: 390, height: 844 } } },
    { name: 'chromium-1440', use: { browserName: 'chromium', viewport: { width: 1440, height: 900 } } },
    { name: 'webkit-1440', use: { browserName: 'webkit', viewport: { width: 1440, height: 900 } } },
  ],
});
