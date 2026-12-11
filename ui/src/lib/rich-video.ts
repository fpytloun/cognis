/**
 * Video sources of the Rich `video` block: YouTube and Vimeo IDs and URLs.
 *
 * Mirrors packages/common/src/cognis/rendering/rich_video.py; both read
 * tests/fixtures/rich_video_sources.json, so the viewer embeds exactly what
 * validation accepted and exports link to.
 */
export interface VideoSource {
  provider: 'youtube' | 'vimeo';
  id: string;
  hash: string | null;
  start: number | null;
}

export const VIDEO_START_MAX_SECONDS = 86_400;
const SOURCE_MAX_LENGTH = 2048;
const YOUTUBE_ID = /^[A-Za-z0-9_-]{11}$/;
const YOUTUBE_HOSTS = new Set([
  'youtube.com', 'www.youtube.com', 'm.youtube.com', 'music.youtube.com',
  'youtube-nocookie.com', 'www.youtube-nocookie.com',
]);
const YOUTUBE_PATH = /^\/(?:embed|shorts|live|v)\/([A-Za-z0-9_-]{11})\/?$/;
const VIMEO_HOSTS = new Set(['vimeo.com', 'www.vimeo.com']);
const VIMEO_PATH = /^\/([1-9][0-9]{0,11})(?:\/([0-9a-f]{6,20}))?\/?$/;
const PLAYER_VIMEO_PATH = /^\/video\/([1-9][0-9]{0,11})\/?$/;
const VIMEO_HASH = /^[0-9a-f]{6,20}$/;
const URL_PARTS = /^(https?):\/\/([^/?#]*)([^?#]*)(?:\?([^#]*))?(?:#([\s\S]*))?$/i;
const START = /^(?:([0-9]{1,5})h)?(?:([0-9]{1,5})m)?(?:([0-9]{1,5})s?)?$/;
// The ASCII whitespace Python's str.strip(" \t\n\r\f\v") removes.
const EDGE_SPACE = /^[ \t\n\r\f\v]+|[ \t\n\r\f\v]+$/g;

function startSeconds(value: string | undefined): number | null {
  if (!value) return null;
  const match = START.exec(value);
  if (!match || !match.slice(1).some(Boolean)) return null;
  const [hours, minutes, seconds] = match.slice(1).map((part) => Number(part ?? 0));
  const total = hours * 3600 + minutes * 60 + seconds;
  return total > 0 && total <= VIDEO_START_MAX_SECONDS ? total : null;
}

/** The video an authored ID or URL names, or null when it names none. */
export function parseVideoSource(value: unknown): VideoSource | null {
  if (typeof value !== 'string') return null;
  const text = value.replace(EDGE_SPACE, '');
  if (!text || text.length > SOURCE_MAX_LENGTH) return null;
  if (YOUTUBE_ID.test(text)) return { provider: 'youtube', id: text, hash: null, start: null };
  const parts = URL_PARTS.exec(text);
  if (!parts || /[^\x21-\x7e]|[\\%@:]/.test(text.slice(parts[1].length + 3))) return null;
  const host = parts[2].toLowerCase();
  const path = parts[3];
  const fragment = parts[5] ?? '';
  const query = new Map<string, string>();
  for (const pair of (parts[4] ?? '').split('&')) {
    const at = pair.indexOf('=');
    const name = at < 0 ? pair : pair.slice(0, at);
    const item = at < 0 ? '' : pair.slice(at + 1);
    if (item && !query.has(name)) query.set(name, item);
  }
  if (YOUTUBE_HOSTS.has(host) || host === 'youtu.be') {
    const start = startSeconds(query.get('t') || query.get('start'));
    const id = host === 'youtu.be' ? path.replace(/^\//, '').replace(/\/$/, '')
      : path === '/watch' || path === '/watch/' ? query.get('v')
        : YOUTUBE_PATH.exec(path)?.[1];
    return id && YOUTUBE_ID.test(id) ? { provider: 'youtube', id, hash: null, start } : null;
  }
  const start = fragment.startsWith('t=') ? startSeconds(fragment.slice(2)) : null;
  const vimeo = VIMEO_HOSTS.has(host) ? VIMEO_PATH.exec(path) : null;
  if (vimeo) return { provider: 'vimeo', id: vimeo[1], hash: vimeo[2] ?? null, start };
  const player = host === 'player.vimeo.com' ? PLAYER_VIMEO_PATH.exec(path) : null;
  if (player) {
    const hash = query.get('h') ?? null;
    if (hash !== null && !VIMEO_HASH.test(hash)) return null;
    return { provider: 'vimeo', id: player[1], hash, start };
  }
  return null;
}

/** Privacy-enhanced player URL (youtube-nocookie, Vimeo with dnt). */
export function videoEmbedUrl(source: VideoSource, start: number | null = null): string {
  const at = start ?? source.start;
  if (source.provider === 'youtube') {
    return `https://www.youtube-nocookie.com/embed/${source.id}?rel=0${at ? `&start=${at}` : ''}`;
  }
  return `https://player.vimeo.com/video/${source.id}?dnt=1${source.hash ? `&h=${source.hash}` : ''}${at ? `#t=${at}s` : ''}`;
}

/** The video's page on its provider. */
export function videoWatchUrl(source: VideoSource, start: number | null = null): string {
  const at = start ?? source.start;
  if (source.provider === 'youtube') return `https://www.youtube.com/watch?v=${source.id}${at ? `&t=${at}s` : ''}`;
  return `https://vimeo.com/${source.hash ? `${source.id}/${source.hash}` : source.id}${at ? `#t=${at}s` : ''}`;
}

export function videoProviderLabel(source: VideoSource): string {
  return source.provider === 'youtube' ? 'YouTube' : 'Vimeo';
}

export function videoLinkLabel(source: VideoSource, language: string | undefined): string {
  return language === 'cs' ? `Přehrát na ${videoProviderLabel(source)}` : `Watch on ${videoProviderLabel(source)}`;
}

export function videoEmptyNote(language: string | undefined): string {
  return language === 'cs' ? 'Žádné video.' : 'No video.';
}
