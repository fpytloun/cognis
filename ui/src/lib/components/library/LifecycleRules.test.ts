import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import LifecycleRulesView from './LifecycleRulesView.svelte';
import RuleEditor from './RuleEditor.svelte';
import RulePreview from './RulePreview.svelte';
import type { LifecycleRule, LifecycleRulePreview, LifecycleRun } from '$lib/library-rules';

const mocks = vi.hoisted(() => ({
  list: vi.fn(), create: vi.fn(), update: vi.fn(), remove: vi.fn(), reorder: vi.fn(), preview: vi.fn(),
  runs: vi.fn(), runItems: vi.fn(), settings: vi.fn(), confirm: vi.fn(), toast: vi.fn(),
}));
vi.mock('$lib/api/client', () => ({
  api: {
    library: {
      rules: {
        list: mocks.list, create: mocks.create, update: mocks.update, remove: mocks.remove, reorder: mocks.reorder,
        preview: mocks.preview, runs: mocks.runs, runItems: mocks.runItems,
      },
    },
    settings: { list: mocks.settings },
  },
}));
vi.mock('$lib/stores/confirm', () => ({ confirmAction: mocks.confirm }));
vi.mock('$lib/stores/toasts', () => ({ addToast: mocks.toast }));

const RUN: LifecycleRun = {
  run_id: 'lcrun_1', sweep_id: 'lcs_1', rule_id: 'lcr_mine', rule_revision: 1, state: 'monitor', action: 'trash_documents',
  outcome: 'completed', started_at: '2026-12-04T10:00:00Z', finished_at: '2026-12-04T10:00:02Z',
  matched: 4, planned: 4, trashed: 0, would_trash: 3, bytes: 3072, stored_bytes: 0, skipped_in_use: 1, skipped_held: 0,
  skipped_not_ready: 0, skipped_changed: 0, failed: 0, capped: 0, regex_timeouts: 0, items_truncated: 0, duration_ms: 900,
};

function rule(overrides: Partial<LifecycleRule> = {}): LifecycleRule {
  return {
    rule_id: 'lcr_mine', level: 'user', owner_email: 'owner@example.com', mode: null, state: 'monitor', name: 'Old images',
    position: 0, conditions: { field: 'kind', op: 'eq', value: 'image' }, conditions_redacted: false,
    action: { type: 'trash_documents' }, revision: 1, monitor_since: '2026-12-03T10:00:00Z', activation_allowed_at: null,
    editable: true, created_by: 'owner@example.com', created_at: '2026-12-03T10:00:00Z', updated_by: 'owner@example.com',
    updated_at: '2026-12-03T10:00:00Z', last_run: RUN, trashed_this_month: 0, ...overrides,
  };
}

function preview(overrides: Partial<LifecycleRulePreview> = {}): LifecycleRulePreview {
  return {
    scope: 'mine', rule_id: null, computed_at: '2026-12-05T10:00:00Z', ready: true, matched: 2, planned: 2, would_trash: 1,
    original_bytes: 2048, stored_bytes: 0, skipped_in_use: 1, skipped_held: 0, regex_timeouts: 0,
    samples: [
      { content_kind: 'artifact', lineage_id: 'art_1', target_id: 'art_1', revision: null, title: 'holiday.png', owner_email: 'owner@example.com',
        action: 'trash_documents', decision: 'would_trash', original_bytes: 2048, stored_bytes: null, uses: [] },
      { content_kind: 'artifact', lineage_id: 'art_2', target_id: 'art_2', revision: null, title: 'chart.png', owner_email: 'owner@example.com',
        action: 'trash_documents', decision: 'in_use', original_bytes: 1024, stored_bytes: null,
        uses: [{ user_kind: 'document', ref_kind: 'media', count: 1 }] },
    ],
    groups: [], ...overrides,
  };
}

// jsdom has no Web Animations; the Sheet's transition needs it.
const originalAnimate = Object.getOwnPropertyDescriptor(Element.prototype, 'animate');
beforeEach(() => {
  for (const mock of Object.values(mocks)) mock.mockReset();
  Object.defineProperty(Element.prototype, 'animate', { configurable: true, value: vi.fn(() => ({
    cancel: vi.fn(), pause: vi.fn(), play: vi.fn(), finished: Promise.resolve(), currentTime: 0,
    effect: { getComputedTiming: () => ({ progress: 1 }) },
  })) });
});
afterEach(() => {
  cleanup();
  if (originalAnimate) Object.defineProperty(Element.prototype, 'animate', originalAnimate);
  else Reflect.deleteProperty(Element.prototype, 'animate');
});

function applied(overrides: Partial<LifecycleRule>): LifecycleRule {
  return rule({ level: 'instance', owner_email: null, editable: false, created_by: null, updated_by: null, last_run: null,
    trashed_this_month: null, ...overrides });
}

describe('LifecycleRulesView', () => {
  it('lists every rule that acts on the person’s content in the order they apply, instance rules locked', async () => {
    const enforced = applied({ rule_id: 'lcr_enforced', mode: 'enforced', name: 'Big exports' });
    const fallback = applied({ rule_id: 'lcr_default', mode: 'default', name: 'Unsent uploads', conditions: null, conditions_redacted: true });
    mocks.list.mockImplementation((level: string) => Promise.resolve(level === 'user' ? [rule()] : [fallback, enforced]));
    mocks.preview.mockResolvedValue(preview());
    render(LifecycleRulesView, { scope: 'user', isAdmin: false, onScope: vi.fn() });

    const list = await screen.findByRole('list', { name: 'Rules in the order they apply' });
    const names = within(list).getAllByRole('listitem').map((row) => row.textContent ?? '');
    expect(names.map((text) => ['Big exports', 'Old images', 'Unsent uploads'].find((name) => text.includes(name))))
      .toEqual(['Big exports', 'Old images', 'Unsent uploads']);
    expect(within(list).getByText(/would move 3 items · 3\.0 KB · 1 kept because in use/)).toBeTruthy();
    expect(within(list).getByText(/its conditions name specific people, so they are not shown/)).toBeTruthy();

    const locked = screen.getAllByTestId('applied-rule');
    expect(locked).toHaveLength(2);
    for (const row of locked) {
      expect(within(row).queryByRole('button', { name: 'Edit' })).toBeNull();
      expect(within(row).queryByRole('radiogroup')).toBeNull();
      expect(within(row).queryByRole('button', { name: 'Edit in Instance' })).toBeNull();
    }
    expect(within(locked[0]).getByText('Enforced')).toBeTruthy();
    expect(screen.queryByRole('radiogroup', { name: 'Rules' })).toBeNull();

    await fireEvent.click(within(locked[0]).getByRole('button', { name: 'Preview for my content' }));
    await screen.findByTestId('rule-preview');
    expect(mocks.preview).toHaveBeenCalledWith({ rule_id: 'lcr_enforced', scope: 'mine' });
    expect(mocks.runs).not.toHaveBeenCalled();
  });

  it('lets an admin jump from a locked rule to the Instance scope', async () => {
    mocks.list.mockImplementation((level: string) => Promise.resolve(level === 'applicable' ? [applied({ rule_id: 'lcr_enforced', mode: 'enforced', name: 'Big exports' })] : []));
    const onScope = vi.fn();
    render(LifecycleRulesView, { scope: 'user', isAdmin: true, onScope });

    await fireEvent.click(await screen.findByRole('button', { name: 'Edit in Instance' }));
    expect(onScope).toHaveBeenCalledWith('instance');
    await fireEvent.click(within(screen.getByRole('radiogroup', { name: 'Rules' })).getByLabelText('Instance'));
    expect(onScope).toHaveBeenLastCalledWith('instance');
  });

  it('asks before activating and shows the result', async () => {
    mocks.list.mockImplementation((level: string) => Promise.resolve(level === 'user' ? [rule()] : []));
    mocks.confirm.mockResolvedValue(true);
    mocks.update.mockResolvedValue(rule({ state: 'active', revision: 2 }));
    render(LifecycleRulesView, { scope: 'user', isAdmin: false, onScope: vi.fn() });

    const state = await screen.findByRole('radiogroup', { name: 'State of Old images' });
    await fireEvent.click(within(state).getByLabelText('Active'));
    await waitFor(() => expect(mocks.update).toHaveBeenCalled());
    expect(mocks.confirm.mock.calls[0][0].message).toContain('would move 3 items');
    expect(mocks.update).toHaveBeenCalledWith('lcr_mine', expect.objectContaining({ state: 'active', level: 'user' }), 1);
    expect(mocks.toast).toHaveBeenCalledWith('“Old images” is now active', 'success');
  });

  it('keeps an admin’s instance rule in monitor until the 7 days pass and shows the instance switches', async () => {
    const now = Date.now();
    const gated = rule({ rule_id: 'lcr_inst', level: 'instance', mode: 'default', owner_email: null, name: 'Unused uploads',
      monitor_since: new Date(now - 4 * 86_400_000 - 60_000).toISOString(),
      activation_allowed_at: new Date(now + 3 * 86_400_000 - 60_000).toISOString(), last_run: null });
    mocks.list.mockImplementation((level: string) => Promise.resolve(level === 'instance' ? [gated] : []));
    mocks.settings.mockResolvedValue([{ category: 'content', items: [
      { key: 'content.lifecycle_enabled', value: true }, { key: 'content.lifecycle_sweep_minutes', value: 60 },
      { key: 'content.lifecycle_max_trash_per_sweep', value: 500 },
      { key: 'content.trash_retention_days', value: 14 },
    ] }]);
    render(LifecycleRulesView, { scope: 'instance', isAdmin: true, onScope: vi.fn() });

    await screen.findByText('Unused uploads');
    expect(screen.getByRole('heading', { name: 'Default' })).toBeTruthy();
    const state = screen.getByRole('radiogroup', { name: 'State of Unused uploads' });
    expect((within(state).getByLabelText('Active') as HTMLInputElement).disabled).toBe(true);
    expect(screen.getByText(/In monitor for 4 days\. Can be activated from .* \(3 days left in monitor\)/)).toBeTruthy();
    expect((await screen.findByTestId('lifecycle-switches')).textContent)
      .toContain('run every 60 minutes, move at most 500 items per run, and Trash keeps items 14 days');
    expect(mocks.list).toHaveBeenCalledWith('instance');
    expect(mocks.list).not.toHaveBeenCalledWith('applicable');
  });

  it('never shows the previous scope’s rules after a switch, whatever order the answers arrive in', async () => {
    let release!: (rules: LifecycleRule[]) => void;
    mocks.settings.mockResolvedValue([]);
    mocks.list.mockImplementation((level: string) => level === 'instance'
      ? new Promise((resolve) => { release = resolve; })
      : Promise.resolve(level === 'user' ? [rule()] : []));
    const view = render(LifecycleRulesView, { scope: 'instance', isAdmin: true, onScope: vi.fn() });

    await view.rerender({ scope: 'user', isAdmin: true, onScope: vi.fn() });
    await screen.findByText('Old images');
    release([rule({ rule_id: 'lcr_inst', level: 'instance', mode: 'default', owner_email: null, name: 'Unused uploads' })]);
    await new Promise((resolve) => setTimeout(resolve, 0));
    expect(screen.queryByText('Unused uploads')).toBeNull();
    expect(screen.getAllByTestId('lifecycle-rule').map((row) => row.textContent)).toEqual([expect.stringContaining('Old images')]);
  });

  it('drops a reorder answer that arrives after switching to Mine', async () => {
    let finish!: (rules: LifecycleRule[]) => void;
    const first = rule({ rule_id: 'lcr_a', level: 'instance', mode: 'default', owner_email: null, name: 'Unused uploads' });
    const second = rule({ rule_id: 'lcr_b', level: 'instance', mode: 'default', owner_email: null, name: 'Old exports', position: 1 });
    mocks.settings.mockResolvedValue([]);
    mocks.list.mockImplementation((level: string) =>
      Promise.resolve(level === 'instance' ? [first, second] : level === 'user' ? [rule()] : []));
    mocks.reorder.mockImplementation(() => new Promise((resolve) => { finish = resolve; }));
    const view = render(LifecycleRulesView, { scope: 'instance', isAdmin: true, onScope: vi.fn() });

    await fireEvent.click(await screen.findByRole('button', { name: 'Move Unused uploads down' }));
    await view.rerender({ scope: 'user', isAdmin: true, onScope: vi.fn() });
    await screen.findByText('Old images');
    finish([second, first]);
    await new Promise((resolve) => setTimeout(resolve, 0));
    expect(screen.queryByText('Unused uploads')).toBeNull();
    expect(screen.queryByText('Old exports')).toBeNull();
  });

  it('drops an editor save that arrives after the scope changed', async () => {
    let finish!: (saved: LifecycleRule) => void;
    mocks.settings.mockResolvedValue([]);
    mocks.preview.mockResolvedValue(preview({ scope: 'instance' }));
    mocks.list.mockImplementation((level: string) => Promise.resolve(level === 'user' ? [rule()] : []));
    mocks.create.mockImplementation(() => new Promise((resolve) => { finish = resolve; }));
    const view = render(LifecycleRulesView, { scope: 'instance', isAdmin: true, onScope: vi.fn() });

    await fireEvent.click(await screen.findByRole('button', { name: 'New rule for everyone' }));
    await fireEvent.input(screen.getByLabelText('Amount'), { target: { value: '365' } });
    const save = () => screen.getByRole('button', { name: 'Save' }) as HTMLButtonElement;
    await waitFor(() => expect(save().disabled).toBe(false), { timeout: 2000 });
    await fireEvent.click(save());
    await view.rerender({ scope: 'user', isAdmin: true, onScope: vi.fn() });
    await screen.findByText('Old images');
    finish(rule({ rule_id: 'lcr_new', level: 'instance', mode: 'default', owner_email: null, name: 'Unused exports' }));
    await new Promise((resolve) => setTimeout(resolve, 0));
    expect(mocks.create.mock.calls[0][0].level).toBe('instance');
    expect(screen.queryByText('Unused exports')).toBeNull();
  });

  it('shows a refused change in plain words and reloads', async () => {
    mocks.list.mockImplementation((level: string) => Promise.resolve(level === 'user' ? [rule()] : []));
    mocks.update.mockRejectedValue({ code: 'revision_conflict', message: 'The rule changed since it was read; review it again.' });
    render(LifecycleRulesView, { scope: 'user', isAdmin: false, onScope: vi.fn() });

    const state = await screen.findByRole('radiogroup', { name: 'State of Old images' });
    await fireEvent.click(within(state).getByLabelText('Off'));
    await waitFor(() => expect(mocks.toast).toHaveBeenCalledWith('This rule changed since you opened it. Close it and open it again.', 'error'));
    await waitFor(() => expect(mocks.list.mock.calls.length).toBeGreaterThanOrEqual(4));
  });
});

describe('RulePreview', () => {
  it('says expired uploads are removed for good, not moved to Trash', () => {
    render(RulePreview, { preview: preview({ would_trash: 2, planned: 2, skipped_in_use: 0 }), action: 'expire_temporary' });
    const text = screen.getByTestId('rule-preview').textContent ?? '';
    expect(text).toContain('it would remove 2 uploads');
    expect(text).toContain('They skip Trash and cannot be restored.');
    expect(text).not.toContain('to Trash.');
  });
});

describe('RuleEditor', () => {
  it('previews the draft on its own, then saves it in monitor', async () => {
    mocks.preview.mockResolvedValue(preview());
    mocks.create.mockResolvedValue(rule({ rule_id: 'lcr_new', name: 'Old images' }));
    const onsaved = vi.fn();
    render(RuleEditor, { open: true, level: 'user', rule: null, onsaved });

    await fireEvent.input(screen.getByPlaceholderText('For example: Old chat images'), { target: { value: 'Old images' } });
    await fireEvent.input(screen.getByLabelText('Amount'), { target: { value: '90' } });
    expect((screen.getByRole('button', { name: 'Save' }) as HTMLButtonElement).disabled).toBe(true);
    await screen.findByText(/would move/, undefined, { timeout: 2000 });
    expect(screen.getByText('Kept: in use by 1 document')).toBeTruthy();
    expect(mocks.preview).toHaveBeenCalledWith({
      rule: {
        level: 'user', name: 'Old images', mode: null, state: 'monitor',
        conditions: { field: 'access_age', op: 'older_than', value: '90d' }, action: { type: 'trash_documents' },
      },
      rule_id: undefined,
      scope: 'mine',
    });

    await fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(onsaved).toHaveBeenCalled());
    expect(mocks.create.mock.calls[0][0]).toMatchObject({ state: 'monitor', name: 'Old images' });
  });

  it('saves a renamed rule with its stored conditions exactly as they were', async () => {
    const stored = { not: { not: { all: [
      { field: 'chat_attachment', op: 'eq', value: true },
      { field: 'access_age', op: 'older_than', value: '180d', case_insensitive: false },
    ] } } } as LifecycleRule['conditions'];
    mocks.preview.mockResolvedValue(preview());
    mocks.update.mockResolvedValue(rule({ name: 'Renamed', revision: 2 }));
    render(RuleEditor, { open: true, level: 'user', rule: rule({ state: 'active', conditions: stored }), onsaved: vi.fn() });

    await fireEvent.input(screen.getByPlaceholderText('For example: Old chat images'), { target: { value: 'Renamed' } });
    await waitFor(() => expect((screen.getByRole('button', { name: 'Save' }) as HTMLButtonElement).disabled).toBe(false), { timeout: 2000 });
    await fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(mocks.update).toHaveBeenCalled());
    expect(mocks.update.mock.calls[0][1]).toMatchObject({ name: 'Renamed', state: 'active' });
    expect(mocks.update.mock.calls[0][1].conditions).toEqual(stored);
  });

  it('saves only once the preview of the current version has loaded', async () => {
    mocks.preview.mockResolvedValue(preview());
    render(RuleEditor, { open: true, level: 'user', rule: rule(), onsaved: vi.fn() });
    const save = () => screen.getByRole('button', { name: 'Save' }) as HTMLButtonElement;

    await fireEvent.click(screen.getByRole('button', { name: 'Preview' }));
    await screen.findByText(/would move/);
    expect(save().disabled).toBe(false);
    await fireEvent.input(screen.getByLabelText('Value'), { target: { value: 'file' } });
    expect(screen.getByText('The rule changed; this preview is for the earlier version.')).toBeTruthy();
    expect(save().disabled).toBe(true);
    await waitFor(() => expect(save().disabled).toBe(false), { timeout: 2000 });
    expect(mocks.preview.mock.calls.at(-1)?.[0].rule.conditions).toEqual({ field: 'kind', op: 'eq', value: 'file' });
  });

  it('ignores a preview that arrives for the rule the editor showed before', async () => {
    let late!: (value: LifecycleRulePreview) => void;
    mocks.preview
      .mockImplementationOnce(() => new Promise((resolve) => { late = resolve; }))
      .mockResolvedValue(preview());
    const view = render(RuleEditor, { open: true, level: 'user', rule: rule(), onsaved: vi.fn() });

    await fireEvent.click(screen.getByRole('button', { name: 'Preview' }));
    // The same conditions, but another rule at another position: its own preview counts.
    await view.rerender({ open: true, level: 'user', rule: rule({ rule_id: 'lcr_other', name: 'Other images', position: 1 }), onsaved: vi.fn() });
    late(preview({ would_trash: 9 }));
    await new Promise((resolve) => setTimeout(resolve, 0));
    expect(screen.queryByText(/9 items/)).toBeNull();
    expect((screen.getByRole('button', { name: 'Save' }) as HTMLButtonElement).disabled).toBe(true);
    await screen.findByText(/would move/, undefined, { timeout: 2000 });
    expect(mocks.preview.mock.calls.at(-1)?.[0].rule_id).toBe('lcr_other');
  });

  it('describes a preview by the action it was made for, not the one being edited', async () => {
    mocks.preview.mockResolvedValue(preview({ would_trash: 2, planned: 2, skipped_in_use: 0 }));
    render(RuleEditor, {
      open: true, level: 'user', onsaved: vi.fn(),
      rule: rule({ action: { type: 'expire_temporary', older_than: '6h' } }),
    });

    await fireEvent.click(screen.getByRole('button', { name: 'Preview' }));
    await screen.findByText(/would remove/);
    await fireEvent.change(screen.getByRole('combobox', { name: 'Action' }), { target: { value: 'trash_documents' } });
    // Until the new preview arrives, the old one still describes upload expiry.
    const text = screen.getByTestId('rule-preview').textContent ?? '';
    expect(text).toContain('it would remove 2 uploads');
    expect(text).not.toContain('to Trash.');
  });

  it('lets an admin activate a monitored instance rule once its 7 days have passed', async () => {
    mocks.preview.mockResolvedValue(preview({ scope: 'instance' }));
    const mature = rule({
      rule_id: 'lcr_inst', level: 'instance', mode: 'default', owner_email: null,
      // As the API sends it, with defaults spelled out.
      conditions: { field: 'kind', op: 'eq', value: 'image', case_insensitive: false },
      monitor_since: '2026-11-20T10:00:00Z', activation_allowed_at: '2026-11-27T10:00:00Z',
    });
    render(RuleEditor, { open: true, level: 'instance', rule: mature, onsaved: vi.fn() });
    const state = screen.getByRole('radiogroup', { name: 'Rule state' });
    expect((within(state).getByLabelText('Active') as HTMLInputElement).disabled).toBe(false);
    expect(screen.queryByTestId('rule-gate')?.textContent).toBe('Monitored for 7 days; it can be activated.');
  });

  it('reports an invalid pattern with its position while the person types', async () => {
    // As the API sends it: the other condition shapes fail first, the leaf's own check last.
    mocks.preview.mockRejectedValue({
      code: 'validation_error', message: 'Request validation failed',
      details: { errors: [
        { type: 'missing', msg: 'Field required' },
        { type: 'extra_forbidden', msg: 'Extra inputs are not permitted' },
        { type: 'value_error', msg: 'Value error, Invalid regular expression at position 7: missing ).' },
      ] },
    });
    render(RuleEditor, {
      open: true, level: 'user', onsaved: vi.fn(),
      rule: rule({ conditions: { field: 'title', op: 'regex', value: '^thesis' } }),
    });

    await fireEvent.input(screen.getByLabelText('Value'), { target: { value: '^thesis(' } });
    expect((await screen.findByRole('alert', undefined, { timeout: 2000 })).textContent)
      .toBe('Invalid regular expression at position 7: missing ).');
    expect((screen.getByRole('button', { name: 'Save' }) as HTMLButtonElement).disabled).toBe(true);
  });

  it('does not offer Active for a new instance rule that moves documents', () => {
    render(RuleEditor, { open: true, level: 'instance', rule: null, onsaved: vi.fn() });
    const state = screen.getByRole('radiogroup', { name: 'Rule state' });
    expect((within(state).getByLabelText('Active') as HTMLInputElement).disabled).toBe(true);
    expect(screen.getByTestId('rule-gate').textContent).toContain('spend 7 days in monitor first');
    expect(screen.getByRole('combobox', { name: 'Applies' })).toBeTruthy();
  });
});
