import { readFile } from 'node:fs/promises';
import path from 'node:path';

// `offline` (default) or `live`: both are one self-contained script with embedded styles.
const directory = path.resolve(`standalone-build/${process.argv[2] ?? 'offline'}`);
const manifest = JSON.parse(await readFile(path.join(directory, '.vite/manifest.json'), 'utf8'));
const entry = manifest['src/standalone.ts'];
const styles = entry?.css ?? [manifest['style.css']?.file];
if (!entry?.isEntry || !entry.file || !styles.length || styles.some(style => !style)) {
  throw new Error('Offline publication bundle must include its script and styles');
}
if (Object.values(manifest).filter(item => item.file?.endsWith('.js')).length !== 1) {
  throw new Error('Offline publication bundle must contain exactly one JavaScript file');
}
const script = await readFile(path.join(directory, entry.file));
// Offline publications show custom blocks' fallbacks; the frame and its bridge must not ship.
if (script.includes('/api/v1/deliverables/custom-frame') || script.includes('cognis-custom/1')) {
  throw new Error('Offline publication bundle must not include the custom block frame');
}
let bytes = script.byteLength;
for (const file of styles) {
  const css = await readFile(path.join(directory, file), 'utf8');
  // A fragment (Leaflet's legacy `url(#default#VML)`) loads nothing.
  if ([...css.matchAll(/url\(([^)]+)\)/g)].some(match => !/^['"]?(?:data:|#)/.test(match[1]))) {
    throw new Error('Offline publication CSS must embed every font and asset');
  }
  bytes += Buffer.byteLength(css);
}
if (bytes > 8 * 1024 * 1024) throw new Error('Offline renderer exceeds its 8 MiB asset budget');
console.log(`Offline publication bundle: ${bytes} bytes, all styles/fonts embedded`);
