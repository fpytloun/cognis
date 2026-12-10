// Resolved through the `$docs-media` alias (svelte.config.js) when the build
// bundles docs media. Keys are repository-relative after stripping `../`.
export const docsMediaUrls: Record<string, string> | null = import.meta.glob(
  '../../../../docs/assets/**/*.{svg,png,jpg,jpeg,webp,gif}',
  { query: '?url', import: 'default', eager: true }
) as Record<string, string>;
