/** Human Library contracts. Empty scope IDs select the unassigned folder. */
import type { DeliverableIcon, RecordingSummary } from '$lib/types/api';

export type LibraryKind = 'deliverable' | 'artifact';
export type LibraryGrouping = 'none' | 'project' | 'conversation' | 'project_conversation';
export interface LibraryFilters {
  kind?: LibraryKind;
  q?: string;
  project_id?: string;
  conversation_id?: string;
  source_id?: string;
  /** A schedule, same-title task group or conversation folder. */
  group_id?: string;
  agent_id?: string;
  origin?: 'all' | 'user' | 'agent' | 'other';
  ownership?: 'all' | 'mine' | 'shared';
  format?: string;
  after?: string;
  before?: string;
  sort?: 'updated' | 'created';
  favorites?: boolean;
}
export interface LibraryItem {
  id: string;
  kind: LibraryKind;
  title: string | null;
  format: string;
  owner_email: string | null;
  owner_disabled?: boolean;
  author_email?: string | null;
  author_disabled?: boolean;
  author_agent_id?: string | null;
  agent_id: string | null;
  agent_name: string | null;
  project_id: string | null;
  project_name: string | null;
  conversation_id: string | null;
  conversation_title: string | null;
  task_id: string | null;
  task_title: string | null;
  source_id?: string | null;
  source_title?: string | null;
  /** When the producing task run started. */
  run_at?: string | null;
  lineage_id: string | null;
  revision: number;
  /** Live revisions of the document and their original bytes; null for temporary uploads and replaced drafts. */
  revision_count?: number | null;
  lineage_original_bytes?: number | null;
  /** Labels of the whole document and the version a label change must name. */
  labels?: Record<string, string>;
  labels_version?: string;
  /** When any revision was last opened; null when not opened since tracking began. */
  last_accessed_at?: string | null;
  created_at: string;
  updated_at: string;
  size_bytes: number;
  status: string;
  origin: 'user' | 'agent' | 'other';
  is_readonly: boolean;
  /** May move it to Trash: the owner, or an owner or manager of its project. */
  can_trash?: boolean;
  is_favorite?: boolean;
  /** Open comments on any revision; only reported to the owner. */
  open_comments?: number;
  /** How the owner shares this item; empty for private items and items owned by others. */
  sharing?: LibrarySharing[];
  agent_avatar_url?: string | null;
  project_avatar_url?: string | null;
  project_icon?: string | null;
  project_color?: string | null;
  /** Present for recordings; the title is the recording title. */
  recording?: RecordingSummary | null;
  /** The deliverable's identity icon; it replaces the type icon or thumbnail. */
  icon?: DeliverableIcon | null;
}
export type LibrarySharing = 'project' | 'people' | 'link';
export type LibraryGroupBy = 'project' | 'conversation' | 'run' | 'agent' | 'format';
/** `kind` and `runs` describe conversation folders; `at` is the last activity, or the start of a run. */
export interface LibraryGroup { id: string; label: string; count: number; kind?: 'conversation' | 'schedule' | 'title' | null; runs?: number | null; at?: string | null }

export interface LibraryPage { items: LibraryItem[]; next_cursor: string | null }
export interface LibraryGroupsPage { groups: LibraryGroup[]; next_cursor: string | null }

/** Storage analysis scope: your content, a project where you hold a role, or the whole instance (admins). */
export type StorageScope = 'mine' | 'instance' | `project:${string}`;
export type StorageCategoryName = 'head' | 'older' | 'temporary';
export type StorageDimension = 'kind' | 'purpose' | 'mime' | 'project' | 'owner' | 'access_age';
export type StorageLineageOrder = 'total_bytes' | 'revision_count';

/** `stored_bytes` sums measured rows only; `measured_*` are their count and original bytes. */
export interface StorageCategory {
  category: StorageCategoryName;
  objects: number;
  original_bytes: number;
  stored_bytes: number;
  measured_objects: number;
  measured_original_bytes: number;
}
/** What the latest storage inventory found beyond Library content (instance scope only). */
export interface StorageInventoryReport {
  day: string;
  computed_at: string;
  other_objects: number;
  other_bytes: number;
  orphan_objects: number;
  orphan_bytes: number;
  missing_objects: number;
  missing_original_bytes: number;
}
export interface StorageSummary {
  scope: string;
  computed_at: string;
  objects: number;
  original_bytes: number;
  stored_bytes: number;
  measured_objects: number;
  measured_original_bytes: number;
  categories: StorageCategory[];
  /** When the latest storage inventory ran; null before the first. */
  inventory_at: string | null;
  inventory: StorageInventoryReport | null;
}
/** `key` is null for content without a value; `label` names a project the viewer can read. */
export interface StorageBreakdownRow {
  key: string | null;
  label: string | null;
  objects: number;
  original_bytes: number;
  /** Bytes in object storage of the measured rows. */
  stored_bytes: number;
}
export interface StorageBreakdownOther {
  keys: number;
  objects: number;
  original_bytes: number;
  stored_bytes: number;
}
export interface StorageBreakdown {
  scope: string;
  computed_at: string;
  dimension: StorageDimension;
  rows: StorageBreakdownRow[];
  other: StorageBreakdownOther | null;
  access_tracking_started_at?: string | null;
}
/** One document with all its revisions; `title` is null when the viewer may not see it. */
export interface StorageLineage {
  kind: LibraryKind;
  id: string;
  lineage_id: string;
  title: string | null;
  format: string;
  owner_email: string | null;
  project_id: string | null;
  revision_count: number;
  head_bytes: number;
  original_bytes: number;
  first_created_at: string;
  last_created_at: string;
}
export interface StorageLineages {
  scope: string;
  computed_at: string;
  order: StorageLineageOrder;
  items: StorageLineage[];
}
export interface StorageGrowthDay {
  day: string;
  objects: number;
  original_bytes: number;
}
/** Library content of the scope as the storage inventory measured it on one day. */
export interface StorageSnapshotDay {
  day: string;
  objects: number;
  original_bytes: number;
  stored_bytes: number;
  measured_objects: number;
  measured_original_bytes: number;
}
export interface StorageGrowth {
  scope: string;
  computed_at: string;
  days: StorageGrowthDay[];
  /** Daily inventory totals, oldest first, only for days the inventory ran. */
  snapshots: StorageSnapshotDay[];
}

export type TrashScope = 'document' | 'revision';
/** One revision a delete moves, or a Trash entry holds. */
export interface TrashedItem {
  kind: LibraryKind;
  id: string;
  lineage_id: string;
  revision: number;
  original_bytes: number;
  stored_bytes?: number | null;
}
/** One user of content. Another person's users carry only their owner: no ID and no title. */
export interface ContentUseItem {
  target_id: string;
  user_kind: string;
  ref_kind: string;
  /** False for plain links: they break, but do not block. */
  blocking: boolean;
  user_id?: string | null;
  title?: string | null;
  owner_email?: string | null;
}
/** What a delete would move, what blocks it, and which links would break. */
export interface DeletionImpact {
  kind: LibraryKind;
  ref: string;
  scope: TrashScope;
  lineage_id: string;
  title: string | null;
  items: TrashedItem[];
  original_bytes: number;
  stored_bytes: number | null;
  in_use: ContentUseItem[];
  links: ContentUseItem[];
  /** The person's own files only this document uses. */
  exclusive_dependencies: TrashedItem[];
  /** Links that break only when the exclusive dependencies go too. */
  dependency_links: ContentUseItem[];
  impact_digest: string;
}
export interface TrashEntry {
  trash_id: string;
  kind: LibraryKind;
  lineage_id: string;
  scope: TrashScope;
  owner_email: string;
  project_id: string | null;
  title: string | null;
  item_count: number;
  original_bytes: number;
  stored_bytes: number | null;
  actor_kind: 'person' | 'agent' | 'rule';
  actor_email: string | null;
  actor_agent_id: string | null;
  rule_id: string | null;
  /** A lifecycle rule removed chat attachments by explicit choice. */
  chat_attachments_allowed?: boolean;
  state: 'trashed' | 'restored' | 'purged';
  trashed_at: string;
  purge_after: string;
  restored_at: string | null;
  purged_at: string | null;
}
export interface TrashResult { entry: TrashEntry; items: TrashedItem[] }
export interface RestoreResult { entry: TrashEntry; items: TrashedItem[]; head_id: string | null }
export interface TrashPage { entries: TrashEntry[]; next_cursor: string | null }
/** `details` of an `in_trash` answer; `trash_id` only for people who may restore. */
export interface TrashedContent { purge_after: string | null; trash_id: string | null }

const USER_NOUNS: Record<string, string> = {
  document: 'Document', knowledgebase: 'Knowledgebase', task: 'Task', schedule: 'Schedule',
  audio_job: 'Audio job', video_job: 'Video job', chat: 'Chat', feedback: 'Comment thread', workflow: 'Workflow'
};

function useHref(kind: string, id: string): string | null {
  const ref = encodeURIComponent(id);
  if (kind === 'document') return `/library/deliverable/${ref}`;
  if (kind === 'chat') return `/chat/${ref}`;
  if (kind === 'task') return `/tasks/${ref}`;
  if (kind === 'knowledgebase') return `/knowledge/${ref}`;
  return null;
}

export interface ContentUseRow { key: string; noun: string; name: string; href: string | null; count: number }

/**
 * Uses as a person reads them: their own and those they may open by name with a link,
 * other people's counted per kind and owner.
 */
export function contentUseRows(uses: ContentUseItem[]): ContentUseRow[] {
  const rows = new Map<string, ContentUseRow>();
  for (const use of uses) {
    const noun = USER_NOUNS[use.user_kind] ?? use.user_kind;
    const key = use.user_id ? `${use.user_kind}:${use.user_id}` : `${use.user_kind}|${use.owner_email ?? ''}`;
    const row = rows.get(key);
    if (row) {
      if (!use.user_id) row.count += 1;
      continue;
    }
    rows.set(key, use.user_id
      ? { key, noun, name: use.title || use.user_id, href: useHref(use.user_kind, use.user_id), count: 1 }
      : { key, noun, name: `of ${use.owner_email ?? 'another person'}`, href: null, count: 1 });
  }
  return [...rows.values()];
}

/** Who removed a Trash entry, from the reader's side. */
export function trashActorLabel(entry: Pick<TrashEntry, 'actor_kind' | 'actor_email' | 'actor_agent_id'>, me: string | null | undefined): string {
  if (entry.actor_kind === 'rule') return 'Lifecycle rule';
  if (entry.actor_kind === 'agent') return `Agent ${entry.actor_agent_id ?? ''}`.trim();
  return entry.actor_email && entry.actor_email === me ? 'You' : entry.actor_email ?? 'Someone';
}

/** Whole days left before permanent deletion, never below zero. */
export function daysUntil(iso: string, now = Date.now()): number {
  return Math.max(0, Math.ceil((Date.parse(iso) - now) / 86_400_000));
}

/** Measured original bytes per stored byte (3 means a third is stored), or null before anything is measured. */
export function storageCompression(totals: Pick<StorageSummary, 'stored_bytes' | 'measured_original_bytes'>): number | null {
  return totals.stored_bytes > 0 && totals.measured_original_bytes > 0 ? totals.measured_original_bytes / totals.stored_bytes : null;
}

export function formatRatio(value: number): string {
  return `${value.toLocaleString(undefined, { maximumFractionDigits: value < 10 ? 1 : 0 })}×`;
}

/** Share of the scope's original bytes whose stored size is known. */
export function storageCoverage(totals: Pick<StorageSummary, 'original_bytes' | 'measured_original_bytes' | 'objects' | 'measured_objects'>): number {
  if (totals.original_bytes > 0) return totals.measured_original_bytes / totals.original_bytes;
  return totals.objects > 0 ? totals.measured_objects / totals.objects : 1;
}

export function formatPercent(value: number): string {
  if (value > 0 && value < 0.001) return '<0.1%';
  if (value < 1 && value > 0.999) return '>99.9%';
  return `${(value * 100).toLocaleString(undefined, { maximumFractionDigits: 1 })}%`;
}

export function storageCount(objects: number): string {
  return `${objects.toLocaleString()} ${objects === 1 ? 'item' : 'items'}`;
}

/** Display name of one breakdown value; deliverables have no purpose. */
export function storageKeyLabel(dimension: StorageDimension, row: Pick<StorageBreakdownRow, 'key' | 'label'>): string {
  if (dimension === 'kind') return row.key === 'deliverable' ? 'Deliverables' : 'Files';
  if (dimension === 'purpose') return row.key ?? 'Deliverables';
  if (dimension === 'mime') return row.key ? formatLabel(row.key) : 'Unknown';
  if (dimension === 'project') return row.label ?? row.key ?? 'No project';
  if (dimension === 'access_age') return ACCESS_AGE_LABELS[row.key ?? ''] ?? row.key ?? '';
  return row.key ?? 'No owner';
}

const ACCESS_AGE_LABELS: Record<string, string> = {
  '30d': 'Opened in the last 30 days',
  '90d': 'Opened 30–90 days ago',
  '365d': 'Opened 90–365 days ago',
  older: 'Opened over a year ago',
  never: 'Not opened since tracking began',
};

export const LABEL_KEY_PATTERN = /^[a-z][a-z0-9_.-]{0,63}$/;
export const MAX_LABELS = 32;
export const MAX_LABEL_VALUE_LENGTH = 256;

/** The first problem of an edited label set, or null when the server would accept it. */
export function labelSetError(labels: Array<{ key: string; value: string }>): string | null {
  if (labels.length > MAX_LABELS) return `A document has at most ${MAX_LABELS} labels.`;
  const seen = new Set<string>();
  for (const { key, value } of labels) {
    if (!LABEL_KEY_PATTERN.test(key)) return `“${key}” is not a valid key: start with a lowercase letter, then a–z, 0–9, _ . - (at most 64).`;
    if (seen.has(key)) return `“${key}” is used twice.`;
    if (value.length > MAX_LABEL_VALUE_LENGTH) return `The value of “${key}” is longer than ${MAX_LABEL_VALUE_LENGTH} characters.`;
    seen.add(key);
  }
  return null;
}

export function libraryQuery(params: LibraryFilters & { cursor?: string; group_by?: string; limit?: number }): string {
  const query = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) {
    if (value !== undefined && value !== null) query.set(key, String(value));
  }
  return query.toString();
}

export function libraryHref(item: Pick<LibraryItem, 'kind' | 'id'>): string {
  return `/library/${item.kind}/${encodeURIComponent(item.id)}`;
}

export function originLabel(origin: LibraryItem['origin']): string {
  return origin === 'user' ? 'User upload' : origin === 'agent' ? 'Agent output' : 'File';
}

export function formatLabel(format: string): string {
  const known: Record<string, string> = {
    rich: 'Rich document', markdown: 'Markdown', plain: 'Text', html: 'HTML',
    'application/pdf': 'PDF', 'text/markdown': 'Markdown', 'text/plain': 'Text',
    'application/json': 'JSON', 'application/vnd.cognis.recording+json': 'Recording',
    'application/vnd.cognis.rich+json': 'Rich document',
  };
  return known[format] ?? format.split('/').pop()?.toUpperCase() ?? format;
}


export type FileKind = 'rich' | 'markdown' | 'text' | 'pdf' | 'image' | 'spreadsheet' | 'json' | 'code'
  | 'html' | 'archive' | 'audio' | 'video' | 'presentation' | 'generic';

const extensionKinds: Record<string, FileKind> = {
  md: 'markdown', markdown: 'markdown', txt: 'text', log: 'text', pdf: 'pdf',
  png: 'image', jpg: 'image', jpeg: 'image', gif: 'image', webp: 'image', avif: 'image', svg: 'image', heic: 'image',
  csv: 'spreadsheet', tsv: 'spreadsheet', xls: 'spreadsheet', xlsx: 'spreadsheet', ods: 'spreadsheet',
  json: 'json', html: 'html', htm: 'html', ppt: 'presentation', pptx: 'presentation', odp: 'presentation',
  zip: 'archive', tar: 'archive', gz: 'archive', tgz: 'archive', '7z': 'archive', rar: 'archive',
  mp3: 'audio', wav: 'audio', m4a: 'audio', ogg: 'audio', flac: 'audio',
  mp4: 'video', mov: 'video', webm: 'video', mkv: 'video',
  py: 'code', ts: 'code', js: 'code', tsx: 'code', jsx: 'code', go: 'code', rs: 'code', java: 'code', sh: 'code',
  yaml: 'code', yml: 'code', toml: 'code', xml: 'code', css: 'code', sql: 'code', svelte: 'code',
};

/** One presentation kind per item, from the format (MIME or deliverable format) then the file extension. */
export function fileKind(item: Pick<LibraryItem, 'kind' | 'format' | 'title'>): FileKind {
  const format = item.format.toLowerCase();
  if (item.kind === 'deliverable') return format === 'rich' ? 'rich' : format === 'html' ? 'html' : format === 'markdown' ? 'markdown' : 'text';
  if (format.startsWith('image/')) return 'image';
  if (format.startsWith('audio/') || format === 'application/vnd.cognis.recording+json') return 'audio';
  if (format.startsWith('video/')) return 'video';
  if (format === 'application/pdf') return 'pdf';
  if (format === 'application/json') return 'json';
  if (format === 'text/csv' || format.includes('spreadsheet') || format.includes('ms-excel')) return 'spreadsheet';
  if (format === 'text/markdown') return 'markdown';
  if (format === 'text/html') return 'html';
  if (format.includes('zip') || format.includes('tar') || format.includes('gzip')) return 'archive';
  if (format.includes('presentation') || format.includes('powerpoint')) return 'presentation';
  const extension = item.title?.split('.').pop()?.toLowerCase() ?? '';
  if (extensionKinds[extension]) return extensionKinds[extension];
  return format.startsWith('text/') ? (format === 'text/plain' ? 'text' : 'code') : 'generic';
}

/**
 * How the reader opens a resource, decided by its content kind and nowhere else. Rich deliverables are small apps
 * and take the whole screen; prose reads in a modal of a comfortable width; everything else (media, files, code)
 * keeps a large modal that fits its content.
 */
export type ReaderPresentation = 'fullscreen' | 'reading' | 'content';
export function readerPresentation(item: Pick<LibraryItem, 'kind' | 'format' | 'title'>): ReaderPresentation {
  const kind = fileKind(item);
  if (item.kind === 'deliverable' && kind === 'rich') return 'fullscreen';
  return kind === 'markdown' || kind === 'text' || (item.kind === 'deliverable' && kind === 'html') ? 'reading' : 'content';
}

const thumbnailLimitBytes = 2 * 1024 * 1024;

/**
 * Raster files already stored are previewed from their own bytes through the same authorised route that
 * opens them; larger files and every other kind keep their type icon. The server renders no PDF or Rich
 * covers, and the browser never generates previews.
 */
export function thumbnailPath(item: Pick<LibraryItem, 'id' | 'kind' | 'format' | 'size_bytes'>): string | null {
  if (item.kind !== 'artifact' || !/^image\/(png|jpeg|webp|gif|avif)$/.test(item.format.toLowerCase())) return null;
  if (!item.size_bytes || item.size_bytes > thumbnailLimitBytes) return null;
  return `/api/v1/artifacts/${encodeURIComponent(item.id)}/bytes?mode=download`;
}

export function sharingLabel(item: Pick<LibraryItem, 'is_readonly' | 'owner_email' | 'sharing'>): string | null {
  if (item.is_readonly) return `Shared with you by ${item.owner_email ?? 'another person'}`;
  const labels: Record<LibrarySharing, string> = { project: 'project members', people: 'specific people', link: 'a link' };
  const kinds = (item.sharing ?? []).map((kind) => labels[kind]);
  return kinds.length ? `Shared with ${kinds.join(', ')}` : null;
}
