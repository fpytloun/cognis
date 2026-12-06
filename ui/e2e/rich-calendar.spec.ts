import { expect, test, type Page } from '@playwright/test';

type Runs = { action: string; inputs: Record<string, unknown> }[];

async function open(page: Page) {
  await page.clock.setFixedTime(new Date('2026-03-10T10:00:00Z'));
  await page.goto('/e2e/fixtures/rich-calendar/index.html');
  const calendar = page.locator('[data-rich-block-type="calendar"]');
  // The first load compiles the dev bundle.
  await expect(calendar.getByRole('heading', { name: 'March 2026', exact: true })).toBeVisible({ timeout: 60_000 });
  return calendar;
}

const mobile = (page: Page) => (page.viewportSize()?.width ?? 1440) < 768;
const day = (calendar: ReturnType<Page['locator']>, iso: string) => calendar.locator(`[data-day="${iso}"]`);
const details = (page: Page, calendar: ReturnType<Page['locator']>, name: string) =>
  mobile(page) ? page.getByRole('dialog', { name }) : calendar.getByRole('dialog', { name });

/** Opens an event of a day: a chip on wide screens, the tapped day's list on phones. */
async function openEvent(page: Page, calendar: ReturnType<Page['locator']>, iso: string, name: string) {
  if (mobile(page)) {
    await day(calendar, iso).getByRole('button').first().click();
    await calendar.locator('.cal-day-list').getByRole('button', { name: new RegExp(name) }).click();
  } else {
    await day(calendar, iso).getByRole('button', { name }).click();
  }
  return details(page, calendar, name);
}

test('yearly events show their number in the month and their link sets the param', async ({ page }) => {
  const calendar = await open(page);
  await expect(day(calendar, '2026-03-10')).toHaveClass(/today/);
  const birthday = await openEvent(page, calendar, '2026-03-14', 'Jan Novák');
  await expect(birthday).toContainText('Birthday no. 76');
  await expect(birthday).toContainText('since 14/03/1950');
  await expect(birthday).toContainText('Born in Třebíč');
  await birthday.getByRole('button', { name: 'Open person' }).click();
  await expect.poll(() => page.evaluate(() => (window as unknown as { __calParams: Record<string, unknown> }).__calParams.person)).toBe('I1');
});

test('a multi-day one-off event fills its days and does not repeat', async ({ page }) => {
  const calendar = await open(page);
  if (mobile(page)) {
    for (const iso of ['2026-03-05', '2026-03-08']) await expect(day(calendar, iso).locator('.cal-dot')).toHaveCount(1);
    await expect(day(calendar, '2026-03-04').locator('.cal-dot')).toHaveCount(0);
  } else {
    for (const iso of ['2026-03-05', '2026-03-06', '2026-03-07', '2026-03-08']) {
      await expect(day(calendar, iso).getByRole('button', { name: 'Trip to Šumava' })).toBeVisible();
    }
    await expect(day(calendar, '2026-03-09').getByRole('button', { name: 'Trip to Šumava' })).toHaveCount(0);
  }
  await calendar.getByRole('button', { name: 'Next month' }).click();
  await calendar.getByRole('button', { name: 'Previous month' }).click();
  await calendar.getByRole('button', { name: 'Previous month' }).click();
  await expect(calendar.getByRole('heading', { name: 'February 2026', exact: true })).toBeVisible();
  // February 29 falls on February 28 outside leap years.
  const leap = await openEvent(page, calendar, '2026-02-28', 'Leap Anna');
  await expect(leap).toContainText('Birthday no. 74');
  await page.keyboard.press('Escape');
  await expect(page.getByRole('dialog', { name: 'Leap Anna' })).toHaveCount(0);
  await calendar.getByRole('button', { name: 'Today' }).click();
  await expect(calendar.getByRole('heading', { name: 'March 2026', exact: true })).toBeVisible();
});

test('a crowded day collapses into more and lists all its events', async ({ page }) => {
  test.skip(mobile(page), 'Phones show dots for every day.');
  const calendar = await open(page);
  await expect(day(calendar, '2026-03-25').locator('.cal-chip')).toHaveCount(2);
  await day(calendar, '2026-03-25').getByRole('button', { name: '+2 more' }).click();
  await expect(calendar.locator('.cal-day-list .cal-entry')).toHaveCount(4);
});

test('the agenda lists upcoming occurrences from today with their numbers', async ({ page }) => {
  const calendar = await open(page);
  await calendar.getByRole('button', { name: 'Agenda' }).click();
  const entries = calendar.locator('.cal-agenda .cal-entry');
  // An event running since yesterday is listed on today and keeps its full range.
  await expect(entries.first()).toContainText('Exhibition');
  await expect(entries.first().locator('.cal-entry-day')).toHaveText('10');
  await expect(entries.first()).toContainText('09/03/2026 – 12/03/2026');
  await expect(entries.nth(1)).toContainText('Karel Novák');
  await expect(entries.nth(1)).toContainText('25th anniversary');
  await expect(entries.nth(2)).toContainText('Jan Novák');
  await expect(entries.nth(3)).toContainText('51 years married');
  // The past trip is gone; next year's occurrences are within the 365-day horizon, the next March 10 is not.
  await expect(calendar.locator('.cal-agenda')).not.toContainText('Trip to Šumava');
  await expect(calendar.locator('.cal-agenda').getByRole('heading', { name: 'February 2027', exact: true })).toBeVisible();
  await expect(calendar.locator('.cal-agenda').getByText('26th anniversary')).toHaveCount(0);
});

test('category filters and search narrow the events', async ({ page }) => {
  const calendar = await open(page);
  await calendar.getByRole('button', { name: 'Agenda' }).click();
  await calendar.getByRole('group', { name: 'Categories' }).getByRole('button', { name: /Birthdays/ }).click();
  await expect(calendar.locator('.cal-agenda')).not.toContainText('Jan Novák');
  await expect(calendar.locator('.cal-agenda')).toContainText('Karel Novák');
  await calendar.getByRole('searchbox', { name: 'Search events' }).fill('meeting 2');
  await expect(calendar.locator('.cal-agenda .cal-entry')).toHaveCount(1);
  await expect(calendar.locator('.cal-agenda .cal-entry')).toContainText('Meeting 2');
});

test('add mode opens the add form prefilled with the clicked day', async ({ page }) => {
  const calendar = await open(page);
  await calendar.getByRole('button', { name: 'Add event' }).click();
  await expect(calendar.getByRole('status').filter({ hasText: 'Click the day' })).toBeVisible();
  await day(calendar, '2026-03-18').getByRole('button').first().click();
  const form = page.getByRole('dialog', { name: 'Add event' });
  await expect(form).toBeVisible();
  await expect(form.getByLabel('Date')).toHaveValue('2026-03-18');
  await form.getByLabel('Title').fill('Garden party');
  await form.getByRole('button', { name: 'Add event' }).click();
  await expect(form).toHaveCount(0);
  await expect.poll(() => page.evaluate(() => (window as unknown as { __calRuns: Runs }).__calRuns))
    .toEqual([{ action: 'add_event', inputs: { date: '2026-03-18', title: 'Garden party' } }]);
  if (!mobile(page)) await expect(day(calendar, '2026-03-18').getByRole('button', { name: 'Garden party' })).toBeVisible();
  else await expect(day(calendar, '2026-03-18').locator('.cal-dot')).toHaveCount(1);
});

test('in add mode a click on an event chip adds on that cell, not the event start', async ({ page }) => {
  test.skip(mobile(page), 'Phones show dots, not event chips.');
  const calendar = await open(page);
  await calendar.getByRole('button', { name: 'Add event' }).click();
  await day(calendar, '2026-03-08').getByRole('button', { name: 'Trip to Šumava' }).click();
  await expect(page.getByRole('dialog', { name: 'Add event' }).getByLabel('Date')).toHaveValue('2026-03-08');
});

test('event actions prefill from the event row', async ({ page }) => {
  const calendar = await open(page);
  const wedding = await openEvent(page, calendar, '2026-03-20', 'Jan & Marie');
  await wedding.getByRole('button', { name: 'Edit' }).click();
  const form = page.getByRole('dialog', { name: 'Edit event' });
  await expect(form).toBeVisible();
  await expect(form.getByLabel('Id')).toHaveValue('marriage:1');
  await expect(form.getByLabel('Title')).toHaveValue('Jan & Marie');
  // Escape closes only the form; the event detail it was opened from stays.
  await page.keyboard.press('Escape');
  await expect(form).toHaveCount(0);
  await expect(details(page, calendar, 'Jan & Marie')).toBeVisible();
});

test('details use a bottom sheet on phones and a card on wide screens', async ({ page }) => {
  const calendar = await open(page);
  await openEvent(page, calendar, '2026-03-14', 'Jan Novák');
  if (mobile(page)) {
    await expect(page.getByRole('dialog', { name: 'Jan Novák' })).toBeVisible();
    await expect(calendar.locator('.cal-details-card')).toHaveCount(0);
    // The month fits the phone width.
    const width = await calendar.locator('.cal-grid').evaluate(grid => grid.scrollWidth - grid.clientWidth);
    expect(width).toBeLessThanOrEqual(1);
  } else {
    await expect(calendar.locator('.cal-details-card')).toBeVisible();
    await page.keyboard.press('Escape');
    await expect(calendar.locator('.cal-details-card')).toHaveCount(0);
  }
});
