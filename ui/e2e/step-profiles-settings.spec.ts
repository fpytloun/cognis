import { expect, test, type Page } from '@playwright/test';

type Profile = {
  profile_id: string;
  name: string;
  description: string;
  mode: 'soft' | 'hard';
  is_custom: boolean;
  is_system: boolean;
  has_override: boolean;
  revision: number;
  config: Record<string, unknown>;
  usage: Record<string, number>;
};

function profile(id: string, name: string, overrides: Partial<Profile> = {}): Profile {
  const custom = !id.startsWith('system:');
  return {
    profile_id: id, name, description: '', mode: 'soft', is_custom: custom, is_system: !custom,
    has_override: false, revision: 1, usage: {},
    config: { matrix: {}, tool_overrides: { include: [], exclude: [] }, allow_tool_search: true },
    ...overrides
  };
}

const CATALOG = [
  { tool_id: 'builtin:web_search', name: 'web_search', source: { type: 'builtin' }, profile_group: 'web' },
  { tool_id: 'builtin:read', name: 'read', source: { type: 'executor' }, profile_group: 'filesystem' },
  { tool_id: 'builtin:bash', name: 'bash', source: { type: 'executor' }, profile_group: 'shell' },
  { tool_id: 'mcp:srv_github:search_issues', name: 'mcp_github__search_issues', source: { type: 'local_mcp' }, profile_group: 'development' },
  { tool_id: 'skill:skill_notes:summarize', name: 'skill_notes__summarize', source: { type: 'skill' }, profile_group: 'office' }
].map((tool) => ({
  description: `${tool.name} tool`, parameters: {}, category: tool.profile_group, read_only: true,
  capabilities: ['read'], timeout_seconds: 30, non_bypassable: false, ...tool
}));

async function mockApi(page: Page) {
  const profiles: Profile[] = [
    profile('system:default', 'Default', { description: 'Exposure for every step without a profile.' }),
    profile('system:research', 'Research', { usage: { workflows: 2 } }),
    profile('office-lite', 'Office lite', {
      description: 'Docs and mail only', mode: 'hard', usage: { tasks: 1, agents: 1 },
      config: {
        matrix: { office: ['read', 'write'] },
        tool_overrides: { include: ['builtin:read'], exclude: [] },
        allow_tool_search: true
      }
    }),
    profile('pinned-review', 'Pinned review', { usage: { workflows: 2 } })
  ];
  type References = { counts: Record<string, number>; references: Record<string, string[]>; replaceable: boolean };
  const references: Record<string, References> = {
    'office-lite': {
      counts: { tasks: 1, agents: 1 }, references: { tasks: ['task_1'], agents: ['agent_1'] }, replaceable: true
    },
    // One workflow is the caller's, one belongs to another user (counted, not named).
    'pinned-review': { counts: { workflows: 2 }, references: { workflows: ['wf_pinned'] }, replaceable: false }
  };
  const writes: { method: string; path: string; query: string; body: unknown }[] = [];
  const errors: string[] = [];
  page.on('pageerror', (error) => errors.push(error.message));
  await page.route('**/api/**', async (route) => {
    const request = route.request();
    const url = new URL(request.url());
    const path = decodeURIComponent(url.pathname);
    const method = request.method();
    const body = request.postData() ? JSON.parse(request.postData()!) : null;
    if (method !== 'GET') writes.push({ method, path, query: url.search, body });
    const profilePath = /^\/api\/v1\/settings\/step-profiles\/([^/]+)(\/[a-z]+)?$/.exec(path);
    let json: unknown = [];
    if (path === '/api/auth/me') json = { email: 'owner@cognis.local', name: 'Owner', role: 'admin' };
    else if (path === '/api/auth/mfa') json = { enabled: false, policy: 'optional', recovery_codes_remaining: 0 };
    else if (path === '/api/health') json = { status: 'ok', services: {}, providers: {}, llm_available: true };
    else if (path === '/api/bootstrap-status') json = { has_users: true, needs_bootstrap: false };
    else if (path === '/api/v1/dashboard/navigation-summary') json = {
      chat_groups: [], dashboard: { total: 0, critical: 0, warning: 0 }, schedules: 0, tasks: 0
    };
    else if (path.endsWith('/sidebar')) json = {
      agents: [], agent_direct_chats: [], context_types: ['web'],
      conversations: { items: [], next_cursor: null, has_more: false },
      background_work: { items: [], truncated: false }
    };
    else if (path === '/api/v1/llm-providers' || path === '/api/v1/agents') json = { items: [], cursor: null, has_more: false };
    else if (path === '/api/v1/tools/catalog') json = CATALOG;
    else if (path === '/api/v1/settings/step-profiles' && method === 'GET') json = profiles;
    else if (path === '/api/v1/settings/step-profiles' && method === 'POST') {
      const created = profile(body.profile_id, body.name, { ...body });
      profiles.push(created);
      json = created;
    } else if (profilePath) {
      const [, id, action] = profilePath;
      const index = profiles.findIndex((item) => item.profile_id === id);
      if (action === '/references') json = { profile_id: id, ...(references[id] ?? { counts: {}, references: {}, replaceable: true }) };
      else if (action === '/duplicate') {
        const copy = profile(body.profile_id, body.name, { config: profiles[index].config, mode: profiles[index].mode });
        profiles.push(copy);
        json = copy;
      } else if (method === 'PUT') {
        profiles[index] = { ...profiles[index], ...body };
        json = profiles[index];
      } else if (method === 'DELETE') {
        json = profiles[index];
        profiles.splice(index, 1);
      }
    }
    await route.fulfill({ json });
  });
  await page.routeWebSocket('**/api/ws', (ws) => ws.send(JSON.stringify({ type: 'authenticated' })));
  return { writes, errors };
}

async function openProfiles(page: Page) {
  const fixture = await mockApi(page);
  await page.goto('/settings?tab=tools');
  await expect(page.getByRole('region', { name: 'Step profiles' })).toBeVisible();
  return fixture;
}

async function expectNoHorizontalOverflow(page: Page) {
  await expect.poll(() => page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
}

test('lists profiles with their mode and where they are used', async ({ page }, testInfo) => {
  const fixture = await openProfiles(page);
  const office = page.getByTestId('step-profile-row').filter({ hasText: 'Office lite' });
  await expect(office).toContainText('Hard');
  await expect(office).toContainText('Custom');
  await expect(office).toContainText('Used by 1 task, 1 agent');
  await expect(page.getByTestId('step-profile-row').filter({ hasText: 'Research' })).toContainText('Used by 2 workflows');
  // Built-in profiles without edits can be duplicated but not reset or deleted.
  await expect(page.getByRole('button', { name: 'Reset Default' })).toHaveCount(0);
  await expectNoHorizontalOverflow(page);
  await page.screenshot({ path: testInfo.outputPath(`step-profiles-list-${testInfo.project.name}.png`), fullPage: true });
  expect(fixture.errors).toEqual([]);
});

test('edits a profile with the tool picker and saves exactly the chosen rules', async ({ page }, testInfo) => {
  const fixture = await openProfiles(page);
  await page.getByRole('button', { name: 'Edit Office lite' }).click();
  const dialog = page.getByRole('dialog', { name: 'Edit step profile Office lite' });
  await expect(dialog).toBeVisible();
  await dialog.getByRole('radio', { name: 'Soft' }).check();
  await dialog.getByRole('checkbox', { name: 'web read' }).check();
  const search = dialog.getByLabel('Find a tool');
  await search.fill('github');
  await dialog.getByRole('button', { name: 'Include mcp_github__search_issues' }).click();
  await search.fill('bash');
  await dialog.getByRole('button', { name: 'Exclude bash' }).click();
  await search.fill('summarize');
  await expect(dialog.getByRole('list', { name: 'Matching tools' })).toContainText('Skill');
  await search.fill('source:intaris_mcp');
  await dialog.getByRole('list', { name: 'Matching tools' }).getByRole('button', { name: 'Include', exact: true }).click();
  await expect(dialog.getByRole('list', { name: 'Always included' })).toContainText('mcp_github__search_issues');
  await expect(dialog.getByRole('list', { name: 'Excluded' })).toContainText('bash');
  await expectNoHorizontalOverflow(page);
  await page.screenshot({ path: testInfo.outputPath(`step-profiles-editor-${testInfo.project.name}.png`), fullPage: true });

  await dialog.getByRole('button', { name: 'Save profile' }).click();
  await expect(dialog).toHaveCount(0);
  expect(fixture.writes).toEqual([{
    method: 'PUT',
    path: '/api/v1/settings/step-profiles/office-lite',
    query: '',
    body: {
      name: 'Office lite',
      description: 'Docs and mail only',
      mode: 'soft',
      config: {
        matrix: { office: ['read', 'write'], web: ['read'] },
        tool_overrides: {
          include: ['builtin:read', 'mcp:srv_github:search_issues', 'source:intaris_mcp'],
          exclude: ['builtin:bash']
        },
        allow_tool_search: true
      }
    }
  }]);
  await expect(page.getByTestId('step-profile-row').filter({ hasText: 'Office lite' })).toContainText('Soft');
  expect(fixture.errors).toEqual([]);
});

test('creates a profile from scratch', async ({ page }) => {
  const fixture = await openProfiles(page);
  await page.getByRole('button', { name: 'New profile' }).click();
  const dialog = page.getByRole('dialog', { name: 'New step profile' });
  const create = dialog.getByRole('button', { name: 'Create profile' });
  await expect(create).toBeDisabled();
  await dialog.getByLabel('ID').fill('channel-guest');
  await dialog.getByLabel('Name').fill('Channel guest');
  await dialog.getByRole('radio', { name: 'Hard' }).check();
  await expect(dialog).toContainText('Steps can see and call only the tools this profile selects.');
  await dialog.getByLabel('Find a tool').fill('web_search');
  await dialog.getByRole('button', { name: 'Include web_search' }).click();
  await create.click();
  await expect(dialog).toHaveCount(0);
  expect(fixture.writes).toEqual([{
    method: 'POST',
    path: '/api/v1/settings/step-profiles',
    query: '',
    body: {
      profile_id: 'channel-guest',
      name: 'Channel guest',
      description: '',
      mode: 'hard',
      config: {
        matrix: {},
        tool_overrides: { include: ['builtin:web_search'], exclude: [] },
        allow_tool_search: true
      }
    }
  }]);
  await expect(page.getByTestId('step-profile-row').filter({ hasText: 'Channel guest' })).toBeVisible();
});

test('duplicates a built-in profile and opens the copy', async ({ page }) => {
  const fixture = await openProfiles(page);
  await page.getByRole('button', { name: 'Duplicate Default' }).click();
  const dialog = page.getByRole('dialog', { name: 'Duplicate step profile Default' });
  await expect(dialog.getByLabel('ID')).toHaveValue('default-copy');
  await expect(dialog.getByLabel('Name')).toHaveValue('Default copy');
  await dialog.getByLabel('ID').fill('chat-lite');
  await dialog.getByRole('button', { name: 'Duplicate', exact: true }).click();
  await expect(page.getByRole('dialog', { name: 'Edit step profile Default copy' })).toBeVisible();
  expect(fixture.writes).toEqual([{
    method: 'POST',
    path: '/api/v1/settings/step-profiles/system:default/duplicate',
    query: '',
    body: { profile_id: 'chat-lite', name: 'Default copy' }
  }]);
});

test('deletes a profile in use only by moving its uses to a replacement', async ({ page }, testInfo) => {
  const fixture = await openProfiles(page);
  await page.getByRole('button', { name: 'Delete Office lite' }).click();
  const dialog = page.getByRole('dialog', { name: 'Delete step profile Office lite' });
  await expect(dialog).toContainText('This profile is used by 1 task, 1 agent.');
  await dialog.getByLabel('Replacement profile').selectOption('system:research');
  await expectNoHorizontalOverflow(page);
  await page.screenshot({ path: testInfo.outputPath(`step-profiles-delete-${testInfo.project.name}.png`), fullPage: true });
  await dialog.getByRole('button', { name: 'Delete and replace' }).click();
  await expect(dialog).toHaveCount(0);
  expect(fixture.writes).toEqual([{
    method: 'DELETE',
    path: '/api/v1/settings/step-profiles/office-lite',
    query: '?replacement_profile_id=system%3Aresearch',
    body: null
  }]);
  await expect(page.getByTestId('step-profile-row').filter({ hasText: 'Office lite' })).toHaveCount(0);
});

test('names the workflows that keep a profile from being deleted', async ({ page }) => {
  const fixture = await openProfiles(page);
  await page.getByRole('button', { name: 'Delete Pinned review' }).click();
  const dialog = page.getByRole('dialog', { name: 'Delete step profile Pinned review' });
  await expect(dialog).toContainText('This profile is used by 2 workflows.');
  await expect(dialog).toContainText('workflow wf_pinned');
  await expect(dialog).toContainText('1 more belong to other users.');
  await expect(dialog.getByRole('button', { name: 'Delete and replace' })).toHaveCount(0);
  await dialog.getByRole('button', { name: 'Close' }).click();
  await expect(dialog).toHaveCount(0);
  expect(fixture.writes).toEqual([]);
});
