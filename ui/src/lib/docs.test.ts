import { describe, expect, it } from 'vitest';

import {
  DOC_CATEGORIES,
  extractMarkdownTitle,
  getEmbeddedDoc,
  getDocHref,
  getOnboardingDocs,
  loadDocsOverviewContent,
  loadEmbeddedDocs,
  validateEmbeddedDocsContent
} from '$lib/docs';

describe('embedded docs registry', () => {
  it('contains only fixed categories and unique slugs/source paths', async () => {
    const embeddedDocs = await loadEmbeddedDocs();
    const slugs = new Set<string>();
    const sourcePaths = new Set<string>();

    for (const doc of embeddedDocs) {
      expect(DOC_CATEGORIES).toContain(doc.category);
      expect(slugs.has(doc.slug)).toBe(false);
      expect(sourcePaths.has(doc.sourcePath)).toBe(false);
      slugs.add(doc.slug);
      sourcePaths.add(doc.sourcePath);
    }
  });

  it('does not expose specs docs and keeps non-empty content', async () => {
    const docsOverview = await loadDocsOverviewContent();
    const embeddedDocs = await loadEmbeddedDocs();
    expect(docsOverview.sourcePath).toBe('docs/README.md');
    expect(docsOverview.content.trim().length).toBeGreaterThan(0);

    for (const doc of embeddedDocs) {
      expect(doc.sourcePath).not.toContain('docs/specs/');
      expect(doc.content.trim().length).toBeGreaterThan(0);
    }
  });

  it('matches markdown H1 titles to registry titles', async () => {
    const embeddedDocs = await loadEmbeddedDocs();
    for (const doc of embeddedDocs) {
      expect(extractMarkdownTitle(doc.content)).toBe(doc.title);
    }
  });

  it('resolves known slugs and validates link policy', async () => {
    expect((await getEmbeddedDoc('getting-started'))?.title).toBe('Getting Started');
    expect((await getEmbeddedDoc('architecture'))?.title).toBe('Architecture');
    expect((await getEmbeddedDoc('settings'))?.title).toBe('Settings');
    expect((await getEmbeddedDoc('tools-and-skills'))?.title).toBe('Tools and Skills');
    expect(await validateEmbeddedDocsContent()).toEqual([]);
  });

  it('embeds the harness customization guide', async () => {
    const guide = await getEmbeddedDoc('customizing-your-harness');

    expect(guide?.title).toBe('How to Customize Your Harness');
    expect(guide?.content).toContain('### 4. Project instructions');
    expect(guide?.content).toContain('A Cognis project has an `instructions` field');
    expect(guide?.content).toContain('PATCH /api/v1/projects/{project_id}');
    expect(guide?.content).toContain('#### Repository instruction files');
    expect(guide?.content).toContain('combines these files from root to leaf');
    expect(guide?.content).toContain('Runtime capabilities, permissions, safety gates');
  });

  it('embeds the Work Feedback guide and rewrites its overview link', async () => {
    const guide = await getEmbeddedDoc('work-feedback');
    expect(guide?.title).toBe('Work Feedback');
    expect(guide?.content).toContain('Sent comments arrive with the message or task revision itself');
    expect(guide?.content).toContain('Captures record **observed pixels**');
    expect((await loadDocsOverviewContent()).content).toContain('](/docs/work-feedback)');
  });

  it('embeds the Journal guide and links it from the overview', async () => {
    const guide = await getEmbeddedDoc('journal');
    expect(guide?.title).toBe('Journal');
    expect(guide?.content).toContain('## Set up a journal');
    expect((await loadDocsOverviewContent()).content).toContain('](/docs/journal)');
  });

  it('rewrites internal relative doc links to supported embedded or repo targets', async () => {
    const docsOverview = await loadDocsOverviewContent();
    expect(docsOverview.content).toContain('/blob/main/docs/specs/README.md');
    expect(docsOverview.content).not.toContain('](specs/README.md)');

    const usingChat = await getEmbeddedDoc('using-chat');
    expect(usingChat?.content).toContain('](/docs/context-management)');
    expect(usingChat?.content).not.toContain('](../assets/screenshots/chat-desktop.webp)');
    expect((await getEmbeddedDoc('context-management'))?.content).toContain('## The projection rule');

    const providers = await getEmbeddedDoc('configuring-providers');
    expect(providers?.content).toContain(
      '](https://github.com/cognisrun/cognis/blob/main/docs/guide/model-support-preflight.md)'
    );
    expect(await getEmbeddedDoc('model-support-preflight')).toBeNull();
  });

  it('builds internal onboarding doc links only', async () => {
    const docs = await getOnboardingDocs();

    expect(docs.length).toBeGreaterThan(0);
    expect(docs.every((doc) => getDocHref(doc.slug).startsWith('/docs/'))).toBe(true);
    expect(docs.some((doc) => getDocHref(doc.slug).includes('github.com'))).toBe(false);
  });

  it('rewrites allowlisted relative svg assets into bundled URLs', async () => {
    const architecture = await getEmbeddedDoc('architecture');

    expect(architecture?.content).toContain('cognis-ecosystem-overview');
    expect(architecture?.content).not.toContain('../assets/images/');
  });
});
