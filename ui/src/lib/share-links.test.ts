import { expect, it } from 'vitest';
import { documentLink, publicCommentLink } from './share-links';

it('links a document by its id', () => {
  expect(documentLink('dlv_' + 'a'.repeat(32))).toBe(`/d/dlv_${'a'.repeat(32)}`);
});

it('puts short comment tokens in the path and keeps older tokens at /feedback', () => {
  const short = '0aZ'.repeat(7) + 'q';
  expect(publicCommentLink('https://cognis.example.org', short)).toBe(`https://cognis.example.org/s/${short}`);
  expect(publicCommentLink('https://cognis.example.org', short, 'overview')).toBe(`https://cognis.example.org/s/${short}#overview`);
  expect(publicCommentLink('https://cognis.example.org', 'fsh_1.secret', 'overview'))
    .toBe('https://cognis.example.org/feedback#fsh_1.secret/overview');
});
