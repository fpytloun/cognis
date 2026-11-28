import { render, screen } from '@testing-library/svelte';
import { describe, expect, it } from 'vitest';
import SourceListBlock from './blocks/SourceListBlock.svelte';
import { normalizeSources } from './evidence-helpers';
import { sourceHost, sourceKind } from './source-kind';

const one = (source: Record<string, unknown>) => normalizeSources([source])[0];

describe('source kind and host', () => {
  it('infers the kind and host from the destination', () => {
    const cases: [string, string, string][] = [
      ['https://github.com/acme/app/pull/12', 'GitHub PR', 'github.com'],
      ['https://github.com/acme/app/issues/7', 'GitHub issue', 'github.com'],
      ['https://acme.slack.com/archives/C1/p1', 'Slack', 'acme.slack.com'],
      ['https://mail.google.com/mail/u/0/#inbox/abc', 'Email', 'mail.google.com'],
      ['https://www.example.org/post', 'Web', 'example.org'],
    ];
    for (const [url, label, host] of cases) {
      expect(sourceKind(one({ title: 't', url })).label).toBe(label);
      expect(sourceHost(one({ title: 't', url }))).toBe(host);
    }
  });

  it('prefers an authored type and names same-origin links after the app', () => {
    expect(sourceKind(one({ title: 't', url: 'https://example.org', type: 'conversation' })).label).toBe('Conversation');
    const local = one({ title: 't', url: '/library/deliverable/dlv_1' });
    expect(sourceKind(local).label).toBe('Artifact');
    expect(sourceHost(local)).toBe('Cognis');
  });
});

describe('SourceListBlock', () => {
  it('groups sources under Sources and shows type, host and excerpt for each item', () => {
    render(SourceListBlock, {
      block: { type: 'source_list' },
      sources: [
        { title: 'Importer #6772', url: 'https://github.com/acme/app/pull/6772', description: 'Mapping and encoding fix.' },
        { title: 'Bare link', url: 'https://example.org/x' },
      ],
    });
    expect(screen.getByRole('heading', { name: 'Sources' })).toBeTruthy();
    const items = screen.getAllByRole('listitem');
    expect(items[0].textContent).toContain('GitHub PR · github.com');
    expect(items[0].textContent).toContain('Mapping and encoding fix.');
    expect(items[1].textContent).toContain('Web · example.org');
    expect(screen.getByRole('link', { name: 'Importer #6772' }).getAttribute('title')).toBe('https://github.com/acme/app/pull/6772');
  });
});
