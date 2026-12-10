// Build switch for docs media (guide screenshots and diagrams from docs/assets,
// plus the example photos in static/docs). COGNIS_BUNDLE_DOCS_MEDIA=0 leaves
// them out of the UI build, for the PyPI controller release; unset or 1 keeps
// them, which every other build (Docker image, local, make) relies on.
// Without the media the in-app docs show each image's alt text instead and
// never request it from anywhere else.
import { rm } from 'node:fs/promises';
import { join, resolve } from 'node:path';
import { pathToFileURL } from 'node:url';

export const DOCS_MEDIA_ENV = 'COGNIS_BUNDLE_DOCS_MEDIA';

export function bundleDocsMedia(env = process.env) {
  const value = env[DOCS_MEDIA_ENV];
  if (value === undefined || value === '' || value === '1') return true;
  if (value === '0') return false;
  throw new Error(`${DOCS_MEDIA_ENV} must be 0 or 1, got ${JSON.stringify(value)}`);
}

// SvelteKit copies static/ into the build; remove the copied docs photos
// afterwards. build/docs also holds prerendered pages, so only the
// static/docs/rich-deliverables tree goes.
const STATIC_DOCS_MEDIA_DIR = 'docs/rich-deliverables';

async function stripStaticDocsMedia(buildDir) {
  if (bundleDocsMedia()) return;
  await rm(join(resolve(buildDir), STATIC_DOCS_MEDIA_DIR), { recursive: true, force: true });
  console.log(`${DOCS_MEDIA_ENV}=0: removed ${STATIC_DOCS_MEDIA_DIR} from ${buildDir}`);
}

if (import.meta.url === pathToFileURL(process.argv[1] ?? '').href) {
  const buildDir = process.argv[2];
  if (!buildDir) throw new Error('usage: node scripts/docs-media.mjs <build-dir>');
  await stripStaticDocsMedia(buildDir);
}
