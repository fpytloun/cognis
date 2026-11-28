/** Short, user-facing reason for a failed side-thread request, from the backend's error code. */
export function sideThreadErrorMessage(cause: unknown, fallback: string): string {
  // Structural check: importing ChatV2ApiError would pull the SPA auth store into standalone bundles.
  const { name, code, status } = (cause ?? {}) as { name?: string; code?: string; status?: number };
  if (name !== 'ChatV2ApiError') return fallback;
  if (code === 'side_thread_limit' || status === 429) return 'Too many side threads are running. Wait for one to finish.';
  if (code === 'side_thread_busy') return 'This thread is still answering.';
  if (code === 'side_thread_stale') return 'The conversation moved on, so this thread can no longer be continued.';
  if (status === 409) return 'Follow-ups are not available for this thread.';
  if (status === 403 || status === 404) return 'Side threads are not available in this conversation.';
  return fallback;
}
