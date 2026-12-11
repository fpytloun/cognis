import { getContext, setContext } from 'svelte';
import { writable, type Writable } from 'svelte/store';
import type { RichDataResponse, RichDataWire, RichDeliverablePayload, RichParameter } from '$lib/rich-deliverable';
import type { RichDetails } from './details';

export interface LiveState {
  definitions: Record<string, RichParameter>;
  params: Record<string, unknown>;
  options: Record<string, unknown[]>;
  invalid: string[];
  result: RichDataResponse | null;
  error: string;
  loading: boolean;
  /** Sequence number of the latest data load started and of the latest one whose data was applied. */
  requested?: number;
  applied?: number;
  /** Latest load that returned stale, failed or unavailable blocks. */
  degraded?: number;
  canEdit?: boolean;
  /** The reader may download the document as a live app (it may change the document). */
  canExportLive?: boolean;
  defaults?: Record<string, unknown>;
  savingDefaults?: boolean;
  /**
   * The `pages` page the latest applied load evaluated; null for a document without pages.
   * `result` holds the blocks of every page evaluated for the current params and revision.
   */
  page?: string | null;
}
export interface LiveContext {
  state: Writable<LiveState>;
  filterParams: Writable<string[]>;
  change(name: string, value: unknown): void;
  saveDefaults(names: string[]): Promise<void>;
  refresh?: () => Promise<void>;
  /** The viewer switched pages: evaluate that page unless its data is already current. */
  showPage?: () => void;
  /** HTML of a custom block's declared source artifact, authorized like the document's data. */
  customSource?: (artifactId: string) => Promise<string>;
  /** A custom block's declared image or font as a data: URL, authorized like its source. */
  customAsset?: (artifactId: string) => Promise<string>;
  watchDocument?: DocumentWatcher;
  /**
   * Data source name → Library artifact ID for sources this viewer may open.
   * Share-link guests and unreadable sources get no entry (server-filtered details).
   */
  sourceArtifacts?: () => Promise<Record<string, string>>;
}
export interface DocumentChange { head_id: string | null; heads: Record<string, string | null>; unavailable?: boolean; action_runs_changed?: boolean }
export interface DocumentDataClient {
  details?(): Promise<RichDetails>;
  /** Evaluates one `pages` page, or the whole document when `page` is omitted. */
  evaluate(params: Record<string, unknown>, page?: string): Promise<RichDataWire>;
  definition(): Promise<{ deliverable_id: string; rich_payload: RichDeliverablePayload }>;
  watch(changed: (event: DocumentChange) => void): () => void;
  customSource?(artifactId: string): Promise<{ artifact_id: string; source: string }>;
  customAsset?(artifactId: string): Promise<CustomAsset>;
}
/** One declared custom block asset: its type (from its bytes) and base64 bytes. */
export interface CustomAsset { artifact_id: string; mime_type: string; data: string }
export const DOCUMENT_DATA_CLIENT = Symbol('rich-data-client');
export type DocumentWatcher = (
  viewId: string, id: string, mode: 'follow' | 'pinned', changed: (event: DocumentChange) => void, accessorConversationId?: string,
) => () => void;
export const DOCUMENT_WATCH = Symbol('rich-document-watch');
const key = Symbol('rich-live-data');
export function createLiveContext(definitions: Record<string, RichParameter> = {}): LiveContext {
  const context: LiveContext = {
    filterParams: writable([]),
    state: writable({
      definitions, params: Object.fromEntries(Object.entries(definitions).map(([name, definition]) => [name, definition.default])),
      options: {}, invalid: [], result: null, error: '', loading: false,
    }),
    change: (name, value) => context.state.update(state => ({ ...state, params: { ...state.params, [name]: value } })),
    saveDefaults: async () => {},
    watchDocument: getContext<DocumentWatcher | undefined>(DOCUMENT_WATCH),
  };
  setContext(key, context);
  return context;
}
export function getLiveContext(): LiveContext | undefined { return getContext(key); }

export function applyEvaluation(payload: unknown, result: RichDataResponse | null, error = ''): unknown {
  if (!payload || typeof payload !== 'object') return payload;
  const copy = JSON.parse(JSON.stringify(payload)) as Record<string, unknown>;
  copy.media_manifest = { ...((copy.media_manifest as Record<string, unknown> | undefined) ?? {}), ...result?.media_manifest };
  const layouts = new Set(['section', 'stack', 'columns', 'grid', 'card_grid', 'tabs', 'accordion', 'modal', 'card', 'action']);
  const sourceNames = Object.keys((copy.data_sources as Record<string, unknown> | undefined) ?? {});
  /** Declared data sources a block's bind/query fields read (query tables and `data.<name>` are source names). */
  function blockSources(block: Record<string, unknown>): string[] {
    const texts = Object.values(block).flatMap((field) => {
      if (!field || typeof field !== 'object' || Array.isArray(field)) return [];
      const record = field as Record<string, unknown>;
      // Quoted SQL strings are values, not table references.
      return typeof record.query === 'string' ? [{ sql: true, text: record.query.replace(/'(?:[^']|'')*'/g, "''") }]
        : typeof record.bind === 'string' ? [{ sql: false, text: record.bind }] : [];
    });
    return sourceNames.filter((name) => {
      const escaped = name.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
      // SQL identifiers are case-insensitive (`FROM SALES` reads `sales`); a binding reads a
      // source only as `data.<name>` or `data['<name>']`, never through other literals.
      const sql = new RegExp(`(?<![\\w.])${escaped}(?!\\w)`, 'i');
      const bind = new RegExp(`\\bdata\\s*(?:\\.\\s*${escaped}\\b|\\[\\s*(['"])${escaped}\\1\\s*\\])`);
      return texts.some(({ sql: isSql, text }) => (isSql ? sql : bind).test(text));
    });
  }
  function visit(value: unknown, path: string, fieldDefinition = true): [unknown, boolean] {
    if (!value || typeof value !== 'object') return [value, false];
    if (Array.isArray(value)) {
      const children = value.map((item, index) => visit(item, `${path}[${index}]`, false));
      return [children.map(([item]) => item), children.some(([, pending]) => pending)];
    }
    if (fieldDefinition && ('bind' in value || 'query' in value)) return [null, true];
    const data = result?.blocks[path];
    const block: Record<string, unknown> = { ...value };
    const dataSources = sourceNames.length ? blockSources(block) : [];
    if (dataSources.length) block.__data_sources = dataSources;
    if (data) Object.assign(block, data.fields, {
      __data_status: data.status, __data_error: data.error, __source_time: data.source_time,
    });
    let pending = false;
    for (const [key, field] of Object.entries(block)) {
      if (data && Object.hasOwn(data.fields, key)) continue;
      const [resolved, unresolved] = visit(field, `${path}.${key}`);
      block[key] = resolved;
      const childBlocks = key === 'blocks' || key === 'children'
        || (key === 'items' && layouts.has(String(block.type)));
      if (!childBlocks) pending ||= unresolved;
    }
    if (pending && !data) block.__data_status = error ? 'unavailable' : 'loading';
    return [block, pending];
  }
  if (Array.isArray(copy.pages)) {
    copy.pages = copy.pages.map((page, index) => {
      const record = page as Record<string, unknown>;
      const [blocks] = visit(record.blocks, `$.pages[${index}].blocks`);
      return { ...record, blocks };
    });
  } else [copy.blocks] = visit(copy.blocks ?? [], '$.blocks');
  return copy;
}
