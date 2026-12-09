import { signedArtifactUrl } from '$lib/attachments/signed-urls';
import { auth } from '$lib/stores/auth';

const SIGNED_URL_TTL_SECONDS = 3600;

/** Settles once sign-in has been decided: with the reader, or rejected without one. */
function signedInReader(signal: AbortSignal): Promise<void> {
  return new Promise((resolve, reject) => {
    let stop: (() => void) | undefined;
    let settled = false;
    const settle = (error?: unknown) => {
      if (settled) return;
      settled = true;
      stop?.();
      signal.removeEventListener('abort', onAbort);
      if (error === undefined) resolve();
      else reject(error);
    };
    const onAbort = () => settle(signal.reason);
    if (signal.aborted) return settle(signal.reason);
    signal.addEventListener('abort', onAbort, { once: true });
    stop = auth.subscribe((state) => {
      if (!state.initialized) return;
      settle(state.user ? undefined : new Error('Not signed in'));
    });
    if (settled) stop();
  });
}

/** The app's resolver for Markdown images named by file ID: the reader's own signed URL. */
export async function signedContentImageUrl(id: string, signal: AbortSignal): Promise<string> {
  await signedInReader(signal);
  return signedArtifactUrl(id, SIGNED_URL_TTL_SECONDS, 'download', signal);
}
