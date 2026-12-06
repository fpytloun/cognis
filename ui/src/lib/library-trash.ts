/** Feedback after a delete: one toast with Undo, which restores the Trash entry. */
import { writable } from 'svelte/store';
import { api } from '$lib/api/client';
import { addToast } from '$lib/stores/toasts';
import type { RestoreResult, TrashResult } from '$lib/library';

/** Bumped whenever an entry enters or leaves Trash outside the Trash view, which reloads on it. */
export const trashChanges = writable(0);

export function restoreDeadline(iso: string): string {
  return new Date(iso).toLocaleString(undefined, { month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' });
}

export function announceTrashed(result: TrashResult, onRestored?: (restored: RestoreResult) => void): void {
  trashChanges.update((value) => value + 1);
  const name = result.entry.title || 'Item';
  addToast(`${name} is in Trash until ${restoreDeadline(result.entry.purge_after)}.`, 'success', 10_000, 'Moved to Trash', {
    label: 'Undo',
    run: () => {
      api.library.restore(result.entry.trash_id).then((restored) => {
        addToast(`${name} is back.`, 'success');
        trashChanges.update((value) => value + 1);
        onRestored?.(restored);
      }).catch((error: unknown) => {
        addToast(error instanceof Error ? error.message : 'Could not restore it. Try again from Trash.', 'error', 8_000, 'Undo failed');
      });
    }
  });
}
