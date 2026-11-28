import type { Page } from '@playwright/test';
import { installLibraryFixture, installLibraryRoutes, libraryCatalog } from './library-fixture';
import { kavaDashboard, longReport } from './fixtures/rich-pages-fixtures';

/** Every full view of a document that shares the document toolbar. */
export interface Surface {
  id: string;
  /** The document starts with a title of its own, so the toolbar names it only after scrolling. */
  titled: boolean;
  /** The document has headings long enough for a table of contents. */
  toc: boolean;
  /** The document has a page bar. */
  pages: boolean;
  open: (page: Page) => Promise<void>;
}

const sections = (count: number) => Array.from({ length: count }, (_, index) =>
  `## Section ${index + 1}\n\n${'Readable text that wraps across several lines on a phone. '.repeat(8)}\n\n${'A second paragraph keeps the section tall enough to scroll through. '.repeat(5)}`).join('\n\n');
export const longMarkdown = `# Operations review\n\nA long document for the toolbar.\n\n${sections(14)}`;

function pdfBytes(pages: number): Buffer {
  const objects: string[] = [];
  const kids = Array.from({ length: pages }, (_, index) => `${4 + index * 2} 0 R`).join(' ');
  objects.push('<< /Type /Catalog /Pages 2 0 R >>');
  objects.push(`<< /Type /Pages /Kids [${kids}] /Count ${pages} >>`);
  objects.push('<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>');
  for (let index = 0; index < pages; index++) {
    const stream = `BT /F1 24 Tf 72 700 Td (Page ${index + 1} of the fixture PDF) Tj ET`;
    objects.push(`<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents ${5 + index * 2} 0 R /Resources << /Font << /F1 3 0 R >> >> >>`);
    objects.push(`<< /Length ${stream.length} >>\nstream\n${stream}\nendstream`);
  }
  let body = '%PDF-1.4\n';
  const offsets: number[] = [];
  objects.forEach((object, index) => { offsets.push(body.length); body += `${index + 1} 0 obj\n${object}\nendobj\n`; });
  const xref = body.length;
  body += `xref\n0 ${objects.length + 1}\n0000000000 65535 f \n${offsets.map(offset => `${String(offset).padStart(10, '0')} 00000 n \n`).join('')}`;
  body += `trailer\n<< /Size ${objects.length + 1} /Root 1 0 R >>\nstartxref\n${xref}\n%%EOF`;
  return Buffer.from(body, 'latin1');
}

const imageSvg = `<svg xmlns="http://www.w3.org/2000/svg" width="900" height="2400" viewBox="0 0 900 2400"><rect width="900" height="2400" fill="#2b6cb0"/><rect y="1200" width="900" height="1200" fill="#c05621"/><text x="40" y="120" font-size="64" fill="white">Floor plan</text></svg>`;

const artifact = (id: string, title: string, format: string) => ({
  ...libraryCatalog[8], id, lineage_id: id, title, format, kind: 'artifact' as const, size_bytes: 4200,
});

/** Library data for the long deliverable and the three artifact kinds. */
async function installDocuments(page: Page) {
  const items = [
    { ...libraryCatalog[0], id: 'chat-flow-review', lineage_id: 'chat-flow-review', title: 'Operations review' },
    { ...libraryCatalog[0], id: 'rich-finance', lineage_id: 'rich-finance', title: 'Rodinné finance', format: 'rich' },
    artifact('art_json', 'release-results.json', 'application/json'),
    artifact('art_markdown', 'operations-review.md', 'text/markdown'),
    artifact('art_image', 'floor-plan.svg', 'image/svg+xml'),
    artifact('art_pdf', 'floor-plan.pdf', 'application/pdf'),
  ];
  await installLibraryFixture(page);
  await installLibraryRoutes(page, items);
  // A Rich deliverable carries its payload; a Markdown one only its text.
  await page.route('**/api/v1/library/deliverables/*/content', route => {
    const id = new URL(route.request().url()).pathname.split('/').at(-2)!;
    const rich = id === 'rich-finance';
    return route.fulfill({ json: {
      deliverable_id: id, title: rich ? 'Rodinné finance' : 'Operations review', format: rich ? 'rich' : 'markdown', status: 'delivered',
      lineage_id: id, revision: 1, version: 1, latest_deliverable_id: id, latest_revision: 1,
      revision_count: 1, is_latest: true, content: longMarkdown, ...(rich ? { rich_payload: { version: 1, ...kavaDashboard } } : {}),
    } });
  });
  await page.route('**/api/v1/artifacts/*/text-preview', route => route.fulfill({ json: {
    content: longMarkdown, truncated: false,
    rich_payload: { version: 1, metadata: { toc: true }, blocks: [{ type: 'markdown', content: longMarkdown }] },
  } }));
  await page.route('**/api/v1/artifacts/*/signed-url**', route => {
    const id = new URL(route.request().url()).pathname.split('/').at(-2);
    const url = id === 'art_pdf' ? `${new URL(page.url()).origin}/fixture.pdf`
      : `data:image/svg+xml;utf8,${encodeURIComponent(imageSvg)}`;
    return route.fulfill({ json: { url, expires_at: null } });
  });
  await page.route('**/fixture.pdf', route => route.fulfill({ contentType: 'application/pdf', body: pdfBytes(6) }));
}

const library = (kind: 'deliverable' | 'artifact', id: string) => async (page: Page) => {
  await installDocuments(page);
  await page.goto(`/library?lib_item=${id}&lib_item_kind=${kind}`);
  await page.getByTestId('library-resource-modal').waitFor({ state: 'attached' });
};
const standalonePage = (kind: 'deliverable' | 'artifact', id: string) => async (page: Page) => {
  await installDocuments(page);
  await page.goto(`/library/${kind}/${id}`);
  await page.getByTestId('resource-reader').waitFor();
};

export const surfaces: Surface[] = [
  { id: 'rich-chat-fullscreen', titled: true, toc: true, pages: true, open: async page => {
    await installDocuments(page);
    await page.goto('/chat-deliverable-fixture?favorites&fixture=long');
    await page.getByRole('button', { name: 'Open fullscreen' }).click();
    await page.getByTestId('rich-deliverable-full-view').waitFor();
  } },
  { id: 'rich-library', titled: true, toc: true, pages: true, open: library('deliverable', 'rich-finance') },
  { id: 'markdown-deliverable-library', titled: true, toc: true, pages: false, open: library('deliverable', 'chat-flow-review') },
  { id: 'rich-library-window', titled: true, toc: true, pages: false, open: async page => {
    await installDocuments(page);
    await page.goto('/library/deliverable/chat-flow-review?window=1');
    await page.getByTestId('resource-reader').waitFor();
  } },
  { id: 'rich-standalone', titled: true, toc: true, pages: true, open: async page => {
    await page.goto('/rich-deliverable-fixture?fixture=long&surface=standalone&capture=viewer');
    await page.locator('.rich-deliverable').first().waitFor();
  } },
  { id: 'rich-standalone-no-toc', titled: true, toc: false, pages: true, open: async page => {
    await page.goto('/rich-deliverable-fixture?fixture=longNoToc&surface=standalone&capture=viewer');
    await page.locator('.rich-deliverable').first().waitFor();
  } },
  { id: 'rich-share-link', titled: true, toc: true, pages: true, open: async page => {
    const token = crypto.randomUUID();
    await page.route(url => url.pathname.startsWith('/api/'), async route => {
      const path = new URL(route.request().url()).pathname;
      if (path.endsWith('/public/feedback/exchange')) return route.fulfill({ json: {
        share_id: crypto.randomUUID(), capability: crypto.randomUUID(), expires_at: '2099-01-01T00:00:00Z',
        source: { source_token: crypto.randomUUID(), content_digest: 'a'.repeat(64), content_ref: `dlv_${crypto.randomUUID().replace(/-/g, '')}`, title: 'Long paged report', format: 'rich', canonical_text: null },
        allow_comments: false, discussion: 'own_only', permitted_locator_kinds: ['whole'],
      } });
      if (path.endsWith('/public/feedback/source')) return route.fulfill({ json: {
        format: 'rich', mime_type: 'application/json', filename: 'Long paged report', content: 'Long document',
        rich_payload: { version: 1, ...longReport }, bytes_path: null,
      } });
      return route.fulfill({ status: 401, json: { detail: 'Not authenticated' } });
    });
    await page.goto(`/feedback#${token}`);
    await page.locator('.rich-deliverable').first().waitFor();
  } },
  { id: 'markdown-library', titled: true, toc: true, pages: false, open: library('artifact', 'art_markdown') },
  { id: 'markdown-standalone', titled: true, toc: true, pages: false, open: standalonePage('artifact', 'art_markdown') },
  { id: 'image-library', titled: false, toc: false, pages: false, open: library('artifact', 'art_image') },
  { id: 'image-standalone', titled: false, toc: false, pages: false, open: standalonePage('artifact', 'art_image') },
  { id: 'pdf-library', titled: false, toc: false, pages: false, open: library('artifact', 'art_pdf') },
  { id: 'pdf-standalone', titled: false, toc: false, pages: false, open: standalonePage('artifact', 'art_pdf') },
];
