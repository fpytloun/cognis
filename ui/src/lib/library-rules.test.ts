import { describe, expect, it } from 'vitest';
import {
  activationGate, describeAction, describeCondition, describeUses, editorTree, incompleteReason, itemOutcomeLabel,
  newGroup, newLeaf, ruleErrorMessage, runSummary, treeCondition, type Condition, type EditorGroup, type EditorLeaf,
  type LifecycleRun,
} from '$lib/library-rules';

const RUN: LifecycleRun = {
  run_id: 'lcrun_1', sweep_id: 'lcs_1', rule_id: 'lcr_1', rule_revision: 1, state: 'monitor', action: 'trash_documents',
  outcome: 'completed', started_at: '2026-12-04T10:00:00Z', finished_at: '2026-12-04T10:00:02Z',
  matched: 5, planned: 5, trashed: 0, would_trash: 3, bytes: 3 * 1024 * 1024, stored_bytes: 0,
  skipped_in_use: 2, skipped_held: 0, skipped_not_ready: 0, skipped_changed: 0, failed: 0, capped: 0,
  regex_timeouts: 0, items_truncated: 0, duration_ms: 2000,
};

describe('editor tree', () => {
  it('round-trips nested groups, negation, labels, ages and sizes', () => {
    const condition: Condition = {
      all: [
        { field: 'kind', op: 'eq', value: 'image' },
        { field: 'access_age', op: 'older_than', value: '180d' },
        { field: 'total_bytes', op: 'between', value: [1024 * 1024, 5 * 1024 * 1024] },
        { not: { field: 'label.keep', op: 'exists' } },
        { any: [{ field: 'title', op: 'regex', value: '^Thesis', case_insensitive: true }, { field: 'is_favorite', op: 'eq', value: false }] },
      ],
    };
    expect(treeCondition(editorTree(condition))).toEqual(condition);
  });

  it('saves untouched conditions exactly as stored, and rebuilds only what was edited', () => {
    const titles: Condition = { field: 'title', op: 'in', value: ['Draft, old', 'Scratch'], case_insensitive: false };
    const stored: Condition = { all: [{ field: 'size_bytes', op: 'gt', value: 1025 }, titles] };
    const tree = editorTree(stored);
    expect(treeCondition(tree)).toEqual(stored);
    // The size shows exactly, not rounded to a unit.
    const size = tree.children[0] as EditorLeaf;
    expect([size.text, size.unit]).toEqual(['1.0009765625', 'KB']);
    tree.children[0] = { ...size, text: '2' };
    expect(treeCondition(tree)).toEqual({ all: [{ field: 'size_bytes', op: 'gt', value: 2048 }, titles] });
  });

  it('keeps a saved group around a single condition, which decides whether chat attachments may go', () => {
    const nested: Condition = { all: [{ all: [
      { field: 'chat_attachment', op: 'eq', value: true },
      { field: 'access_age', op: 'older_than', value: '180d' },
    ] }] };
    expect(treeCondition(editorTree(nested))).toEqual(nested);
    expect(treeCondition(editorTree({ any: [{ field: 'kind', op: 'eq', value: 'image' }] })))
      .toEqual({ any: [{ field: 'kind', op: 'eq', value: 'image' }] });
  });

  it('keeps a double "not" from putting conditions at the top level', () => {
    const inner: Condition = { all: [
      { field: 'chat_attachment', op: 'eq', value: true },
      { field: 'access_age', op: 'older_than', value: '180d' },
    ] };
    expect(treeCondition(editorTree({ not: { not: inner } }))).toEqual({ not: { not: inner } });
  });

  it('keeps a rule at the depth limit within it when a condition is edited', () => {
    // not → not → all → any → condition: 4 levels, the most a rule may have.
    const stored: Condition = { not: { not: { all: [{ any: [{ field: 'kind', op: 'eq', value: 'image' }] }] } } };
    const tree = editorTree(stored);
    const twice = tree.children[0] as EditorGroup;
    const all = twice.children[0] as EditorGroup;
    const any = all.children[0] as EditorGroup;
    any.children[0] = { ...(any.children[0] as EditorLeaf), text: 'file' };
    expect(treeCondition(tree)).toEqual({ not: { not: { all: [{ any: [{ field: 'kind', op: 'eq', value: 'file' }] }] } } });
  });

  it('wraps a single condition in a root group and unwraps it again', () => {
    const condition: Condition = { field: 'mime_type', op: 'glob', value: 'image/*' };
    const tree = editorTree(condition);
    expect(tree.type).toBe('group');
    expect(treeCondition(tree)).toEqual(condition);
  });

  it('keeps a negated single condition negated', () => {
    const condition: Condition = { not: { field: 'project_id', op: 'exists' } };
    expect(treeCondition(editorTree(condition))).toEqual(condition);
  });

  it('turns comma lists into values and drops case folding where it has no meaning', () => {
    const leaf = { ...newLeaf('purpose'), op: 'in' as const, text: 'chat_input, artifact_write ,', caseInsensitive: true };
    expect(treeCondition(newGroup('all', [leaf]))).toEqual({ field: 'purpose', op: 'in', value: ['chat_input', 'artifact_write'] });
  });

  it('says what is still missing before a preview', () => {
    expect(incompleteReason(newGroup('all', [newLeaf('kind')]))).toBe('Enter a value for file kind.');
    expect(incompleteReason(newGroup('all', [{ ...newLeaf('label'), op: 'exists' }]))).toBe('Name the label each label condition checks.');
    expect(incompleteReason(newGroup('all', []))).toBe('Each group needs at least one condition.');
    expect(incompleteReason(newGroup('all', [newLeaf('is_shared')]))).toBeNull();
  });
});

describe('plain-language text', () => {
  it('reads conditions and actions without internal codes', () => {
    expect(describeCondition({
      all: [
        { field: 'kind', op: 'eq', value: 'image' },
        { field: 'access_age', op: 'older_than', value: '180d' },
        { not: { field: 'label.keep', op: 'exists' } },
        { field: 'chat_attachment', op: 'eq', value: true },
      ],
    })).toBe('file kind is image and last opened more than 180 days ago and not (label keep is set) and attached to a chat');
    expect(describeCondition({
      any: [
        { all: [{ field: 'kind', op: 'eq', value: 'image' }, { field: 'is_shared', op: 'eq', value: false }] },
        { not: { any: [{ field: 'kind', op: 'eq', value: 'audio' }, { field: 'kind', op: 'eq', value: 'video' }] } },
      ],
    })).toBe('(file kind is image and not shared with someone) or not (file kind is audio or file kind is video)');
    expect(describeCondition(null)).toBe('Conditions are not shown');
    expect(describeAction({
      type: 'trash_revisions', keep_last: 3, keep_all_younger_than: '1d', daily_for: 14, weekly_for: 0, monthly_for: 12, timezone: 'Europe/Prague',
    })).toBe('Moves older revisions to Trash; keeps the newest 3 revisions, everything from the last 1 day, one a day for 14 days, one a month for 12 months');
    expect(describeAction({ type: 'expire_temporary', older_than: '6h' }))
      .toBe('Removes uploads never sent within 6 hours for good (they skip Trash)');
  });

  it('summarizes runs, outcomes and uses', () => {
    expect(runSummary(RUN)).toBe('would move 3 items · 3.0 MB · 2 kept because in use');
    expect(runSummary({ ...RUN, state: 'active', trashed: 1, would_trash: 0, skipped_in_use: 0, capped: 4 }))
      .toBe('moved 1 item · 3.0 MB · 4 left for the next run');
    expect(runSummary({ ...RUN, action: 'expire_temporary', state: 'active', trashed: 2, skipped_in_use: 0 }))
      .toBe('removed 2 uploads · 3.0 MB');
    expect(itemOutcomeLabel({ outcome: 'blocked_in_use', action: 'trash_documents' })).toBe('Kept: in use');
    expect(itemOutcomeLabel({ outcome: 'trashed', action: 'expire_temporary' })).toBe('Removed');
    expect(describeUses([
      { user_kind: 'document', ref_kind: 'media', count: 2 },
      { user_kind: 'document', ref_kind: 'url_link', count: 1 },
      { user_kind: 'chat', ref_kind: 'chat_attachment', count: 1 },
    ])).toBe('3 documents, 1 chat');
  });

  it('turns refusals into plain messages', () => {
    expect(ruleErrorMessage({ code: 'revision_conflict', message: 'x' })).toBe('This rule changed since you opened it. Close it and open it again.');
    // As the API sends it: the other condition shapes fail first, the leaf's own check last.
    expect(ruleErrorMessage({
      code: 'validation_error',
      details: { errors: [
        { type: 'missing', msg: 'Field required' },
        { type: 'extra_forbidden', msg: 'Extra inputs are not permitted' },
        { type: 'value_error', msg: 'Value error, Invalid regular expression at position 8: missing ).' },
      ] },
    })).toBe('Invalid regular expression at position 8: missing ).');
    expect(ruleErrorMessage({ code: 'monitor_required', message: 'Spend 7 days in monitor first.' })).toBe('Spend 7 days in monitor first.');
  });
});

describe('activation gate', () => {
  const now = new Date('2026-12-05T12:00:00Z');
  const base = { level: 'instance' as const, action: { type: 'trash_documents' as const } };

  it('keeps instance document rules in monitor for 7 days and says when they open', () => {
    const closed = activationGate({ ...base, state: 'monitor', activation_allowed_at: '2026-12-08T12:00:00Z' }, now);
    expect(closed.open).toBe(false);
    expect(closed.text).toContain('(3 days left in monitor)');
    expect(activationGate({ ...base, state: 'monitor', activation_allowed_at: '2026-12-05T11:00:00Z' }, now).open).toBe(true);
    expect(activationGate({ ...base, state: 'disabled', activation_allowed_at: null }, now))
      .toEqual({ open: false, text: 'Rules for everyone that move documents to Trash spend 7 days in monitor first.' });
  });

  it('does not gate a person’s rule or an instance rule that thins revisions', () => {
    expect(activationGate({ ...base, level: 'user', state: 'disabled', activation_allowed_at: null }, now).open).toBe(true);
    const thinning = { type: 'trash_revisions' as const, keep_last: 1, keep_all_younger_than: null, daily_for: 0, weekly_for: 0, monthly_for: 0, timezone: null };
    expect(activationGate({ ...base, action: thinning, state: 'disabled', activation_allowed_at: null }, now).open).toBe(true);
  });
});
