import { gzipSync } from 'node:zlib';
import { readFile } from 'node:fs/promises';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const entryKey = 'src/standalone.ts';
// A regression alarm, not a target: about 10% above the size on 2026-11-27
// (195,124 B gzip). Raise with a one-line reason when growth is intended.
export const standaloneGzipBudgetBytes = 215 * 1024;

export async function checkStandaloneBuild({
  buildDir = path.resolve('standalone-build'),
  gzipBudgetBytes = standaloneGzipBudgetBytes,
} = {}) {
  const manifestPath = path.join(buildDir, '.vite', 'manifest.json');
  const manifest = JSON.parse(await readFile(manifestPath, 'utf8'));
  const entry = manifest[entryKey];
  if (!entry?.isEntry || typeof entry.file !== 'string') {
    throw new Error(`Standalone manifest is missing entry ${entryKey}`);
  }

  const initialFiles = new Set();
  function collectInitial(key) {
    const item = manifest[key];
    if (!item) throw new Error(`Standalone manifest references missing import ${key}`);
    initialFiles.add(item.file);
    for (const css of item.css ?? []) initialFiles.add(css);
    for (const asset of item.assets ?? []) {
      if (/\.(woff2?|ttf|otf)$/.test(asset)) initialFiles.add(asset);
    }
    for (const imported of item.imports ?? []) collectInitial(imported);
  }
  collectInitial(entryKey);

  let gzipBytes = 0;
  for (const relativePath of initialFiles) {
    const content = await readFile(path.join(buildDir, relativePath));
    gzipBytes += gzipSync(content, { level: 9 }).byteLength;
  }
  if (gzipBytes > gzipBudgetBytes) {
    throw new Error(
      `Standalone initial bundle is ${gzipBytes} gzip bytes; budget is ${gzipBudgetBytes} bytes`,
    );
  }
  return { fileCount: initialFiles.size, gzipBytes, gzipBudgetBytes };
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  const result = await checkStandaloneBuild();
  console.log(
    `Standalone initial bundle: ${result.gzipBytes} gzip bytes `
    + `(${result.fileCount} files, budget ${result.gzipBudgetBytes})`,
  );
}
