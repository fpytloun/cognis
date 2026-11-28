/** Presentation of folded task runs in the Library tree; kept out of library.ts, which the chat path imports. */
import type { LibraryGroup } from '$lib/library';

/** A run's start as "27. 11. 08:00"; the year is added for an earlier year. */
export function runLabel(value: string, now = new Date()): string {
  const at = new Date(value);
  if (Number.isNaN(at.getTime())) return '';
  const clock = `${String(at.getHours()).padStart(2, '0')}:${String(at.getMinutes()).padStart(2, '0')}`;
  return `${at.getDate()}. ${at.getMonth() + 1}. ${at.getFullYear() === now.getFullYear() ? '' : `${at.getFullYear()} `}${clock}`;
}

const plural = (count: number, word: string) => `${count} ${word}${count === 1 ? '' : 's'}`;

/** Schedules and same-title groups with several runs fold them into one node. */
export const foldsRuns = (group: LibraryGroup): boolean => (group.kind === 'schedule' || group.kind === 'title') && (group.runs ?? 0) > 1;

export function groupLabel(group: LibraryGroup): string {
  if (foldsRuns(group)) return `${group.kind === 'schedule' ? '⟳ ' : ''}${group.label} · ${plural(group.runs ?? 0, 'run')} · ${plural(group.count, 'file')}`;
  return group.kind === 'schedule' || group.kind === 'title' ? `Task: ${group.label}` : group.label;
}
