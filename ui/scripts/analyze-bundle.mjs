#!/usr/bin/env node
// Dev-only bundle analysis: lists the source modules and packages that make up the
// chat critical path (the closure check-bundle-budget.mjs measures) or the standalone
// initial bundle (check-standalone-build.mjs). Builds with bundle-analysis-plugin.mjs,
// which records each chunk's modules, then splits every chunk's compressed size across
// its modules by rendered length. The split is an estimate; the budget checkers own the
// real totals. Run from ui/:
//
//   node scripts/analyze-bundle.mjs chat [--top 40] [--json out.json]
//   node scripts/analyze-bundle.mjs standalone [--top 40] [--json out.json]
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join, relative, resolve } from 'node:path';
import { brotliCompressSync, constants, gzipSync } from 'node:zlib';

const [target = 'chat', ...rest] = process.argv.slice(2);
const option = (name, fallback) => {
  const index = rest.indexOf(name);
  return index >= 0 ? rest[index + 1] : fallback;
};
const top = Number(option('--top', '40'));
const jsonOut = option('--json', '');
if (!['chat', 'standalone'].includes(target)) throw new Error(`Unknown target ${target}`);

const root = process.cwd();
const scratch = mkdtempSync(join(tmpdir(), 'cognis-bundle-analysis-'));
process.env.COGNIS_BUNDLE_ANALYSIS = join(scratch, 'modules');
// Vite reads the environment when the config loads, so import it afterwards.
const { build } = await import('vite');
const recorded = (outputName) => {
  const chunks = JSON.parse(readFileSync(`${process.env.COGNIS_BUNDLE_ANALYSIS}.${outputName}.json`, 'utf8'));
  rmSync(scratch, { recursive: true, force: true });
  return new Map(Object.entries(chunks));
};
let chunkModules;

const NODE_PREFIX = '.svelte-kit/generated/client-optimized/nodes/';
const CRITICAL_ROUTE_COMPONENTS = [
  'src/routes/+layout.svelte',
  'src/routes/(app)/+layout.svelte',
  'src/routes/(app)/chat/[conversationId]/+page.svelte',
];

let outDir;
let manifestData;
let roots;
let compress;
if (target === 'chat') {
  await build({ configFile: resolve('vite.config.ts'), logLevel: 'warn' });
  outDir = '.svelte-kit/output/client';
  chunkModules = recorded('client');
  manifestData = JSON.parse(readFileSync(join(outDir, '.vite/manifest.json'), 'utf8'));
  roots = Object.keys(manifestData).filter((key) => manifestData[key].isEntry && !key.startsWith(NODE_PREFIX));
  for (const component of CRITICAL_ROUTE_COMPONENTS) {
    roots.push(Object.keys(manifestData).find((key) => key.startsWith(NODE_PREFIX)
      && readFileSync(key, 'utf8').includes(`/${component}"`)));
  }
  compress = (bytes) => brotliCompressSync(bytes, { params: { [constants.BROTLI_PARAM_QUALITY]: 11 } }).length;
} else {
  await build({ configFile: resolve('vite.standalone.config.ts'), logLevel: 'warn' });
  outDir = 'standalone-build';
  chunkModules = recorded('standalone-build');
  manifestData = JSON.parse(readFileSync(join(outDir, '.vite/manifest.json'), 'utf8'));
  roots = ['src/standalone.ts'];
  compress = (bytes) => gzipSync(bytes, { level: 9 }).length;
}

const files = new Set();
const visit = (key) => {
  const chunk = manifestData[key];
  if (!chunk || files.has(chunk.file)) return;
  files.add(chunk.file);
  // The same assets the budget checkers count beside the scripts.
  for (const css of chunk.css ?? []) files.add(css);
  if (target === 'standalone') {
    for (const asset of chunk.assets ?? []) if (/\.(woff2?|ttf|otf)$/.test(asset)) files.add(asset);
  }
  for (const child of chunk.imports ?? []) visit(child);
};
roots.forEach(visit);

const modules = new Map();
const importers = new Map();
let total = 0;
for (const file of files) {
  const size = compress(readFileSync(join(outDir, file)));
  total += size;
  const entries = chunkModules.get(file) ?? [];
  const rendered = entries.reduce((sum, item) => sum + item.length, 0);
  for (const item of entries) {
    const share = rendered ? (size * item.length) / rendered : 0;
    modules.set(item.id, (modules.get(item.id) ?? 0) + share);
    importers.set(item.id, item.importers ?? []);
  }
  if (!entries.length) modules.set(`(chunk ${file})`, size);
}

const label = (id) => {
  const clean = id.replace(/\?.*$/, '').replace(/^\0/, '');
  const nm = clean.lastIndexOf('node_modules/');
  if (nm >= 0) return clean.slice(nm);
  return clean.startsWith('/') ? relative(root, clean) : clean;
};
const packageOf = (id) => {
  const match = label(id).match(/^node_modules\/((?:@[^/]+\/)?[^/]+)/);
  return match ? match[1] : label(id).split('/').slice(0, 4).join('/');
};
const grouped = (key) => [...[...modules].reduce((map, [id, size]) => map.set(key(id), (map.get(key(id)) ?? 0) + size), new Map())]
  .sort((a, b) => b[1] - a[1]);
const kb = (bytes) => `${(bytes / 1024).toFixed(1)} KB`;
const unit = target === 'chat' ? 'brotli' : 'gzip';

const byKind = [...modules].reduce((map, [id, size]) => {
  const kind = id.startsWith('(chunk ') ? id.replace(/^.*\.(\w+)\)$/, '$1') : 'js';
  return map.set(kind, (map.get(kind) ?? 0) + size);
}, new Map());
console.log(`${target}: ${files.size} initial files, ${total} B ${unit} (${kb(total)}); `
  + [...byKind].map(([kind, size]) => `${kind} ${Math.round(size)} B`).join(', '));
console.log(`\nTop modules (${unit}, estimated):`);
for (const [id, size] of grouped(label).slice(0, top)) console.log(`${kb(size).padStart(9)}  ${id}`);
console.log(`\nTop packages and source directories (${unit}, estimated):`);
for (const [id, size] of grouped(packageOf).slice(0, top)) console.log(`${kb(size).padStart(9)}  ${id}`);
if (jsonOut) {
  const importedBy = Object.fromEntries([...importers].map(([id, list]) => [label(id), list.map(label)]));
  writeFileSync(jsonOut, JSON.stringify({ target, total, files: [...files], modules: grouped(label), importedBy }, null, 2));
}
