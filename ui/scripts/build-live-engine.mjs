// Engine files a live app embeds (cognis/rendering/offline_deliverables.py), gzip-compressed
// into standalone-build/live/engine. DuckDB-WASM 1.32.0 is DuckDB v1.4.3, the version the
// server evaluates with (pyproject.toml); its ICU and JSON extensions are separate modules,
// downloaded once from the DuckDB extension repository and pinned by hash.
import { createHash } from 'node:crypto';
import { mkdir, readFile, writeFile } from 'node:fs/promises';
import path from 'node:path';
import { gzipSync } from 'node:zlib';

const ENGINE_PACKAGE = '1.32.0';
const EXTENSIONS = {
  icu: 'c152a87bf98d792ad64ef0b7bf2df89ab06ace37f49edd00b378da6163e8b38c',
  json: 'b997276c8e15cc3ebdeda340d73d15dc1c4f4755ad281280451cb0a2f79302e9',
};
const EXTENSION_URL = 'https://extensions.duckdb.org/v1.4.3/wasm_eh';

const dist = path.resolve('node_modules/@duckdb/duckdb-wasm/dist');
const { version } = JSON.parse(await readFile(path.resolve('node_modules/@duckdb/duckdb-wasm/package.json'), 'utf8'));
if (version !== ENGINE_PACKAGE) throw new Error(`Live apps pin @duckdb/duckdb-wasm ${ENGINE_PACKAGE}, found ${version}`);
const cache = path.resolve('node_modules/.cache/cognis-live-engine');
const target = path.resolve('standalone-build/live/engine');
await mkdir(cache, { recursive: true });
await mkdir(target, { recursive: true });

async function extension(name, sha256) {
  const file = path.join(cache, `${name}-${sha256}.wasm`);
  let bytes = await readFile(file).catch(() => null);
  if (!bytes) {
    const response = await fetch(`${EXTENSION_URL}/${name}.duckdb_extension.wasm`);
    if (!response.ok) throw new Error(`DuckDB ${name} extension download failed: HTTP ${response.status}`);
    bytes = Buffer.from(await response.arrayBuffer());
  }
  const actual = createHash('sha256').update(bytes).digest('hex');
  if (actual !== sha256) throw new Error(`DuckDB ${name} extension has sha256 ${actual}, expected ${sha256}`);
  await writeFile(file, bytes);
  return bytes;
}

const files = {
  'engine.wasm.gz': await readFile(path.join(dist, 'duckdb-eh.wasm')),
  'worker.js.gz': await readFile(path.join(dist, 'duckdb-browser-eh.worker.js')),
  'icu.wasm.gz': await extension('icu', EXTENSIONS.icu),
  'json.wasm.gz': await extension('json', EXTENSIONS.json),
};
let total = 0;
for (const [name, bytes] of Object.entries(files)) {
  const compressed = gzipSync(bytes, { level: 9 });
  total += compressed.byteLength;
  await writeFile(path.join(target, name), compressed);
}
console.log(`Live app engine: ${total} bytes compressed`);
