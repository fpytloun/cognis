import { getContext, setContext } from 'svelte';
import { writable } from 'svelte/store';
import type { RichParameter } from '$lib/rich-deliverable';
import type { createActionsRuntime } from './actions-runtime';
import { cropRegion, type Crop } from './image-crop';

export interface RowAction { run: string; input: string }
type RowCellValue = string | number | boolean;
/** Per-row icon action prefilled from row columns (`TableRowAction`). */
export interface TableRowAction {
  run: string;
  label?: string;
  icon?: 'pencil' | 'trash' | 'play' | 'check' | 'plus' | 'copy' | 'archive';
  /** Action input name -> row column whose value prefills it. */
  inputs?: Record<string, string>;
  when?: { column: string; equals?: RowCellValue; in?: RowCellValue[] };
}
/** Presentation-only eligibility; the action's workflow still decides what may change. */
export function rowActionVisible(action: TableRowAction, row: Record<string, unknown>): boolean {
  if (!action.when) return true;
  const value = row[action.when.column];
  return action.when.in ? action.when.in.some(item => item === value) : value === action.when.equals;
}
/**
 * Prefill values from mapped row columns. Cells are untrusted: only values that fit the
 * input's type are used, the rest fall back to declared defaults, and admission still
 * validates whatever the person submits.
 */
export function rowActionValues(
  definition: ActionDefinition | undefined, action: TableRowAction, row: Record<string, unknown>,
  /** Evaluated enum choices for bound options, keyed by input name. */
  choices: Record<string, unknown[]> = {},
): Record<string, unknown> {
  const values: Record<string, unknown> = {};
  for (const [name, column] of Object.entries(action.inputs ?? {})) {
    const input = definition?.inputs?.[name];
    const cell = row[column];
    if (!input || cell === null || cell === undefined) continue;
    if (input.type === 'image_crop') {
      // The photo column itself; its crop column starts the editor.
      if (typeof cell === 'string' && /^art_[0-9a-f]{32}$/.test(cell)) {
        values[name] = { image: cell, crop: cropRegion(row[`${column}_crop`]) } satisfies ImageCropPrefill;
      }
      continue;
    }
    const value = rowCellValue(input, cell, choices[name]);
    if (value !== undefined) values[name] = value;
  }
  return values;
}
/** The cell as a value of the input's type, or undefined to keep the declared default. */
function rowCellValue(input: ActionInput, cell: unknown, choices: unknown[] | undefined): unknown {
  switch (input.type) {
    case 'number': {
      const number = typeof cell === 'number' ? cell : typeof cell === 'string' && cell.trim() ? Number(cell) : NaN;
      return Number.isFinite(number) ? number : undefined;
    }
    case 'text':
      return ['string', 'number', 'boolean'].includes(typeof cell) ? String(cell) : undefined;
    case 'boolean':
      return typeof cell === 'boolean' ? cell : undefined;
    case 'enum': {
      // Only offered choices prefill; the form could not show anything else.
      const offered = Array.isArray(input.options) ? input.options : choices ?? [];
      const items = input.multiple ? (Array.isArray(cell) ? cell : [cell]) : [cell];
      if (!input.multiple && Array.isArray(cell)) return undefined;
      if (!items.length || !items.every(item => offered.includes(item as never))) return undefined;
      return input.multiple ? items : cell;
    }
    default:
      // Authoring rejects mappings to any other input type.
      return undefined;
  }
}
/** Form presentation shared by every action input (`ActionInputPresentation`). */
export interface ActionInputPresentation { label?: string | null; description?: string | null; advanced?: boolean }
type Bound<T> = T | { bind: string };
export type ActionInput = ActionInputPresentation & (
  | Exclude<RichParameter, { type: 'number' | 'text' }>
  | {
    type: 'number'; min: number; max: number; default?: Bound<number> | null;
    required?: boolean; placeholder?: string | null; display?: 'stars' | null; integer?: boolean;
  }
  | { type: 'text'; max_length: number; default?: Bound<string>; required?: boolean; placeholder?: string | null }
  | { type: 'datetime'; default?: string } | FileActionInput | ImageCropActionInput);
/** A square crop of a row's photo, submitted as `[x1, y1, x2, y2]` in percent (`ImageCropInput`). */
export interface ImageCropActionInput { type: 'image_crop'; required?: boolean }
/** Row prefill of an `image_crop` input: the photo artifact and the row's current crop. */
export interface ImageCropPrefill { image: string; crop: Crop | null }
export const ACTION_IMAGE_PREVIEW = /^image\/(avif|bmp|gif|jpeg|png|webp|x-icon)$/;
export interface FileActionInput { type: 'file'; accept: string[]; max_bytes: number; max_files: number; required?: boolean }
/** Picker filter: the server stores HEIF photos (iPhone) as JPEG, so a JPEG input offers them too. */
export function actionFileAccept(accept: string[]): string {
  const extra = accept.includes('image/jpeg') || accept.includes('image/*')
    ? ['image/heic', 'image/heif', '.heic', '.heif'].filter(item => !accept.includes(item)) : [];
  return [...accept, ...extra].join(',');
}
/** Upload type; browsers without HEIF support report an empty type for it. */
export function actionFileType(file: File): string {
  return file.type || (/\.hei[cf]$/i.test(file.name) ? 'image/heic' : 'application/octet-stream');
}
export function actionInputLabel(name: string, input?: ActionInputPresentation): string {
  if (input?.label) return input.label;
  const label = name.replace(/([a-z0-9])([A-Z])/g, '$1 $2').replace(/[_-]+/g, ' ').toLowerCase();
  return label.charAt(0).toUpperCase() + label.slice(1);
}
/** Whether an input counts as provided; mirrors `input_filled` on the server. */
export function actionInputFilled(value: unknown): boolean {
  if (typeof value === 'string') return value.trim() !== '';
  if (Array.isArray(value)) return value.length > 0;
  return value !== null && value !== undefined && !(typeof value === 'number' && Number.isNaN(value));
}
/** Client mirror of the server-side `require_any` rule; the server stays authoritative. */
export function unmetRequireAny(definition: ActionDefinition, values: Record<string, unknown>): string | null {
  for (const group of definition.require_any ?? []) {
    if (!group.some(name => actionInputFilled(values[name]))) {
      return `Provide at least one of: ${group.map(name => actionInputLabel(name, definition.inputs?.[name])).join(', ')}.`;
    }
  }
  return null;
}
export interface ActionFileRef { artifact_id: string; filename: string; mime_type: string; size_bytes: number }
export interface ActionDefinition {
  label: string; description?: string; confirm?: boolean;
  inputs?: Record<string, ActionInput>;
  /** At least one input of each group must be provided. */
  require_any?: string[][];
  /** Present when the action asks the publishing agent instead of running a workflow. */
  chat?: string;
  /** false: a custom block's request runs without the viewer's confirmation dialog. */
  confirm_in_view?: boolean;
  /** Opts a one-click workflow into reusing a matching completed run. */
  idempotent?: boolean;
}
export interface ActionRun {
  run_id: string; deliverable_id: string; action: string; triggered_by: string;
  surface: 'owner' | 'grant' | 'project' | 'link'; guest_label: string | null;
  status: string; outcome_summary: string | null; error: string | null;
  /** 'document' when error is the document's own error() text, shown as written. */
  error_source?: 'document' | null;
  task_id: string | null; submission_id: string | null; created_at: string; completed_at: string | null;
  conversation_id: string | null; share_id: string | null;
  inputs: Record<string, unknown>; params: Record<string, unknown>;
  steps: { name: string; type: string; status: string }[]; owner_attention: string | null;
  /** Only on a run request a one-click action answered with an earlier identical run. */
  joined?: 'in_flight' | 'debounced' | 'unchanged' | null;
}
export interface ActionRuns { items: ActionRun[]; agent_name?: string | null; can_act: boolean; can_inspect: boolean }
export function chatActionSubtitle(agentName: string | null): string {
  return `Asks ${agentName || 'the agent'} · answer appears in a conversation`;
}
export function conversationHref(conversationId: string): string {
  return `/chat/${encodeURIComponent(conversationId)}`;
}
export interface DocumentActionClient {
  list(id: string): Promise<ActionRuns>;
  upload(id: string, action: string, input: string, key: string, slot: number, file: File, progress: (value: number) => void): Promise<ActionFileRef>;
  file(id: string, run: string, artifact: string): Promise<{ url: string }>;
  run(id: string, action: string, input: {
    inputs: Record<string, unknown>; params: Record<string, unknown>; idempotency_key: string;
  }): Promise<ActionRun>;
}
export const DOCUMENT_ACTION_CLIENT = Symbol('document-actions-client');
export const ACTION_OVERLAY_TARGET = Symbol('rich-action-overlay-target');
const key = Symbol('rich-actions');
/**
 * One submitted action whose result is not yet on screen. The runtime owns every transition:
 * submitting -> running -> syncing (run completed, waiting for the next data load) -> saved,
 * or failed. Nothing about it is persisted; a reload shows server state.
 */
export interface PendingAction {
  id: string; action: string;
  /** Inputs fixed by the trigger, such as a row key. */
  fixed: Record<string, unknown>;
  /** Submitted editable values, shown optimistically while the phase is active. */
  inputs: Record<string, unknown>;
  phase: 'submitting' | 'running' | 'syncing' | 'saved' | 'failed';
  runId: string | null;
  /** Data-load counter when the run was seen completed; a later applied load confirms it. */
  mark: number;
  error: string;
  verb: 'Saving…' | 'Running…';
  done: 'Saved' | 'Done';
}
export const ACTIVE_PENDING_PHASES: readonly PendingAction['phase'][] = ['submitting', 'running', 'syncing'];
export interface ActionState {
  definitions: Record<string, ActionDefinition>; items: ActionRun[]; pending: PendingAction[];
  canAct: boolean; canInspect: boolean; interactive: boolean; open: boolean;
  selected: string | null; error: string; agentName: string | null;
}
export function createActionsContext(overlayTarget?: () => HTMLElement | null) {
  const state = writable<ActionState>({
    definitions: {}, items: [], pending: [], canAct: false, canInspect: false,
    interactive: false, open: false, selected: null, error: '', agentName: null,
  });
  const context = {
    state,
    runtime: null as ReturnType<typeof createActionsRuntime> | null,
  };
  setContext(key, context);
  if (overlayTarget) setContext(ACTION_OVERLAY_TARGET, overlayTarget);
  return context;
}
export function getActionsContext(): ReturnType<typeof createActionsContext> | undefined { return getContext(key); }
