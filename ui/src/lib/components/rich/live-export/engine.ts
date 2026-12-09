/**
 * DuckDB-WASM for a live export: engine, worker, extensions and catalog are embedded in the
 * page (gzip, base64) and never fetched, so the file works offline and from file://.
 */
import { AsyncDuckDB, VoidLogger } from '@duckdb/duckdb-wasm';
import type { Table } from 'apache-arrow';
import type { LiveQueryEngine } from './evaluate';

/** Element IDs of the embedded binaries (`cognis/rendering/offline_deliverables.py`). */
export const LIVE_ASSETS = {
  engine: 'cognis-live-engine',
  worker: 'cognis-live-worker',
  icu: 'cognis-live-icu',
  json: 'cognis-live-json',
  catalog: 'cognis-live-catalog',
} as const;

// A name the worker serves from memory; it is never requested.
const ENGINE_URL = 'https://engine.cognis.invalid/duckdb-eh.wasm';

async function embedded(id: string): Promise<Uint8Array> {
  const text = document.getElementById(id)?.textContent ?? '';
  const raw = atob(text.trim());
  const bytes = new Uint8Array(raw.length);
  for (let index = 0; index < raw.length; index++) bytes[index] = raw.charCodeAt(index);
  const stream = new Blob([bytes]).stream().pipeThrough(new DecompressionStream('gzip'));
  return new Uint8Array(await new Response(stream).arrayBuffer());
}

/**
 * Runs in the worker before the engine. A file:// page has an opaque origin, so the worker
 * cannot fetch the page's blob URLs: the page posts the binaries, and the engine's own
 * requests for them (the module by fetch, extensions by synchronous XHR) are answered from
 * memory. A frozen clock makes now() and current_date return the export instant.
 */
function prelude(frozenNow: number | null): string {
  return `(() => {
  const files = {};
  self.addEventListener('message', function assets(event) {
    if (!event.data || event.data.cognisAssets !== true) return;
    event.stopImmediatePropagation();
    self.removeEventListener('message', assets);
    Object.assign(files, event.data.files);
  });
  const embedded = (url) => {
    if (url === ${JSON.stringify(ENGINE_URL)}) return files.engine;
    const name = typeof url === 'string' ? url.split('/').pop() : '';
    return name.endsWith('.duckdb_extension.wasm') ? files[name.slice(0, -'.duckdb_extension.wasm'.length)] : undefined;
  };
  const fetchUrl = self.fetch.bind(self);
  self.fetch = (url, init) => {
    const bytes = embedded(typeof url === 'string' ? url : url && url.url);
    return bytes ? Promise.resolve(new Response(bytes, { headers: { 'content-type': 'application/wasm' } })) : fetchUrl(url, init);
  };
  const Request = self.XMLHttpRequest;
  self.XMLHttpRequest = class extends Request {
    open(method, url, ...rest) { this.cognisBytes = embedded(url); if (!this.cognisBytes) return super.open(method, url, ...rest); }
    setRequestHeader(...args) { if (!this.cognisBytes) return super.setRequestHeader(...args); }
    send(body) { if (!this.cognisBytes) return super.send(body); }
    get status() { return this.cognisBytes ? 200 : super.status; }
    get response() { return this.cognisBytes ? this.cognisBytes.slice(0) : super.response; }
    getAllResponseHeaders() { return this.cognisBytes ? 'content-type: application/wasm\\r\\n' : super.getAllResponseHeaders(); }
    getResponseHeader(name) { return this.cognisBytes ? null : super.getResponseHeader(name); }
  };
  ${frozenNow === null ? '' : `Date.now = () => ${frozenNow};`}
})();
`;
}

/** Boot the engine and attach the document's catalog read-only, with no network access. */
export async function startLiveEngine(options: { timezone: string; frozenNow: number | null }): Promise<LiveQueryEngine> {
  const [engine, worker, icu, json, catalog] = await Promise.all([
    embedded(LIVE_ASSETS.engine), embedded(LIVE_ASSETS.worker), embedded(LIVE_ASSETS.icu),
    embedded(LIVE_ASSETS.json), embedded(LIVE_ASSETS.catalog),
  ]);
  const script = URL.createObjectURL(new Blob([prelude(options.frozenNow), new TextDecoder().decode(worker)], { type: 'text/javascript' }));
  const thread = new Worker(script);
  const files = { engine: engine.buffer, icu: icu.buffer, json: json.buffer };
  thread.postMessage({ cognisAssets: true, files }, Object.values(files));
  const db = new AsyncDuckDB(new VoidLogger(), thread);
  await db.instantiate(ENGINE_URL);
  await db.open({});
  await db.registerFileBuffer('catalog.duckdb', catalog);
  const connection = await db.connect();
  for (const statement of [
    // Extensions load only from the embedded bytes; nothing is installed or fetched.
    "SET custom_extension_repository='https://extensions.cognis.invalid'",
    'SET autoinstall_known_extensions=false',
    'SET autoload_known_extensions=false',
    'LOAD icu',
    'LOAD json',
    `SET TimeZone='${options.timezone.replaceAll("'", "''")}'`,
    "ATTACH 'catalog.duckdb' AS catalog (READ_ONLY)",
    'USE catalog',
    'SET enable_external_access=false',
    'SET lock_configuration=true',
  ]) await connection.query(statement);
  return { query: (sql: string): Promise<Table> => connection.query(sql) };
}
