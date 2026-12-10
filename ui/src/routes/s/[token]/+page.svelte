<script lang="ts">
  import { goto } from '$app/navigation';
  import { page } from '$app/state';
  import PublicFeedbackHost from '$lib/components/feedback/PublicFeedbackHost.svelte';
  import { apiUrl } from '$lib/config';

  // Comment links carry a 22-character token; any other /s/ token is a signed link the
  // server opens, so the app sees one only for a signed-in browser.
  const COMMENT_TOKEN = /^[0-9A-Za-z]{22}$/;
  const PAGE = /^[A-Za-z][A-Za-z0-9_]{0,47}$/;
  type LinkResolution = { ref: string | null; public_url: string | null };

  const token = $derived(page.params.token ?? '');
  let shown = $state<{ token: string; view: 'resolving' | 'public' | 'unavailable' }>({ token: '', view: 'resolving' });

  async function resolve(current: string): Promise<LinkResolution | null> {
    try {
      const response = await fetch(apiUrl(`/api/v1/links/${encodeURIComponent(current)}`), {
        credentials: 'include', headers: { Accept: 'application/json' },
      });
      return response.ok ? await response.json() as LinkResolution : null;
    } catch { return null; }
  }

  $effect(() => {
    const current = token;
    let cancelled = false;
    shown = { token: current, view: 'resolving' };
    void resolve(current).then((link) => {
      if (cancelled) return;
      const fragment = location.hash.slice(1);
      if (link?.ref) {
        // A reader who may already read the document gets their own view of it.
        void goto(`/d/${encodeURIComponent(link.ref)}${PAGE.test(fragment) ? `#${fragment}` : ''}`, { replaceState: true });
      } else if (link?.public_url) {
        location.replace(link.public_url);
      } else if (COMMENT_TOKEN.test(current)) {
        shown = { token: current, view: 'public' };
      } else if (link === null && !new URLSearchParams(location.search).has('public')) {
        // An expired session: let the server open the signed link.
        location.replace(`/s/${encodeURIComponent(current)}?public=1`);
      } else {
        shown = { token: current, view: 'unavailable' };
      }
    });
    return () => { cancelled = true; };
  });
</script>
<svelte:head><title>Shared document · Cognis</title><meta name="referrer" content="no-referrer" /><meta name="robots" content="noindex,nofollow" /></svelte:head>
<main class="h-dvh min-h-0 overflow-y-auto overscroll-contain bg-canvas pb-[var(--app-safe-area-bottom)] text-foreground" aria-label="Shared document">
  {#if shown.view === 'public'}
    {#key shown.token}
      <PublicFeedbackHost shareToken={shown.token} />
    {/key}
  {:else if shown.view === 'unavailable'}
    <p role="alert" class="p-4">This link is unavailable.</p>
  {:else}
    <p role="status" class="p-4 text-sm text-muted">Opening shared document…</p>
  {/if}
</main>
