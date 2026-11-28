import { api } from '$lib/api/client';
import { documentCoordination } from '$lib/document-coordination';

/**
 * Signed artifact URLs shared by everything in the window that displays a file.
 *
 * A signed URL embeds its expiry, so signing again mints a new URL and the
 * browser downloads the file again. Every remount of a chat, dashboard card or
 * Work grid used to do exactly that. One URL is reused while more than half of
 * its lifetime is left, so the browser keeps serving the image it already has.
 *
 * A signed URL is a bearer credential minted for the signed-in account, so
 * entries belong to the document's verified owner: another account never sees
 * them, and an account change drops all of them, including pending signings.
 */
type Mode = 'download' | 'view';

interface Entry {
  url: Promise<string>;
  /** Epoch ms after which the URL is signed again. */
  renewAt: number;
}

const MAX_ENTRIES = 512;
const entries = new Map<string, Entry>();
let stopInvalidation: (() => void) | null = null;

function lifetimeMs(ttlSeconds: number, expiresAt: string | null | undefined, signedAt: number): number {
  const requested = ttlSeconds * 1000;
  const expiry = expiresAt ? Date.parse(expiresAt) : Number.NaN;
  // The server shortens the TTL for artifacts that expire sooner.
  return Number.isFinite(expiry) ? Math.min(requested, Math.max(0, expiry - signedAt)) : requested;
}

function abortable(url: Promise<string>, signal?: AbortSignal): Promise<string> {
  if (!signal) return url;
  if (signal.aborted) return Promise.reject(signal.reason);
  return new Promise((resolve, reject) => {
    const onAbort = () => reject(signal.reason);
    signal.addEventListener('abort', onAbort, { once: true });
    url.then(resolve, reject).finally(() => signal.removeEventListener('abort', onAbort));
  });
}

/** A signed URL for an artifact, shared across callers while it is fresh. */
export function signedArtifactUrl(
  artifactId: string,
  ttlSeconds: number,
  mode: Mode,
  signal?: AbortSignal,
): Promise<string> {
  const coordination = documentCoordination();
  const owner = coordination.owner;
  if (!owner) return api.artifacts.signedUrl(artifactId, ttlSeconds, mode, signal).then((result) => result.url);
  stopInvalidation ??= coordination.onInvalidated(() => entries.clear());
  // Another tab can sign out before this one hears about it; like a fresh
  // signing, a shared URL is handed out only while the account epoch holds.
  const lease = coordination.capture();
  const granted = (url: Promise<string>) => abortable(
    url.then(async (value) => {
      await lease.validate();
      return value;
    }),
    signal,
  );
  const key = `${owner}\u0000${lease.epoch}\u0000${artifactId}\u0000${mode}\u0000${ttlSeconds}`;
  const now = Date.now();
  const cached = entries.get(key);
  if (cached && cached.renewAt > now) {
    entries.delete(key);
    entries.set(key, cached);
    return granted(cached.url);
  }
  // One caller's abort must not cancel the signing that others share.
  const entry: Entry = { url: Promise.resolve(''), renewAt: Number.POSITIVE_INFINITY };
  entry.url = api.artifacts.signedUrl(artifactId, ttlSeconds, mode).then(
    (result) => {
      entry.renewAt = now + lifetimeMs(ttlSeconds, result.expires_at, now) / 2;
      return result.url;
    },
    (error: unknown) => {
      if (entries.get(key) === entry) entries.delete(key);
      throw error;
    },
  );
  entries.delete(key);
  entries.set(key, entry);
  while (entries.size > MAX_ENTRIES) entries.delete(entries.keys().next().value as string);
  return granted(entry.url);
}

export function resetSignedArtifactUrlsForTest(): void {
  entries.clear();
  stopInvalidation?.();
  stopInvalidation = null;
}
