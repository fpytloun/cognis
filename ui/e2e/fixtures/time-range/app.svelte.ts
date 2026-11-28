// Component-only HTML has no SvelteKit router. Consumers read and write the URL through this page.
export const page = $state({ url: new URL(location.href), params: {}, data: {} });
export async function goto(url: string | URL): Promise<void> {
  page.url = new URL(url, location.href);
}
export function beforeNavigate(): void {}
export function afterNavigate(): void {}
