import { chromium, webkit, devices, expect, test } from '@playwright/test';
import { cpSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { basename, join, resolve } from 'node:path';
import { tmpdir } from 'node:os';
import { parseEnv } from 'node:util';
import { verifiedChromiumLaunchOptions } from '../scripts/lib/verified-chromium.mjs';

const runtime = process.env.RICH_PHONE_RUNTIME;
const profileSource = process.env.RICH_PHONE_PROFILE;
test.skip(!runtime || !profileSource, 'Requires a real loopback Coffee runtime and a profile to copy');
const variants = [
  { name: 'chromium-phone', engine: 'chromium', phone: true },
  { name: 'webkit-phone', engine: 'webkit', phone: true },
  { name: 'chromium-desktop', engine: 'chromium', phone: false },
] as const;

for (const variant of variants) {
  for (const surface of ['standalone', 'library', 'chat'] as const) {
    test(`${variant.name} ${surface}: loading, geometry and viewer controls`, async ({}, info) => {
      const seed = JSON.parse(readFileSync(resolve(runtime!, 'manifest.json'), 'utf8'));
      const coffee = JSON.parse(readFileSync(resolve(runtime!, 'coffee.json'), 'utf8'));
      const secrets = parseEnv(readFileSync(resolve(runtime!, 'private.env'), 'utf8'));
      const base = process.env.RICH_PHONE_BASE_URL ?? seed.base_url;
      expect(['localhost', '127.0.0.1', '[::1]']).toContain(new URL(base).hostname);
      const directory = mkdtempSync(join(tmpdir(), 'rich-phone-profile-'));
      const profile = join(directory, 'profile');
      cpSync(profileSource!, profile, {
        recursive: true, filter: path => !/^Singleton|\.lock$/.test(basename(path)),
      });
      const context = await (variant.engine === 'webkit' ? webkit : chromium).launchPersistentContext(profile, {
        ...(variant.engine === 'chromium' ? await verifiedChromiumLaunchOptions() : {}),
        ...(variant.phone ? {
          viewport: { width: 390, height: 844 }, deviceScaleFactor: 2,
          isMobile: true, hasTouch: true, userAgent: devices['iPhone 13'].userAgent,
        } : { viewport: { width: 1440, height: 1000 } }),
        headless: true, colorScheme: 'dark',
      });
      const page = await context.newPage();
      let release = () => {};
      const barrier = new Promise<void>(resolve => release = resolve);
      const requested: string[] = [];
      try {
        // Install before sign-in: the initial workspace may already prefetch this document.
        await page.route(url => url.pathname.startsWith('/api/')
          && /\/(?:data|view-data)$/.test(url.pathname), async route => {
          requested.push(route.request().method());
          await barrier;
          await route.continue();
        });
        await page.goto(base);
        await page.getByLabel('Email', { exact: true }).fill(seed.users.owner_email);
        await page.getByLabel('Password', { exact: true }).fill(secrets.SHOWCASE_OWNER_PASSWORD!);
        const signedIn = page.waitForResponse(response => new URL(response.url()).pathname === '/api/auth/login'
          && response.request().method() === 'POST');
        await page.getByRole('button', { name: 'Sign in', exact: true }).click();
        expect((await signedIn).status()).toBe(200);
        await expect(page.getByRole('button', { name: 'Sign in', exact: true })).toHaveCount(0);

        if (surface === 'standalone') {
          const url = new URL(coffee.view_url);
          await page.goto(`${base}${url.pathname}${url.search}`);
        } else if (surface === 'library') {
          await page.goto(`${base}/library/deliverable/${coffee.deliverable_id}`);
        } else {
          await page.goto(`${base}${new URL(seed.routes.chat).pathname}?view=work`);
          await page.getByTestId('work-tab-results').click();
          const card = page.getByTestId(`work-deliverable-${coffee.deliverable_id}`);
          await card.getByRole('button', { name: 'Open fullscreen', exact: true }).click();
        }
        const reader = page.locator(surface === 'chat' || (surface === 'library' && variant.phone)
          ? '.rich-full:visible' : '.rich-deliverable:visible');
        await expect(reader.getByRole('heading', { name: 'Good coffee. A living ledger.', exact: true })).toBeVisible();
        await expect.poll(() => requested.length).toBeGreaterThan(0);
        await expect(reader.locator('[data-rich-block-type="dashboard"] .rich-metric').first()).toBeVisible();
        await page.screenshot({ path: info.outputPath('loading.png') });
        expect.soft(await reader.innerText()).not.toMatch(/"bind"|"query"|\{\{|\[object Object\]/);
        release();
        await expect(reader.getByRole('article').filter({ hasText: 'Estimated stock' })).toContainText('568');
        await expect(reader.getByText('Loading data…', { exact: true })).toHaveCount(0);
        await page.evaluate(() => new Promise<void>(resolve => requestAnimationFrame(() => requestAnimationFrame(() => resolve()))));
        await page.screenshot({ path: info.outputPath('loaded.png') });

        const geometry = await page.evaluate(() => {
          const width = document.documentElement.clientWidth;
          const offenders: string[] = [];
          for (const element of Array.from(document.querySelectorAll<HTMLElement>('body *'))) {
            if (!element.checkVisibility({ checkOpacity: true, checkVisibilityCSS: true })) continue;
            const closed = element.closest('details:not([open])');
            if (closed && !closed.querySelector('summary')?.contains(element)) continue;
            const box = element.getBoundingClientRect();
            if (!box.width || box.right <= width + 1) continue;
            let parent = element.parentElement;
            while (parent && parent !== document.body
              && !['auto', 'scroll'].includes(getComputedStyle(parent).overflowX)) parent = parent.parentElement;
            if (!parent || parent === document.body) offenders.push(`${element.tagName}.${element.className}`);
          }
          return { width, documentWidth: document.documentElement.scrollWidth, offenders: offenders.slice(0, 20) };
        });
        expect.soft(geometry.documentWidth, JSON.stringify(geometry)).toBe(geometry.width);
        expect.soft(geometry.offenders).toEqual([]);
        const cards = await reader.locator('[data-rich-block-type="dashboard"] .rich-metric').evaluateAll(elements =>
          elements.slice(0, 4).map(element => {
            const box = element.getBoundingClientRect(); return { top: box.top, bottom: box.bottom, height: box.height };
          }));
        expect.soft(cards).toHaveLength(4);
        expect.soft(Math.max(...cards.map(card => card.height))).toBeLessThan(220);
        for (let index = 1; index < cards.length; index++)
          expect.soft(cards[index].top - cards[index - 1].bottom).toBeLessThanOrEqual(32);
        const chrome = reader.getByTestId('document-toolbar');
        const icons = await chrome.locator('button:visible, summary:visible').evaluateAll(elements =>
          elements.filter(element => element.querySelector('svg') && !element.textContent?.trim()).map(element => {
            const box = element.getBoundingClientRect(), style = getComputedStyle(element);
             return { width: box.width, height: box.height, radius: style.borderRadius, border: style.borderWidth,
               background: style.backgroundColor, borderColor: style.borderColor };
          }));
        expect.soft(icons.length).toBeGreaterThan(1);
         expect.soft(new Set(icons.map(icon => JSON.stringify(icon))).size, JSON.stringify(icons)).toBe(1);
        writeFileSync(info.outputPath('geometry.json'), JSON.stringify({ variant: variant.name, surface, geometry, cards, icons }, null, 2));
        if (variant.phone && surface !== 'standalone') {
          await expect(chrome.getByRole('button', { name: /Revision \d+ of \d+/ })).toHaveCount(0);
          await chrome.getByLabel('More document actions', { exact: true }).click({ timeout: 10_000 });
          await expect(page.getByRole('button', { name: /Revision \d+ of \d+/ })).toBeVisible();
          await page.screenshot({ path: info.outputPath('revisions-menu.png') });
        }
        if (variant.phone) {
          await page.keyboard.press('Escape');
          await reader.getByText('Filters', { exact: true }).click();
          const filters = reader.locator('.rich-filter-group');
          await expect(filters.getByLabel('period start', { exact: true })).toBeVisible();
          await filters.scrollIntoViewIfNeeded();
          await page.screenshot({ path: info.outputPath('filters.png') });
          const dates = await filters.locator('input[type="date"]').evaluateAll(elements =>
            elements.map(element => element.getBoundingClientRect().top));
          expect.soft(dates[0]).toBe(dates[1]);
          await expect(filters.getByRole('button', { name: 'Save filters as defaults', exact: true })).toHaveCount(0);
          const updated = page.waitForResponse(response => new URL(response.url()).pathname.startsWith('/api/')
            && /\/(?:data|view-data)$/.test(new URL(response.url()).pathname) && response.status() === 200);
          await filters.getByRole('button', { name: 'Off', exact: true }).click();
          await updated;
          await expect(filters.getByRole('button', { name: 'On', exact: true })).toBeVisible();
          await expect(filters.getByRole('button', { name: 'Save filters as defaults', exact: true })).toHaveCount(1);
          expect.soft(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(390);
          await page.screenshot({ path: info.outputPath('filters-changed.png') });
        }
      } finally {
        release();
        await context.close();
        rmSync(directory, { recursive: true, force: true });
      }
    });
  }
}
