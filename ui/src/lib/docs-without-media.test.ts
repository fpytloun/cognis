import { describe, expect, it, vi } from 'vitest';

// A build with COGNIS_BUNDLE_DOCS_MEDIA=0 resolves `$docs-media` to none.ts.
vi.mock('$docs-media', () => ({ docsMediaUrls: null }));

import { getEmbeddedDoc, loadDocsOverviewContent, loadEmbeddedDocs } from '$lib/docs';

describe('embedded docs without bundled media', () => {
  it('shows guide images as their alt text', async () => {
    const architecture = await getEmbeddedDoc('architecture');

    expect(architecture?.content).toContain('*[Image: Cognis ecosystem overview]*');
    expect(architecture?.content).not.toContain('cognis-ecosystem-overview.svg');
  });

  it('leaves no image that the browser would request', async () => {
    const sources = [await loadDocsOverviewContent(), ...(await loadEmbeddedDocs())];

    for (const doc of sources) {
      expect(doc.content, doc.sourcePath).not.toMatch(/!\[[^\]]*\]\(/);
    }
  });
});
