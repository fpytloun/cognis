#!/usr/bin/env node
// Write a .br sidecar next to each compressible build output so the Python SPA
// middleware (cognis/ui_assets.py) serves Brotli without runtime CPU cost.
// Clients without Brotli get gzip compressed while streaming, so no .gz copy
// ships in the wheel.
import { readdir, readFile, stat, writeFile } from 'node:fs/promises';
import { join } from 'node:path';
import { brotliCompress, constants } from 'node:zlib';
import { promisify } from 'node:util';

const brotli = promisify(brotliCompress);

const COMPRESSIBLE = /\.(?:js|mjs|css|html|json|svg|webmanifest|txt|map|xml|bcmap|wasm)$/i;
const MIN_BYTES = 1024;

async function* walk(dir) {
  for (const entry of await readdir(dir, { withFileTypes: true })) {
    const path = join(dir, entry.name);
    if (entry.isDirectory()) yield* walk(path);
    else if (entry.isFile()) yield path;
  }
}

async function compressFile(path) {
  const source = await readFile(path);
  if (source.length < MIN_BYTES) return [0, 0];
  const br = await brotli(source, {
    params: {
      [constants.BROTLI_PARAM_QUALITY]: 11,
      [constants.BROTLI_PARAM_SIZE_HINT]: source.length
    }
  });
  if (br.length >= source.length * 0.95) return [source.length, source.length, 0];
  await writeFile(`${path}.br`, br);
  return [source.length, br.length, 1];
}

async function main() {
  const root = process.argv[2] ?? 'build';
  try {
    await stat(root);
  } catch {
    console.error(`precompress: ${root} does not exist`);
    process.exit(1);
  }
  const files = [];
  for await (const path of walk(root)) {
    if (COMPRESSIBLE.test(path)) files.push(path);
  }
  let rawBytes = 0;
  let brBytes = 0;
  let sidecars = 0;
  const concurrency = 8;
  for (let i = 0; i < files.length; i += concurrency) {
    const results = await Promise.all(files.slice(i, i + concurrency).map(compressFile));
    for (const [raw, br, written] of results) {
      rawBytes += raw;
      brBytes += br;
      sidecars += written ?? 0;
    }
  }
  const mb = (value) => (value / 1024 / 1024).toFixed(2);
  console.log(`precompress: ${sidecars} sidecars for ${files.length} files in ${root} (${mb(rawBytes)} MB -> ${mb(brBytes)} MB brotli)`);
}

await main();
