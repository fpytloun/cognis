import type { TimelineScope, WorkstreamRef } from '$lib/chat-v2/types';

/**
 * Which conversations and sessions each Work scope's graph contains, as last
 * read. The server publishes live Work changes for the changed conversation
 * only; this lets every open scope whose graph contains it (a parent tree, a
 * focused session) refresh too. A new member also changes metadata rows, which
 * invalidates every scope, so the graph read after that records it.
 *
 * A change can arrive while the read that reveals the dependency is still in
 * flight. Scoped signal revisions are kept so that such a read, once it
 * arrives older than a member's signal, is reported as already superseded.
 */
const MAX_SCOPES = 64;
const MAX_SIGNALS = 256;
const members = new Map<string, { keys: Set<string>; revision: number }>();
const signals = new Map<string, number>();
let onMissedSignal: ((scopeKey: string, workRevision: number) => void) | null = null;

/** Registered by the Work invalidation owner. */
export function handleMissedWorkSignals(handler: (scopeKey: string, workRevision: number) => void): void {
  onMissedSignal = handler;
}

export function latestWorkSignal(scopeKey: string): number | undefined {
  return signals.get(scopeKey);
}

/** Record a scoped signal revision; false when it is not newer than the last. */
export function noteWorkSignal(scopeKey: string, workRevision: number): boolean {
  if ((signals.get(scopeKey) ?? -1) >= workRevision) return false;
  signals.delete(scopeKey);
  signals.set(scopeKey, workRevision);
  while (signals.size > MAX_SIGNALS) {
    const oldest = signals.keys().next().value;
    if (typeof oldest !== 'string') break;
    signals.delete(oldest);
  }
  return true;
}

export function recordWorkMembership(
  scope: TimelineScope,
  response: {
    workstreams?: readonly WorkstreamRef[] | null;
    work_revision?: number | null;
  },
  options: { partial?: boolean } = {},
): void {
  const previous = members.get(scope.key);
  const revision = typeof response.work_revision === 'number' ? response.work_revision : -1;
  // A filtered Work page lists a subset of the graph and a late response an
  // older one; both only add to what a newer full read recorded.
  const merge = options.partial || (previous !== undefined && revision < previous.revision);
  const keys = new Set<string>(merge ? previous?.keys : undefined);
  if (scope.conversation_id) keys.add(`conversation:${scope.conversation_id}`);
  if (scope.session_id) keys.add(`session:${scope.session_id}`);
  for (const node of response.workstreams ?? []) {
    if (node.conversation_id) keys.add(`conversation:${node.conversation_id}`);
    keys.add(`session:${node.session_id}`);
    for (const sessionId of node.backing_session_ids ?? []) keys.add(`session:${sessionId}`);
  }
  keys.delete(scope.key);
  members.delete(scope.key);
  members.set(scope.key, { keys, revision: Math.max(revision, previous?.revision ?? -1) });
  while (members.size > MAX_SCOPES) {
    const oldest = members.keys().next().value;
    if (typeof oldest !== 'string') break;
    members.delete(oldest);
  }
  if (revision < 0) return;
  const missed = Math.max(-1, ...[...keys].map((key) => signals.get(key) ?? -1));
  if (missed > revision) onMissedSignal?.(scope.key, missed);
}

/** Scope keys, other than the changed one, whose graph contains it. */
export function scopesContainingWork(changedScopeKey: string): string[] {
  return [...members].filter(([, entry]) => entry.keys.has(changedScopeKey)).map(([key]) => key);
}

export function clearWorkMembership(): void {
  members.clear();
  signals.clear();
}
