/**
 * Lifecycle rules of the Library: types mirroring `cognis/core/content_lifecycle_rule_service.py`,
 * the condition field catalog, editor-tree conversion and plain-language descriptions.
 */
import { formatBytes } from '$lib/knowledge/format';

export type RuleLevel = 'user' | 'instance';
export type RuleMode = 'enforced' | 'default';
export type RuleState = 'disabled' | 'monitor' | 'active';
export type LeafOperator =
  | 'eq' | 'ne' | 'in' | 'not_in' | 'exists' | 'missing' | 'glob' | 'regex'
  | 'lt' | 'le' | 'gt' | 'ge' | 'between' | 'older_than' | 'newer_than';
export type LeafValue = boolean | number | string | number[] | string[] | null;

export interface ConditionLeaf { field: string; op: LeafOperator; value?: LeafValue; case_insensitive?: boolean }
export interface ConditionAll { all: Condition[] }
export interface ConditionAny { any: Condition[] }
export interface ConditionNot { not: Condition }
export type Condition = ConditionLeaf | ConditionAll | ConditionAny | ConditionNot;

export interface TrashRevisionsAction {
  type: 'trash_revisions'; keep_last: number; keep_all_younger_than: string | null;
  daily_for: number; weekly_for: number; monthly_for: number; timezone: string | null;
}
export type RuleAction =
  | TrashRevisionsAction
  | { type: 'trash_documents' }
  | { type: 'expire_temporary'; older_than: string }
  | { type: 'keep' };
export type ActionType = RuleAction['type'];

export interface LifecycleRuleInput {
  level: RuleLevel; name: string; mode: RuleMode | null; state: RuleState; conditions: Condition; action: RuleAction;
}

export interface LifecycleRun {
  run_id: string; sweep_id: string; rule_id: string; rule_revision: number; state: 'monitor' | 'active'; action: string;
  outcome: 'running' | 'completed' | 'capped' | 'not_ready' | 'interrupted';
  started_at: string; finished_at: string | null;
  matched: number; planned: number; trashed: number; would_trash: number; bytes: number; stored_bytes: number;
  skipped_in_use: number; skipped_held: number; skipped_not_ready: number; skipped_changed: number;
  failed: number; capped: number; regex_timeouts: number; items_truncated: number; duration_ms: number;
}
export interface UseCount { user_kind: string; ref_kind: string; count: number }
export type RunItemOutcome = 'trashed' | 'would_trash' | 'blocked_in_use' | 'held' | 'not_ready' | 'changed' | 'failed';
export interface LifecycleRunItem {
  item_id: string; run_id: string; content_kind: 'artifact' | 'deliverable'; lineage_id: string; target_id: string;
  owner_email: string | null; action: string; outcome: RunItemOutcome; reason: string | null; uses: UseCount[];
  trash_id: string | null; revision: number | null; original_bytes: number; created_at: string;
}
export interface LifecycleRunPage { runs: LifecycleRun[]; next_cursor: string | null }
export interface LifecycleRunItemPage { items: LifecycleRunItem[]; next_cursor: string | null }

export interface LifecycleRule {
  rule_id: string; level: RuleLevel; owner_email: string | null; mode: RuleMode | null; state: RuleState; name: string;
  position: number; conditions: Condition | null; conditions_redacted: boolean; action: RuleAction; revision: number;
  monitor_since: string | null; activation_allowed_at: string | null; editable: boolean;
  created_by: string | null; created_at: string; updated_by: string | null; updated_at: string;
  last_run: LifecycleRun | null; trashed_this_month: number | null;
}

export type PreviewDecision = 'would_trash' | 'in_use' | 'held';
export interface PreviewSample {
  content_kind: 'artifact' | 'deliverable'; lineage_id: string; target_id: string; revision: number | null;
  title: string | null; owner_email: string | null; action: string; decision: PreviewDecision;
  original_bytes: number; stored_bytes: number | null; uses: UseCount[];
}
export interface PreviewGroup {
  owner_email: string | null; content_kind: 'artifact' | 'deliverable'; purpose: string | null;
  items: number; would_trash: number; original_bytes: number; stored_bytes: number;
}
export interface LifecycleRulePreview {
  scope: 'mine' | 'instance'; rule_id: string | null; computed_at: string; ready: boolean;
  matched: number; planned: number; would_trash: number; original_bytes: number; stored_bytes: number;
  skipped_in_use: number; skipped_held: number; regex_timeouts: number;
  samples: PreviewSample[]; groups: PreviewGroup[];
}
export interface PreviewRequest { rule?: LifecycleRuleInput; rule_id?: string; scope?: 'mine' | 'instance' }

// ---------------------------------------------------------------- fields and operators

export type FieldType = 'enum' | 'mime' | 'text' | 'ref' | 'owner' | 'label' | 'number' | 'bytes' | 'age' | 'flag';
export interface FieldSpec { field: string; label: string; type: FieldType; hint?: string; suggestions?: string[]; instanceOnly?: boolean }

export const FIELDS: FieldSpec[] = [
  { field: 'content_kind', label: 'Documents or files', type: 'enum', suggestions: ['deliverable', 'artifact'] },
  { field: 'kind', label: 'File kind', type: 'enum', suggestions: ['image', 'file', 'audio', 'video', 'data'] },
  { field: 'purpose', label: 'Purpose', type: 'enum', hint: 'For example chat_input or artifact_write' },
  { field: 'mime_type', label: 'File type', type: 'mime', hint: 'For example image/* or text/csv' },
  { field: 'format', label: 'Document format', type: 'enum', suggestions: ['rich', 'markdown', 'html', 'plain'] },
  { field: 'presentation', label: 'Document type', type: 'enum', suggestions: ['report', 'dashboard', 'pulse'] },
  { field: 'status', label: 'Status', type: 'enum' },
  { field: 'filename', label: 'File name', type: 'text' },
  { field: 'title', label: 'Title', type: 'text' },
  { field: 'origin', label: 'Made by', type: 'ref', suggestions: ['person', 'agent', 'tool_output', 'upload'] },
  { field: 'project_id', label: 'Project', type: 'ref', hint: 'Project ID' },
  { field: 'conversation_id', label: 'Chat', type: 'ref', hint: 'Chat ID' },
  { field: 'owner_agent_id', label: 'Agent', type: 'ref', hint: 'Agent ID' },
  { field: 'author_agent_id', label: 'Written by agent', type: 'ref', hint: 'Agent ID' },
  { field: 'author_email', label: 'Written by person', type: 'ref', hint: 'Email' },
  { field: 'owner_email', label: 'Owner', type: 'owner', hint: 'Email', instanceOnly: true },
  { field: 'label', label: 'Label', type: 'label' },
  { field: 'size_bytes', label: 'Size of the current revision', type: 'bytes' },
  { field: 'total_bytes', label: 'Size of all revisions', type: 'bytes' },
  { field: 'stored_bytes', label: 'Stored size', type: 'bytes' },
  { field: 'revision_count', label: 'Number of revisions', type: 'number' },
  { field: 'revision_number', label: 'Revision number', type: 'number' },
  { field: 'created_age', label: 'Created', type: 'age' },
  { field: 'modified_age', label: 'Last changed', type: 'age' },
  { field: 'access_age', label: 'Last opened', type: 'age' },
  { field: 'is_shared', label: 'Shared with someone', type: 'flag' },
  { field: 'has_public_link', label: 'Has a public link', type: 'flag' },
  { field: 'is_favorite', label: 'Favorite', type: 'flag' },
  { field: 'in_project', label: 'In a project', type: 'flag' },
  { field: 'chat_attachment', label: 'Attached to a chat', type: 'flag' },
];

const OPERATORS: Record<FieldType, LeafOperator[]> = {
  enum: ['eq', 'ne', 'in', 'not_in'],
  mime: ['eq', 'in', 'glob'],
  text: ['eq', 'in', 'glob', 'regex'],
  ref: ['eq', 'in', 'not_in', 'exists'],
  owner: ['eq', 'in', 'glob', 'regex'],
  label: ['exists', 'missing', 'eq', 'in', 'glob', 'regex'],
  number: ['gt', 'ge', 'lt', 'le', 'between'],
  bytes: ['gt', 'ge', 'lt', 'le', 'between'],
  age: ['older_than', 'newer_than'],
  flag: ['eq'],
};
const OPERATOR_LABELS: Record<LeafOperator, string> = {
  eq: 'is', ne: 'is not', in: 'is one of', not_in: 'is none of', exists: 'is set', missing: 'is not set',
  glob: 'matches pattern', regex: 'matches regular expression', lt: 'is less than', le: 'is at most',
  gt: 'is more than', ge: 'is at least', between: 'is between', older_than: 'more than', newer_than: 'within the last',
};
const CASE_FOLDING: FieldType[] = ['mime', 'text', 'owner', 'label'];

export function fieldSpec(field: string): FieldSpec | undefined {
  return FIELDS.find((spec) => spec.field === (field.startsWith('label.') ? 'label' : field));
}
export function operatorsFor(field: string): { value: LeafOperator; label: string }[] {
  const spec = fieldSpec(field);
  return (spec ? OPERATORS[spec.type] : []).map((op) => ({ value: op, label: OPERATOR_LABELS[op] }));
}
export function supportsCaseFolding(field: string, op: LeafOperator): boolean {
  const spec = fieldSpec(field);
  return !!spec && CASE_FOLDING.includes(spec.type) && ['eq', 'in', 'glob', 'regex'].includes(op);
}

// ---------------------------------------------------------------- durations

export type DurationUnit = 'm' | 'h' | 'd' | 'w';
const UNIT_WORDS: Record<DurationUnit, [string, string]> = { m: ['minute', 'minutes'], h: ['hour', 'hours'], d: ['day', 'days'], w: ['week', 'weeks'] };
export const DURATION_UNITS: { value: DurationUnit; label: string }[] = [
  { value: 'h', label: 'hours' }, { value: 'd', label: 'days' }, { value: 'w', label: 'weeks' }, { value: 'm', label: 'minutes' },
];

export function parseDuration(value: string | null | undefined): { amount: number; unit: DurationUnit } | null {
  const found = /^([1-9][0-9]{0,5})([mhdw])$/.exec(value ?? '');
  return found ? { amount: Number(found[1]), unit: found[2] as DurationUnit } : null;
}
export function describeDuration(value: string | null | undefined): string {
  const parsed = parseDuration(value);
  if (!parsed) return value ?? '';
  const [one, many] = UNIT_WORDS[parsed.unit];
  return `${parsed.amount} ${parsed.amount === 1 ? one : many}`;
}

// ---------------------------------------------------------------- editor tree

export type ByteUnit = 'KB' | 'MB' | 'GB';
export const BYTE_UNITS: { value: ByteUnit; label: string }[] = [{ value: 'KB', label: 'KB' }, { value: 'MB', label: 'MB' }, { value: 'GB', label: 'GB' }];
const BYTE_FACTORS: Record<ByteUnit, number> = { KB: 1024, MB: 1024 ** 2, GB: 1024 ** 3 };

export interface EditorLeaf {
  id: string; type: 'leaf'; negate: boolean; field: string; labelKey: string; op: LeafOperator;
  text: string; text2: string; unit: string; caseInsensitive: boolean;
  /** The saved condition this leaf shows and how it was shown; untouched, it is saved back exactly. */
  origin: { shown: string; leaf: ConditionLeaf } | null;
}
export interface EditorGroup {
  id: string; type: 'group'; negate: boolean; match: 'all' | 'any'; children: EditorNode[];
  /** The saved rule's own root group, kept as a group even with one child. */
  saved?: boolean;
  /** Stands for a stored "not" only: with one child it is saved as `not` alone, adding no group level. */
  notOnly?: boolean;
}
export type EditorNode = EditorLeaf | EditorGroup;

let sequence = 0;
const nextId = () => `node-${++sequence}`;

export function newLeaf(field = 'kind'): EditorLeaf {
  const op = operatorsFor(field)[0]?.value ?? 'eq';
  const spec = fieldSpec(field);
  return {
    id: nextId(), type: 'leaf', negate: false, field, labelKey: '', op, text: spec?.type === 'flag' ? 'true' : '',
    text2: '', unit: spec?.type === 'age' ? 'd' : spec?.type === 'bytes' ? 'MB' : '', caseInsensitive: false, origin: null,
  };
}

function shown(leaf: EditorLeaf): string {
  return JSON.stringify([leaf.field, leaf.labelKey, leaf.op, leaf.text, leaf.text2, leaf.unit, leaf.caseInsensitive]);
}
export function newGroup(match: 'all' | 'any' = 'all', children: EditorNode[] = [newLeaf()]): EditorGroup {
  return { id: nextId(), type: 'group', negate: false, match, children };
}

/** The largest unit the size reaches, shown exactly (power-of-two factors divide without loss). */
function byteUnit(bytes: number): ByteUnit {
  return (['GB', 'MB'] as ByteUnit[]).find((unit) => bytes >= BYTE_FACTORS[unit]) ?? 'KB';
}

function leafFrom(condition: ConditionLeaf, negate: boolean): EditorLeaf {
  const isLabel = condition.field.startsWith('label.');
  const leaf: EditorLeaf = {
    ...newLeaf(isLabel ? 'label' : condition.field), negate, op: condition.op,
    labelKey: isLabel ? condition.field.slice(6) : '', caseInsensitive: !!condition.case_insensitive,
  };
  const type = fieldSpec(condition.field)?.type;
  const value = condition.value;
  if (type === 'age' && typeof value === 'string') {
    const parsed = parseDuration(value);
    leaf.text = parsed ? String(parsed.amount) : value;
    leaf.unit = parsed?.unit ?? 'd';
  } else if (type === 'bytes' && (Array.isArray(value) || typeof value === 'number')) {
    const [low, high] = Array.isArray(value) ? value.map(Number) : [value, 0];
    const unit = byteUnit(low);
    leaf.unit = unit;
    leaf.text = String(low / BYTE_FACTORS[unit]);
    if (Array.isArray(value)) leaf.text2 = String(high / BYTE_FACTORS[unit]);
  } else if (Array.isArray(value) && condition.op === 'between') {
    leaf.text = String(value[0]); leaf.text2 = String(value[1]);
  } else if (Array.isArray(value)) {
    leaf.text = value.join(', ');
  } else if (value !== undefined && value !== null) {
    leaf.text = String(value);
  }
  leaf.origin = { shown: shown(leaf), leaf: condition };
  return leaf;
}

function nodeFrom(condition: Condition, negate = false): EditorNode {
  if ('not' in condition) {
    // A node holds one "not"; a second is shown as a negated group of its own and saved as a
    // plain "not" again, so the stored shape and depth are kept (the shape decides, for
    // example, whether chat attachments may go).
    if (negate) return { ...newGroup('all', [nodeFrom(condition.not, true)]), negate: true, notOnly: true };
    return nodeFrom(condition.not, true);
  }
  if ('all' in condition) return { ...newGroup('all', condition.all.map((child) => nodeFrom(child))), negate };
  if ('any' in condition) return { ...newGroup('any', condition.any.map((child) => nodeFrom(child))), negate };
  return leafFrom(condition, negate);
}

/** The editor tree of a condition; the root is always a group. */
export function editorTree(condition: Condition): EditorGroup {
  const node = nodeFrom(condition);
  return node.type === 'group' && !node.negate ? { ...node, saved: true } : newGroup('all', [node]);
}

function leafValue(leaf: EditorLeaf): LeafValue | undefined {
  const type = fieldSpec(leaf.field)?.type;
  if (leaf.op === 'exists' || leaf.op === 'missing') return undefined;
  if (type === 'flag') return leaf.text === 'true';
  if (type === 'age') return `${leaf.text.trim()}${leaf.unit}`;
  const number = (text: string) => type === 'bytes'
    ? Math.round(Number(text) * BYTE_FACTORS[(leaf.unit || 'MB') as ByteUnit])
    : Math.round(Number(text));
  if (leaf.op === 'between') return [number(leaf.text), number(leaf.text2)];
  if (type === 'number' || type === 'bytes') return number(leaf.text);
  if (leaf.op === 'in' || leaf.op === 'not_in') return leaf.text.split(',').map((item) => item.trim()).filter(Boolean);
  return leaf.text;
}

function conditionOf(node: EditorNode): Condition {
  let condition: Condition;
  if (node.type === 'group' && node.notOnly && node.negate && node.children.length === 1) {
    return { not: conditionOf(node.children[0]) };
  }
  if (node.type === 'group') {
    const children = node.children.map(conditionOf);
    condition = node.match === 'all' ? { all: children } : { any: children };
  } else if (node.origin && shown(node) === node.origin.shown) {
    // Unchanged: save the stored condition as it was, not as the editor would rebuild it.
    condition = node.origin.leaf;
  } else {
    const field = node.field === 'label' ? `label.${node.labelKey.trim()}` : node.field;
    const leaf: ConditionLeaf = { field, op: node.op };
    const value = leafValue(node);
    if (value !== undefined) leaf.value = value;
    if (node.caseInsensitive && supportsCaseFolding(node.field, node.op)) leaf.case_insensitive = true;
    condition = leaf;
  }
  return node.negate ? { not: condition } : condition;
}

/** The API condition of an editor tree; a root group with one child is that child. */
export function treeCondition(root: EditorGroup): Condition {
  // Only the editor's own wrapper is dropped: a saved group's shape decides how the rule
  // applies (for example whether it may remove chat attachments).
  if (!root.saved && root.children.length === 1 && !root.negate) return conditionOf(root.children[0]);
  return conditionOf(root);
}

/** What still has to be filled in before a preview makes sense, or null. */
export function incompleteReason(root: EditorGroup): string | null {
  const check = (node: EditorNode): string | null => {
    if (node.type === 'group') {
      if (!node.children.length) return 'Each group needs at least one condition.';
      for (const child of node.children) { const reason = check(child); if (reason) return reason; }
      return null;
    }
    if (node.field === 'label' && !node.labelKey.trim()) return 'Name the label each label condition checks.';
    if (node.op === 'exists' || node.op === 'missing' || fieldSpec(node.field)?.type === 'flag') return null;
    if (!node.text.trim() || (node.op === 'between' && !node.text2.trim())) return `Enter a value for ${fieldLabel(node.field, node.labelKey)}.`;
    return null;
  };
  return check(root);
}

// ---------------------------------------------------------------- descriptions

function fieldLabel(field: string, key = ''): string {
  if (field.startsWith('label.')) return `label ${field.slice(6)}`;
  if (field === 'label') return `label ${key || '…'}`;
  return (fieldSpec(field)?.label ?? field).toLowerCase();
}

function valueText(leaf: ConditionLeaf): string {
  const type = fieldSpec(leaf.field)?.type;
  const value = leaf.value;
  if (type === 'flag') return '';
  if (type === 'age') return describeDuration(String(value)) + (leaf.op === 'older_than' ? ' ago' : '');
  if (type === 'bytes') return Array.isArray(value) ? `${formatBytes(Number(value[0]))} and ${formatBytes(Number(value[1]))}` : formatBytes(Number(value));
  if (Array.isArray(value)) return leaf.op === 'between' ? `${value[0]} and ${value[1]}` : value.join(', ');
  return value === undefined || value === null ? '' : String(value);
}

function describeLeaf(leaf: ConditionLeaf, negate: boolean): string {
  const type = fieldSpec(leaf.field)?.type;
  if (type === 'flag') {
    const yes = (leaf.value === true) !== negate;
    return yes ? fieldLabel(leaf.field) : `not ${fieldLabel(leaf.field)}`;
  }
  const text = `${fieldLabel(leaf.field)} ${OPERATOR_LABELS[leaf.op]} ${valueText(leaf)}`.trim();
  return negate ? `not (${text})` : text;
}

/** A short plain-language reading of a condition tree. */
export function describeCondition(condition: Condition | null, negate = false, nested = false): string {
  if (condition === null) return 'Conditions are not shown';
  if ('not' in condition) return describeCondition(condition.not, !negate, nested);
  if ('all' in condition || 'any' in condition) {
    const children = 'all' in condition ? condition.all : condition.any;
    const joined = children.map((child) => describeCondition(child, false, true)).join('all' in condition ? ' and ' : ' or ');
    // Brackets only where they change the reading: inside another group or after "not".
    const text = children.length > 1 && (nested || negate) ? `(${joined})` : joined;
    return negate ? `not ${text}` : text;
  }
  return describeLeaf(condition, negate);
}

export const ACTION_LABELS: Record<ActionType, string> = {
  trash_revisions: 'Move older revisions to Trash',
  trash_documents: 'Move documents to Trash',
  expire_temporary: 'Remove uploads that were never sent',
  keep: 'Keep',
};

export function describeAction(action: RuleAction): string {
  switch (action.type) {
    case 'trash_documents': return 'Moves matching documents and files to Trash';
    case 'keep': return 'Keeps matching content';
    case 'expire_temporary':
      return `Removes uploads never sent within ${describeDuration(action.older_than)} for good (they skip Trash)`;
    case 'trash_revisions': {
      const kept = [`the newest ${action.keep_last === 1 ? 'revision' : `${action.keep_last} revisions`}`];
      if (action.keep_all_younger_than) kept.push(`everything from the last ${describeDuration(action.keep_all_younger_than)}`);
      if (action.daily_for) kept.push(`one a day for ${action.daily_for} days`);
      if (action.weekly_for) kept.push(`one a week for ${action.weekly_for} weeks`);
      if (action.monthly_for) kept.push(`one a month for ${action.monthly_for} months`);
      return `Moves older revisions to Trash; keeps ${kept.join(', ')}`;
    }
  }
}

/** What an active rule does on each run, including whether it can be undone. */
export function actionEffect(action: RuleAction): string {
  switch (action.type) {
    case 'expire_temporary': return 'removes matching uploads for good on each run, skipping Trash, so they cannot be restored';
    case 'keep': return 'keeps matching content, so later rules leave it alone';
    default: return 'moves matching content to Trash on each run; it can be restored from Trash until Trash deletes it';
  }
}

export function defaultAction(type: ActionType, timezone: string | null): RuleAction {
  switch (type) {
    case 'trash_revisions':
      return { type, keep_last: 1, keep_all_younger_than: null, daily_for: 0, weekly_for: 0, monthly_for: 0, timezone };
    case 'expire_temporary': return { type, older_than: '6h' };
    default: return { type };
  }
}

export function browserTimeZone(): string {
  return Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC';
}

// ---------------------------------------------------------------- states, gates and outcomes

export const STATE_OPTIONS: { value: RuleState; label: string }[] = [
  { value: 'disabled', label: 'Off' }, { value: 'monitor', label: 'Monitor' }, { value: 'active', label: 'Active' },
];
export const MODE_LABELS: Record<RuleMode, string> = { enforced: 'Enforced', default: 'Default' };

/** Status keys of the shared vocabulary (`$lib/status`) for a rule state and a run. */
export function ruleStatus(state: RuleState): string {
  return `rule_${state}`;
}
export function runStatus(run: LifecycleRun): string {
  if (run.outcome === 'capped' || run.outcome === 'not_ready') return `run_${run.outcome}`;
  return run.outcome === 'interrupted' ? 'failed' : run.outcome;
}

export function formatWhen(iso: string): string {
  return new Date(iso).toLocaleString(undefined, { month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' });
}

/** Whether an instance rule may become active now, and when it can if not. */
export function activationGate(rule: Pick<LifecycleRule, 'level' | 'state' | 'action' | 'activation_allowed_at'>, now = new Date()):
  { open: boolean; text: string } {
  if (rule.level !== 'instance' || rule.action.type !== 'trash_documents') return { open: true, text: '' };
  if (rule.state === 'active') return { open: true, text: '' };
  if (rule.state !== 'monitor' || !rule.activation_allowed_at) {
    return { open: false, text: 'Rules for everyone that move documents to Trash spend 7 days in monitor first.' };
  }
  const opens = new Date(rule.activation_allowed_at);
  if (opens <= now) return { open: true, text: 'Monitored for 7 days; it can be activated.' };
  const days = Math.max(1, Math.ceil((opens.getTime() - now.getTime()) / 86_400_000));
  return { open: false, text: `Can be activated from ${formatWhen(rule.activation_allowed_at)} (${days === 1 ? '1 day' : `${days} days`} left in monitor).` };
}

/** How long a rule has been in monitor, or '' when it is not in monitor. */
export function monitorSummary(rule: Pick<LifecycleRule, 'state' | 'monitor_since'>, now = new Date()): string {
  if (rule.state !== 'monitor' || !rule.monitor_since) return '';
  const days = Math.floor((now.getTime() - new Date(rule.monitor_since).getTime()) / 86_400_000);
  return days < 1 ? 'In monitor since today.' : `In monitor for ${days === 1 ? '1 day' : `${days} days`}.`;
}

/** One sentence for a rule; conditions that name people are withheld from others. */
export function describeRule(rule: Pick<LifecycleRule, 'action' | 'conditions'>): string {
  if (rule.conditions === null) return `${describeAction(rule.action)}; its conditions name specific people, so they are not shown.`;
  return `${describeAction(rule.action)} when ${describeCondition(rule.conditions)}.`;
}

export function runSummary(run: LifecycleRun): string {
  const parts: string[] = [];
  const count = run.state === 'monitor' ? run.would_trash : run.trashed;
  // Expired uploads are gone for good; everything else went to Trash.
  const [verb, noun] = run.action === 'expire_temporary' ? ['remove', 'upload'] : ['move', 'item'];
  const what = `${count} ${count === 1 ? noun : `${noun}s`}`;
  parts.push(run.state === 'monitor' ? `would ${verb} ${what}` : `${verb}d ${what}`);
  if (run.bytes) parts.push(formatBytes(run.bytes));
  if (run.skipped_in_use) parts.push(`${run.skipped_in_use} kept because in use`);
  if (run.skipped_held) parts.push(`${run.skipped_held} kept after a restore`);
  if (run.capped) parts.push(`${run.capped} left for the next run`);
  return parts.join(' · ');
}

const ITEM_OUTCOMES: Record<RunItemOutcome, string> = {
  trashed: 'Moved to Trash',
  would_trash: 'Would move to Trash',
  blocked_in_use: 'Kept: in use',
  held: 'Kept: restored recently',
  not_ready: 'Skipped: Cognis is still indexing what uses content',
  changed: 'Skipped: it or the rule changed before it was moved',
  failed: 'Skipped: could not be moved',
};
export function itemOutcomeLabel(item: Pick<LifecycleRunItem, 'outcome' | 'action'>): string {
  if (item.outcome === 'trashed' && item.action === 'expire_temporary') return 'Removed';
  if (item.outcome === 'would_trash' && item.action === 'expire_temporary') return 'Would be removed';
  return ITEM_OUTCOMES[item.outcome];
}
export function itemGroup(outcome: RunItemOutcome): 'acted' | 'kept' | 'skipped' {
  if (outcome === 'trashed' || outcome === 'would_trash') return 'acted';
  if (outcome === 'blocked_in_use' || outcome === 'held') return 'kept';
  return 'skipped';
}

const USER_KINDS: Record<string, [string, string]> = {
  document: ['document', 'documents'], chat: ['chat', 'chats'], knowledgebase: ['knowledgebase', 'knowledgebases'],
  schedule: ['schedule', 'schedules'], task: ['task', 'tasks'], workflow: ['workflow', 'workflows'],
  comment: ['comment thread', 'comment threads'], job: ['job', 'jobs'],
};
export function describeUses(uses: UseCount[]): string {
  const totals = new Map<string, number>();
  for (const use of uses) totals.set(use.user_kind, (totals.get(use.user_kind) ?? 0) + use.count);
  return [...totals.entries()].map(([kind, count]) => {
    const [one, many] = USER_KINDS[kind] ?? [kind, kind];
    return `${count} ${count === 1 ? one : many}`;
  }).join(', ');
}

const PREVIEW_DECISIONS: Record<PreviewDecision, string> = {
  would_trash: 'Would move to Trash', in_use: 'Kept: in use', held: 'Kept: restored recently',
};
export function previewDecisionLabel(sample: PreviewSample): string {
  if (sample.decision === 'would_trash' && sample.action === 'expire_temporary') return 'Would be removed';
  return PREVIEW_DECISIONS[sample.decision];
}

/** A plain message for a refused rule operation (the service's codes stay out of the UI). */
export function ruleErrorMessage(error: unknown): string {
  const failure = error as { code?: string; message?: string; details?: Record<string, unknown> | null };
  switch (failure?.code) {
    case 'revision_conflict': return 'This rule changed since you opened it. Close it and open it again.';
    case 'order_conflict': return 'The rules changed meanwhile. The list was reloaded; try again.';
    case 'forbidden': return 'You cannot change this rule.';
    case 'not_found': return 'This rule no longer exists.';
    case 'too_many_rules': return 'You have reached the limit of 50 rules.';
    case 'validation_error': {
      // The rule's own checks (pattern position, depth, fields) come as value errors; the
      // other condition shapes only add "Field required" before them.
      const errors = (failure.details?.errors as { type?: string; msg?: string }[] | undefined) ?? [];
      const chosen = errors.find((item) => item.type === 'value_error') ?? errors[0];
      return chosen?.msg?.replace(/^Value error, /, '') || 'The rule is not complete.';
    }
    default: return failure?.message || 'Something went wrong. Try again.';
  }
}
