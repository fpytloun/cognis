import type { ComponentType } from 'svelte';
import type { TableRowAction } from './actions';

type IconModule = Promise<{ default: ComponentType | undefined }>;

// Icons load on demand so they stay out of the chat critical bundle.
const ICONS: Record<NonNullable<TableRowAction['icon']>, () => IconModule> = {
  archive: () => import('lucide-svelte/icons/archive'),
  check: () => import('lucide-svelte/icons/check'),
  copy: () => import('lucide-svelte/icons/copy'),
  pencil: () => import('lucide-svelte/icons/pencil'),
  play: () => import('lucide-svelte/icons/play'),
  plus: () => import('lucide-svelte/icons/plus'),
  trash: () => import('lucide-svelte/icons/trash-2'),
};

/** The declared action button icon, or none so the control picks its default. */
export function actionIcon(name: TableRowAction['icon']): IconModule {
  return name && Object.hasOwn(ICONS, name) ? ICONS[name]() : Promise.resolve({ default: undefined });
}
