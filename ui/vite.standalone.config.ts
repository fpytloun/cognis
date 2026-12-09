import { fileURLToPath, URL } from 'node:url';
import { svelte } from '@sveltejs/vite-plugin-svelte';
import { defineConfig, type Plugin } from 'vite';
import { standaloneDependencyViolation } from './src/standalone-build-policy';
import { bundleAnalysis } from './scripts/bundle-analysis-plugin.mjs';

const standaloneBase = '/api/v1/deliverables/standalone-assets/';

function enforceStandaloneDependencyBoundary(): Plugin {
  return {
    name: 'cognis-standalone-dependency-boundary',
    generateBundle(_options, bundle) {
      const eagerChunks = new Set<string>();
      const collectEagerChunks = (fileName: string): void => {
        if (eagerChunks.has(fileName)) return;
        const output = bundle[fileName];
        if (!output || output.type !== 'chunk') return;
        eagerChunks.add(fileName);
        for (const imported of output.imports) collectEagerChunks(imported);
      };
      for (const output of Object.values(bundle)) {
        if (output.type === 'chunk' && output.isEntry) collectEagerChunks(output.fileName);
      }
      for (const output of Object.values(bundle)) {
        if (output.type !== 'chunk') continue;
        const moduleIds = Object.keys(output.modules);
        const violation = standaloneDependencyViolation(moduleIds, {
          allowLazyHeavy: !eagerChunks.has(output.fileName),
        });
        if (violation) this.error(`Standalone bundle ${violation}`);
      }
    },
  };
}

/** `offline`: single-file publications; `live`: live apps, which keep the map and calendar. */
function excludePrivateFavoriteControls(mode: string): Plugin {
  const offline = mode === 'offline' || mode === 'live';
  return {
    name: 'cognis-standalone-private-favorites',
    enforce: 'pre',
    resolveId(source) {
      if (source.endsWith('/DocumentFavoriteButton.svelte')) {
        return fileURLToPath(new URL('./src/lib/components/DocumentFavoriteButtonDisabled.svelte', import.meta.url));
      }
      if (offline && /\/(?:PublicFeedbackHost|FeedbackHost)\.svelte$/.test(source)) {
        return fileURLToPath(new URL('./src/lib/components/feedback/FeedbackDisabled.svelte', import.meta.url));
      }
      // Offline publications show custom blocks' fallbacks and never carry the frame, bridge or libraries.
      if (offline && source.endsWith('/blocks/CustomView.svelte')) {
        return fileURLToPath(new URL('./src/lib/components/rich/blocks/CustomFallback.svelte', import.meta.url));
      }
      // Offline publications have no map rows or tiles: the map shows its fallback, without Leaflet.
      if (mode === 'offline' && source.endsWith('/map/MapBlock.svelte')) {
        return fileURLToPath(new URL('./src/lib/components/rich/map/MapOffline.svelte', import.meta.url));
      }
      if (mode === 'offline' && source.endsWith('/calendar/CalendarBlock.svelte')) {
        return fileURLToPath(new URL('./src/lib/components/rich/calendar/CalendarOffline.svelte', import.meta.url));
      }
      // Hosted pages load research, decision and agenda renderers as their own chunks; the
      // page shell preloads the ones a document uses.
      if (!offline && /(?:^|\/)specialized-blocks$/.test(source)) {
        return fileURLToPath(new URL('./src/lib/components/rich/specialized-blocks-lazy.ts', import.meta.url));
      }
    },
  };
}

// `offline` (single-file publications) and `live` (live apps) build one self-contained script.
const singleFile = (mode: string) => mode === 'offline' || mode === 'live';

export default defineConfig(({ mode }) => ({
  base: singleFile(mode) ? './' : standaloneBase,
  // Offline publications deliberately include lazy renderers (Mermaid,
  // charts, markdown) in one script; the hosted entry retains its budget.
  plugins: singleFile(mode)
    ? [excludePrivateFavoriteControls(mode), svelte()]
    : [excludePrivateFavoriteControls(mode), svelte(), enforceStandaloneDependencyBoundary(), ...bundleAnalysis()],
  resolve: {
    alias: {
      '$app/paths': fileURLToPath(new URL('./src/standalone-paths.ts', import.meta.url)),
      '$lib/config': fileURLToPath(new URL('./src/standalone-config.ts', import.meta.url)),
      $lib: fileURLToPath(new URL('./src/lib', import.meta.url)),
    },
  },
  build: {
    assetsDir: 'assets',
    chunkSizeWarningLimit: 250,
    emptyOutDir: true,
    manifest: true,
    modulePreload: { polyfill: false },
    outDir: singleFile(mode) ? `standalone-build/${mode}` : 'standalone-build',
    assetsInlineLimit: singleFile(mode) ? Number.MAX_SAFE_INTEGER : 4096,
    cssCodeSplit: !singleFile(mode),
    rollupOptions: {
      input: fileURLToPath(new URL('./src/standalone.ts', import.meta.url)),
      output: {
        ...(singleFile(mode) ? { format: 'iife' as const, inlineDynamicImports: true } : {}),
        assetFileNames: 'assets/[name]-[hash][extname]',
        chunkFileNames: 'assets/[name]-[hash].js',
        entryFileNames: 'assets/[name]-[hash].js',
      },
    },
    sourcemap: false,
  },
}));
