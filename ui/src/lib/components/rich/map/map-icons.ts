import type { ComponentType } from 'svelte';
import type { MapIcon } from './map';

type IconModule = Promise<{ default: ComponentType }>;

// Kind icons load on demand, only those a document declares.
const ICONS: Record<MapIcon, () => IconModule> = {
  'map-pin': () => import('lucide-svelte/icons/map-pin'),
  house: () => import('lucide-svelte/icons/house'),
  baby: () => import('lucide-svelte/icons/baby'),
  heart: () => import('lucide-svelte/icons/heart'),
  cross: () => import('lucide-svelte/icons/cross'),
  church: () => import('lucide-svelte/icons/church'),
  star: () => import('lucide-svelte/icons/star'),
  flag: () => import('lucide-svelte/icons/flag'),
  camera: () => import('lucide-svelte/icons/camera'),
  building: () => import('lucide-svelte/icons/building'),
  tent: () => import('lucide-svelte/icons/tent'),
  plane: () => import('lucide-svelte/icons/plane'),
  car: () => import('lucide-svelte/icons/car'),
  briefcase: () => import('lucide-svelte/icons/briefcase'),
  'graduation-cap': () => import('lucide-svelte/icons/graduation-cap'),
};

/** The icon components of the given names (unknown names are skipped). */
export async function loadMapIcons(names: string[]): Promise<Record<string, ComponentType>> {
  const known = [...new Set(names)].filter((name): name is MapIcon => Object.hasOwn(ICONS, name));
  const modules = await Promise.all(known.map(name => ICONS[name]()));
  return Object.fromEntries(known.map((name, index) => [name, modules[index].default]));
}
