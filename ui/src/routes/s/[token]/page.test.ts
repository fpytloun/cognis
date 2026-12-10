import { cleanup, render, screen, waitFor } from '@testing-library/svelte';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';

const state = vi.hoisted(() => ({ token: '', goto: vi.fn() }));
vi.mock('$app/state', () => ({ page: { get params() { return { token: state.token }; } } }));
vi.mock('$app/navigation', () => ({ goto: state.goto }));
vi.mock('$lib/components/feedback/PublicFeedbackHost.svelte', async () => ({
  default: (await import('./PublicFeedbackHostStub.test-fixture.svelte')).default,
}));

import Page from './+page.svelte';

const COMMENT = 'a1'.repeat(11);
const SIGNED = 'ZGx2X2FiYy4xLmRlZg';
let replace: ReturnType<typeof vi.fn>;

function resolves(status: number, body: unknown = {}) {
  vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify(body), { status })));
}

beforeEach(() => {
  state.goto.mockReset();
  replace = vi.fn();
  vi.stubGlobal('location', { ...window.location, hash: '#overview', search: '', replace });
});
afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

it('opens the reader’s own view of a document they may read', async () => {
  state.token = COMMENT;
  resolves(200, { ref: 'dlv_' + 'b'.repeat(32), public_url: null });
  render(Page);
  await waitFor(() => expect(state.goto).toHaveBeenCalledWith(`/d/dlv_${'b'.repeat(32)}#overview`, { replaceState: true }));
});

it('opens the public reader for a comment link when the reader has no access or no session', async () => {
  state.token = COMMENT;
  resolves(401);
  render(Page);
  expect(await screen.findByTestId('public-feedback-host')).toHaveTextContent(COMMENT);
  expect(state.goto).not.toHaveBeenCalled();
});

it('sends a signed link to its public target or back to the server', async () => {
  state.token = SIGNED;
  resolves(200, { ref: null, public_url: `/api/v1/deliverables/share/${SIGNED}/view` });
  render(Page);
  await waitFor(() => expect(replace).toHaveBeenCalledWith(`/api/v1/deliverables/share/${SIGNED}/view`));
  cleanup(); replace.mockReset();
  resolves(401);
  render(Page);
  await waitFor(() => expect(replace).toHaveBeenCalledWith(`/s/${SIGNED}?public=1`));
});
