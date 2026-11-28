import { defineConfig, devices } from '@playwright/test';
import base from './playwright.config';
import { verifiedChromiumLaunchOptions } from './scripts/lib/verified-chromium.mjs';

// Fixture-backed: serve e2e/fixtures/resource-revisions and point COGNIS_E2E_URL at it.
const { use: baseUse, grepInvert: _grepInvert, testIgnore: _testIgnore, ...shared } = base;
const { launchOptions: _launch, ...use } = baseUse as typeof baseUse & { launchOptions?: unknown };
const chromium = await verifiedChromiumLaunchOptions();

export default defineConfig({
  ...shared,
  retries: 0,
  use: { ...use, serviceWorkers: 'block' },
  testMatch: ['deliverable-revision-menu.spec.ts'],
  projects: [
    { name: 'chromium', use: { browserName: 'chromium', ...chromium } },
    { name: 'webkit-iphone', grep: /390px/, use: { ...devices['iPhone 14'], browserName: 'webkit', defaultBrowserType: 'webkit' } },
    { name: 'webkit-desktop', grep: /1440px/, use: { browserName: 'webkit' } },
  ],
});
