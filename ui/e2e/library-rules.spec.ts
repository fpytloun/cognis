import { expect, test, type Page } from '@playwright/test';
import type { LifecycleRule, LifecycleRuleInput, LifecycleRun, LifecycleRunItem, PreviewRequest } from '../src/lib/library-rules';
import { installLibraryFixture, installLibraryRoutes, libraryCatalog } from './library-fixture';

const shots = '/tmp/library-rules-shots';
const OWNER = 'owner@cognis.test';
const overflow = (page: Page) => page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth);

const RUN: LifecycleRun = {
  run_id: 'lcrun_1', sweep_id: 'lcs_1', rule_id: 'lcr_images', rule_revision: 1, state: 'monitor', action: 'trash_documents',
  outcome: 'completed', started_at: '2026-12-04T10:00:00Z', finished_at: '2026-12-04T10:00:02Z',
  matched: 3, planned: 3, trashed: 0, would_trash: 2, bytes: 3 * 1024 * 1024, stored_bytes: 0, skipped_in_use: 1, skipped_held: 0,
  skipped_not_ready: 0, skipped_changed: 0, failed: 0, capped: 0, regex_timeouts: 0, items_truncated: 0, duration_ms: 900,
};
const ITEMS: LifecycleRunItem[] = [
  { item_id: 'lcrun_1:000001', run_id: 'lcrun_1', content_kind: 'artifact', lineage_id: 'att_old_render', target_id: 'att_old_render',
    owner_email: OWNER, action: 'trash_documents', outcome: 'would_trash', reason: null, uses: [], trash_id: null, revision: null,
    original_bytes: 2 * 1024 * 1024, created_at: '2026-12-04T10:00:02Z' },
  { item_id: 'lcrun_1:000002', run_id: 'lcrun_1', content_kind: 'artifact', lineage_id: 'att_floor_plan', target_id: 'att_floor_plan',
    owner_email: OWNER, action: 'trash_documents', outcome: 'blocked_in_use', reason: 'in_use',
    uses: [{ user_kind: 'document', ref_kind: 'media', count: 1 }], trash_id: null, revision: null,
    original_bytes: 1024 * 1024, created_at: '2026-12-04T10:00:02Z' },
];
const SWITCHES = [{ category: 'content', items: [
  { key: 'content.lifecycle_enabled', value: true }, { key: 'content.lifecycle_sweep_minutes', value: 60 },
  { key: 'content.lifecycle_max_trash_per_sweep', value: 500 },
  { key: 'content.trash_retention_days', value: 7 },
] }];
const forbidden = { status: 403, json: { detail: { code: 'forbidden', message: 'Only an administrator can do this.' } } };

function stored(input: LifecycleRuleInput, id: string, owner: string | null): LifecycleRule {
  const now = new Date().toISOString();
  const gated = input.level === 'instance' && input.action.type === 'trash_documents' && input.state === 'monitor';
  return {
    rule_id: id, level: input.level, owner_email: owner, mode: input.mode, state: input.state, name: input.name, position: 0,
    conditions: input.conditions, conditions_redacted: false, action: input.action, revision: 1,
    monitor_since: input.state === 'monitor' ? now : null,
    activation_allowed_at: gated ? new Date(Date.now() + 7 * 86_400_000).toISOString() : null,
    editable: true, created_by: OWNER, created_at: now, updated_by: OWNER, updated_at: now, last_run: null, trashed_this_month: 0,
  };
}

interface Server { role: 'admin' | 'user'; created: LifecycleRuleInput[]; previews: PreviewRequest[] }

/**
 * A server-shaped rules API: one monitored rule of the person; instance rules are admin-only, gated
 * for 7 days, and shown to everyone else read-only through `level=applicable`.
 */
async function installRules(page: Page, role: Server['role']): Promise<Server> {
  const server: Server = { role, created: [], previews: [] };
  await installLibraryRoutes(page, libraryCatalog.map((item) => ({ ...item })));
  await page.route('**/api/auth/me', (route) => route.fulfill({ json: { email: OWNER, name: 'Filip', role: server.role } }));
  await page.route((url) => url.pathname === '/api/v1/settings', (route) =>
    route.fulfill(server.role === 'admin' ? { json: SWITCHES } : forbidden));
  const mine: LifecycleRule[] = [{
    ...stored({ level: 'user', name: 'Old renders', mode: null, state: 'monitor', action: { type: 'trash_documents' },
      conditions: { all: [{ field: 'kind', op: 'eq', value: 'image' }, { field: 'access_age', op: 'older_than', value: '180d' }] } },
    'lcr_images', OWNER),
    last_run: RUN,
  }];
  const instance: LifecycleRule[] = [];
  await page.route('**/api/v1/content-lifecycle/**', (route) => {
    const request = route.request();
    const url = new URL(request.url());
    const path = url.pathname.replace('/api/v1/content-lifecycle', '');
    if (path === '/rules' && request.method() === 'GET') {
      const level = url.searchParams.get('level');
      if (level === 'instance') return route.fulfill(server.role === 'admin' ? { json: instance } : forbidden);
      if (level === 'applicable') {
        return route.fulfill({ json: instance.map((rule) => ({
          ...rule, editable: false, created_by: null, updated_by: null, last_run: null, trashed_this_month: null,
        })) });
      }
      return route.fulfill({ json: mine });
    }
    if (path === '/rules' && request.method() === 'POST') {
      const body = request.postDataJSON() as LifecycleRuleInput;
      if (body.level === 'instance' && server.role !== 'admin') return route.fulfill(forbidden);
      server.created.push(body);
      const rule = stored(body, `lcr_new_${server.created.length}`, body.level === 'user' ? OWNER : null);
      (body.level === 'instance' ? instance : mine).push(rule);
      return route.fulfill({ status: 201, json: rule });
    }
    if (path === '/rules/preview') {
      const body = request.postDataJSON() as PreviewRequest;
      server.previews.push(body);
      return route.fulfill({ json: {
        scope: body.scope ?? 'mine', rule_id: body.rule_id ?? null, computed_at: new Date().toISOString(), ready: true,
        matched: 3, planned: 3, would_trash: 2, original_bytes: 3 * 1024 * 1024, stored_bytes: 0, skipped_in_use: 1,
        skipped_held: 0, regex_timeouts: 0,
        samples: [
          { content_kind: 'artifact', lineage_id: 'att_old_render', target_id: 'att_old_render', revision: null, title: 'Lobby render v1.png',
            owner_email: OWNER, action: 'trash_documents', decision: 'would_trash', original_bytes: 2 * 1024 * 1024, stored_bytes: null, uses: [] },
          { content_kind: 'artifact', lineage_id: 'att_floor_plan', target_id: 'att_floor_plan', revision: null, title: 'Ground floor plan.png',
            owner_email: OWNER, action: 'trash_documents', decision: 'in_use', original_bytes: 1024 * 1024, stored_bytes: null,
            uses: [{ user_kind: 'document', ref_kind: 'media', count: 1 }] },
        ],
        groups: [],
      } });
    }
    if (path === '/rules/lcr_images/runs') return route.fulfill({ json: { runs: [RUN], next_cursor: null } });
    if (path === '/runs/lcrun_1/items') return route.fulfill({ json: { items: ITEMS, next_cursor: null } });
    const edited = path.match(/^\/rules\/([^/]+)$/);
    if (edited && request.method() === 'PUT') {
      const body = request.postDataJSON() as { rule: LifecycleRuleInput; expected_revision: number };
      const index = mine.findIndex((rule) => rule.rule_id === edited[1]);
      expect(body.expected_revision).toBe(mine[index].revision);
      mine[index] = { ...mine[index], state: body.rule.state, revision: mine[index].revision + 1 };
      return route.fulfill({ json: mine[index] });
    }
    return route.fulfill({ status: 404, json: { detail: { code: 'not_found', message: 'Not found' } } });
  });
  return server;
}

test('a person creates a rule, previews it, monitors it and activates it, and reads what a run did', async ({ page }, info) => {
  await installLibraryFixture(page);
  const server = await installRules(page, 'user');
  await page.goto('/library?lib_tab=rules&lib_view=1');

  const view = page.getByTestId('lifecycle-rules');
  const renders = view.getByTestId('lifecycle-rule').filter({ hasText: 'Old renders' });
  await expect(renders).toContainText('would move 2 items · 3.0 MB · 1 kept because in use', { timeout: 30_000 });
  await expect(renders).toContainText('file kind is image and last opened more than 180 days ago');
  await expect(view.getByRole('radiogroup', { name: 'Rules' })).toHaveCount(0);
  // With five tabs the tab row scrolls on its own: the Library actions stay in reach
  // and the selected tab is scrolled into view (sub-pixel layout may clip a fraction of a pixel).
  await expect(page.getByRole('button', { name: 'New artifact' })).toBeInViewport({ ratio: 1 });
  await expect(page.getByRole('tab', { name: 'Lifecycle rules' })).toBeInViewport({ ratio: 0.95 });
  expect(await overflow(page)).toBeLessThanOrEqual(0);
  await page.screenshot({ path: `${shots}/${info.project.name}-mine.png`, fullPage: true });

  await renders.getByRole('button', { name: 'Old renders', exact: true }).click();
  const detail = page.getByTestId('rule-detail');
  await detail.getByRole('button', { name: /would move 2 items/ }).click();
  await expect(detail.getByText('Kept: in use by 1 document')).toBeVisible();
  await detail.getByText('Kept', { exact: true }).click();
  await expect(detail.getByText('Would move to Trash')).toHaveCount(0);
  expect(await overflow(page)).toBeLessThanOrEqual(0);
  await page.screenshot({ path: `${shots}/${info.project.name}-runs.png` });
  await page.keyboard.press('Escape');
  await expect(detail).toHaveCount(0);

  await view.getByRole('button', { name: 'New rule' }).click();
  const editor = page.getByTestId('rule-editor');
  await editor.getByPlaceholder('For example: Old chat images').fill('Old chat images');
  await editor.getByLabel('Amount').fill('90');
  await expect(editor.getByTestId('rule-preview')).toContainText('it would move 2 items');
  await expect(editor.getByText('Kept: in use by 1 document')).toBeVisible();
  expect(await overflow(page)).toBeLessThanOrEqual(0);
  await page.screenshot({ path: `${shots}/${info.project.name}-editor.png` });
  await editor.getByRole('button', { name: 'Save' }).click();
  await expect(page.getByText('Rule “Old chat images” added')).toBeVisible();

  const added = view.getByTestId('lifecycle-rule').filter({ hasText: 'Old chat images' });
  await expect(added).toContainText('Not run yet.');
  await added.getByRole('radiogroup', { name: 'State of Old chat images' }).getByText('Active').click();
  const confirm = page.getByRole('dialog').filter({ hasText: 'Activate “Old chat images”?' });
  await confirm.getByRole('button', { name: 'Activate' }).click();
  await expect(page.getByText('“Old chat images” is now active')).toBeVisible();
  await expect(added.getByRole('radiogroup', { name: 'State of Old chat images' }).getByLabel('Active')).toBeChecked();
  expect(server.created).toEqual([{
    level: 'user', name: 'Old chat images', mode: null, state: 'monitor',
    conditions: { field: 'access_age', op: 'older_than', value: '90d' }, action: { type: 'trash_documents' },
  }]);
});

test('an admin’s instance rule waits 7 days in monitor, and a person sees it locked with a preview for their content', async ({ page }, info) => {
  await installLibraryFixture(page);
  const server = await installRules(page, 'admin');
  await page.goto('/library?lib_tab=rules&lib_view=1');

  const view = page.getByTestId('lifecycle-rules');
  await view.getByRole('radiogroup', { name: 'Rules' }).getByText('Instance').click({ timeout: 30_000 });
  await expect(page).toHaveURL(/lib_rules=instance/);
  await expect(view.getByTestId('lifecycle-switches')).toContainText('Lifecycle rules are on: they run every 60 minutes');
  await view.getByRole('button', { name: 'New rule for everyone' }).click();
  const editor = page.getByTestId('rule-editor');
  await editor.getByPlaceholder('For example: Old chat images').fill('Unused exports');
  await editor.getByLabel('Amount').fill('365');
  await expect(editor.getByRole('radiogroup', { name: 'Rule state' }).getByLabel('Active')).toBeDisabled();
  await expect(editor.getByTestId('rule-gate')).toContainText('spend 7 days in monitor first');
  await expect(editor.getByTestId('rule-preview')).toContainText('it would move 2 items');
  await editor.getByRole('button', { name: 'Save' }).click();

  const added = view.getByTestId('lifecycle-rule').filter({ hasText: 'Unused exports' });
  await expect(added).toContainText(/Can be activated from .* \(7 days left in monitor\)/);
  await expect(added.getByRole('radiogroup', { name: 'State of Unused exports' }).getByLabel('Active')).toBeDisabled();
  expect(server.created).toEqual([{
    level: 'instance', name: 'Unused exports', mode: 'default', state: 'monitor',
    conditions: { field: 'access_age', op: 'older_than', value: '365d' }, action: { type: 'trash_documents' },
  }]);
  expect(server.previews.at(-1)?.scope).toBe('instance');
  expect(await overflow(page)).toBeLessThanOrEqual(0);
  await page.screenshot({ path: `${shots}/${info.project.name}-instance.png`, fullPage: true });

  // The same Library as a person without the admin role: an Instance link opens Mine.
  server.role = 'user';
  await page.goto('/library?lib_tab=rules&lib_view=1&lib_rules=instance');
  const locked = view.getByTestId('applied-rule').filter({ hasText: 'Unused exports' });
  await expect(locked).toContainText('Default', { timeout: 30_000 });
  await expect(view.getByRole('radiogroup', { name: 'Rules' })).toHaveCount(0);
  await expect(locked.getByRole('button', { name: 'Edit' })).toHaveCount(0);
  await expect(locked.getByRole('radiogroup')).toHaveCount(0);
  await locked.getByRole('button', { name: 'Preview for my content' }).click();
  const detail = page.getByTestId('rule-detail');
  await expect(detail.getByTestId('rule-preview')).toContainText('it would move 2 items');
  await expect(detail.getByRole('radiogroup', { name: 'Show' })).toHaveCount(0);
  expect(server.previews.at(-1)).toEqual({ rule_id: 'lcr_new_1', scope: 'mine' });
  expect(await overflow(page)).toBeLessThanOrEqual(0);
  await page.screenshot({ path: `${shots}/${info.project.name}-locked.png` });
});
