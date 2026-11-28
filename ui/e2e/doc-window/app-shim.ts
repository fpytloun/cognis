// Stand-ins for SvelteKit's $app/* and $env/* modules in this compiled fixture (no router, no server).
export const browser = true;
export const dev = false;
export const building = false;
export const version = 'browser-fixture';
export const env = {};
export const base = '';
export const assets = '';
export async function goto(): Promise<void> {}
export function beforeNavigate(): void {}
export function afterNavigate(): void {}
export function onNavigate(): void {}
export async function invalidate(): Promise<void> {}
export async function invalidateAll(): Promise<void> {}
