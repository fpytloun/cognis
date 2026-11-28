// Dev-only: with COGNIS_BUNDLE_ANALYSIS=<prefix>, every build writes each chunk's
// modules and rendered lengths to <prefix>.<output directory name>.json for
// scripts/analyze-bundle.mjs. Without the variable the plugin is not installed.
import { writeFileSync } from 'node:fs';
import { basename } from 'node:path';

export function bundleAnalysis() {
  const prefix = process.env.COGNIS_BUNDLE_ANALYSIS;
  if (!prefix) return [];
  return [{
    name: 'cognis-bundle-analysis',
    generateBundle(options, bundle) {
      const chunks = {};
      for (const output of Object.values(bundle)) {
        if (output.type !== 'chunk') continue;
        chunks[output.fileName] = Object.entries(output.modules).map(([id, info]) => ({
          id, length: info.renderedLength ?? 0,
          // Static importers explain why a module is on an eager path.
          importers: this.getModuleInfo(id)?.importers ?? [],
        }));
      }
      writeFileSync(`${prefix}.${basename(options.dir ?? 'out')}.json`, JSON.stringify(chunks));
    },
  }];
}
