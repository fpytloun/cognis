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
  created_at: string;
  updated_at: string;
  size_bytes: number;
  status: string;
  origin: 'user' | 'agent' | 'other';
  is_readonly: boolean;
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
