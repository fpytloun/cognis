import { defineConfig, devices } from '@playwright/test';
import base from './playwright.config';

// Serves the production standalone bundle (npm run build:standalone) and the controller's
// rendered shell and frame through routed requests; no server is needed.
export default defineConfig({
  ...base,
  testMatch: ['standalone-custom-frame.spec.ts'],
  testIgnore: [],
  grepInvert: undefined,
  retries: 0,
  use: { ...base.use, serviceWorkers: 'block' },
  projects: [
    { name: 'chromium', use: { ...devices['Desktop Chrome'] } },
    { name: 'webkit-iphone', use: { ...devices['iPhone 13'] } },
  ],
});
