import { expect, test, type Locator, type Page } from '@playwright/test';
import { installLibraryFixture, installLibraryRoutes } from './library-fixture';
import { daysBefore, runsCatalog } from './library-runs-fixture';

const shots = '/tmp/library-runs-shots';
const clock = (at: Date) => `${at.getDate()}. ${at.getMonth() + 1}. ${String(at.getHours()).padStart(2, '0')}:00`;
const overflow = (page: Page) => page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth);

async function openTree(page: Page) {
  await installLibraryFixture(page);
  await installLibraryRoutes(page, runsCatalog);
  await page.goto('/library?lib_kind=artifact&lib_group=project_conversation&lib_view=1');
  await expect(page.getByRole('button', { name: /^Homelab \d+$/ })).toBeVisible({ timeout: 30_000 });
}

/** The folder buttons that are direct children of one branch container. */
const childFolders = (branch: Locator): Locator => branch.locator(':scope > div > div > [data-testid="library-folder"]');

test('a project lists one node per schedule, not one row per run, and pages older runs', async ({ page }, info) => {
  await openTree(page);
  await page.getByRole('button', { name: /^Homelab \d+$/ }).click();
  const watch = page.getByRole('button', { name: /^⟳ Homelab watch · 40 runs · 44 files/ });
  await expect(watch).toBeVisible({ timeout: 30_000 });
  const top = childFolders(page.getByTestId('library-branch').first());
  const labels = (await top.allTextContents()).map((text) => text.replace(/\s+/g, ' ').trim());
  expect(labels).toHaveLength(4);
  expect(new Set(labels).size).toBe(labels.length);
  expect(labels[0]).toMatch(/^⟳ Homelab watch · 40 runs · 44 files 44$/);
  expect(labels.some((label) => /^⟳ Homelab operator · 3 runs · 3 files 3$/.test(label))).toBe(true);
  expect(await overflow(page)).toBeLessThanOrEqual(0);
  await page.screenshot({ path: `${shots}/${info.project.name}-after-collapsed.png` });

  await watch.click();
  const runs = childFolders(page.getByTestId('library-branch').nth(1));
  await expect(runs).toHaveCount(20);
  await expect(runs.first()).toContainText(clock(daysBefore(0)));
  await expect(runs.nth(1)).toContainText(clock(daysBefore(1)));
  const older = page.getByRole('button', { name: 'Show 20 older' });
  await expect(older).toBeVisible();
  await page.screenshot({ path: `${shots}/${info.project.name}-after-expanded.png` });
  await older.click();
  await expect(runs).toHaveCount(40);
  await expect(page.getByRole('button', { name: /^Show \d+ older$/ })).toHaveCount(0);
  await expect(runs.last()).toContainText(clock(daysBefore(39)));

  await runs.first().click();
  await expect(page.getByTestId('resource-row')).toHaveCount(2);
  expect(await overflow(page)).toBeLessThanOrEqual(0);
  await page.screenshot({ path: `${shots}/${info.project.name}-after-run-open.png` });
});

test('a schedule whose runs each made one file lists the files directly, labelled by run date', async ({ page }) => {
  await openTree(page);
  await page.getByRole('button', { name: /^Homelab \d+$/ }).click();
  await page.getByRole('button', { name: /^⟳ Homelab operator · 3 runs · 3 files/ }).click();
  const rows = page.getByTestId('resource-row');
  await expect(rows).toHaveCount(3);
  await expect(page.getByTestId('resource-run')).toHaveText([clock(daysBefore(0)), clock(daysBefore(2)), clock(daysBefore(4))]);
  expect(await overflow(page)).toBeLessThanOrEqual(0);
});

test('searching opens the group that holds the match', async ({ page }) => {
  await openTree(page);
  await page.getByRole('searchbox').fill('operator report');
  await expect(page.getByRole('button', { name: /^⟳ Homelab operator · 3 runs · 3 files/ })).toHaveAttribute('aria-expanded', 'true');
  await expect(page.getByTestId('resource-row')).toHaveCount(3);
});

test('by project and the flat list still work', async ({ page }) => {
  await openTree(page);
  await page.goto('/library?lib_kind=artifact&lib_group=project&lib_view=1');
  await page.getByRole('button', { name: /^Homelab \d+$/ }).click();
  await expect(page.getByTestId('resource-row').first()).toBeVisible();
  await page.goto('/library?lib_kind=artifact&lib_group=none&lib_view=1');
  await expect(page.getByTestId('resource-row').first()).toBeVisible();
});
