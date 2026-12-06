import { expect, test, type Page } from '@playwright/test';
import { installLibraryFixture } from './library-fixture';

const shots = '/tmp/library-storage-shots';
const overflow = (page: Page) => page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth);

test('the storage strip opens the Analysis tab, which fits the screen', async ({ page }, info) => {
  await installLibraryFixture(page);
  await page.goto('/library?lib_kind=deliverable&lib_group=none&lib_view=1');
  const strip = page.getByTestId('library-storage-strip');
  await expect(strip.getByRole('button', { name: /^Original size: / })).toBeVisible({ timeout: 30_000 });
  await expect(strip.getByRole('button', { name: /^Older revisions: 879 KB, 2 items$/ })).toBeVisible();
  expect(await overflow(page)).toBeLessThanOrEqual(0);
  await page.screenshot({ path: `${shots}/${info.project.name}-strip.png` });

  await strip.getByRole('button', { name: /^Original size: / }).click();
  await expect(page).toHaveURL(/lib_tab=analysis/);
  await expect(page.getByRole('tab', { name: 'Analysis' })).toHaveAttribute('aria-selected', 'true');
  const analysis = page.getByTestId('storage-analysis');
  await expect(analysis.getByRole('group', { name: 'Compression ratio' })).toContainText('Not measured yet');
  const biggest = analysis.getByRole('table', { name: 'Biggest documents' });
  await expect(biggest.getByRole('button', { name: 'Exhibit exports — all stations.zip' })).toBeVisible();
  await expect(analysis.getByRole('table', { name: 'Revision-heavy documents' }).getByRole('button', { name: 'Release readiness review — October' })).toBeVisible();
  await expect(analysis.getByRole('list', { name: 'By project' })).toContainText('Cognis');
  await expect(analysis.getByRole('group', { name: 'Added per day' })).toBeVisible();
  await expect(analysis.getByRole('radio', { name: 'Instance' })).toHaveCount(0);
  expect(await overflow(page)).toBeLessThanOrEqual(0);
  // Long titles truncate, so the size of all revisions stays on screen at every width.
  const allRevisions = (await biggest.getByRole('columnheader', { name: 'All revisions' }).boundingBox())!;
  expect(allRevisions.x + allRevisions.width).toBeLessThanOrEqual(page.viewportSize()!.width);
  await page.screenshot({ path: `${shots}/${info.project.name}-analysis.png`, fullPage: true });

  await biggest.getByRole('button', { name: 'Exhibit exports — all stations.zip' }).click();
  await expect(page).toHaveURL(/lib_item=att_archive&lib_item_kind=artifact/);
  await expect(page.getByTestId('library-resource-modal')).toBeVisible();
});

test('leaving Analysis returns to the list of the chosen kind', async ({ page }) => {
  await installLibraryFixture(page);
  await page.goto('/library?lib_kind=deliverable&lib_group=none&lib_view=1&lib_tab=analysis');
  await expect(page.getByTestId('storage-analysis')).toBeVisible({ timeout: 30_000 });
  await expect(page.getByTestId('library-storage-strip')).toHaveCount(0);
  await page.getByRole('tab', { name: 'Files' }).click();
  await expect(page).not.toHaveURL(/lib_tab=analysis/);
  await expect(page.getByRole('tab', { name: 'Files' })).toHaveAttribute('aria-selected', 'true');
  await expect(page.getByTestId('resource-row').first()).toBeVisible();
  await expect(page.getByTestId('library-storage-strip')).toBeVisible();
});
