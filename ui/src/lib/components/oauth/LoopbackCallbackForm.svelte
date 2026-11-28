<script lang="ts">
  import { api, asApiError } from '$lib/api/client';
  import Button from '$lib/components/ui/Button.svelte';
  import Input from '$lib/components/ui/Input.svelte';
  import type { MCPOAuthStatus } from '$lib/mcp-oauth-status';

  /** Completes a loopback authorization from the address the browser could not load. */
  let {
    serverId,
    redirectUri = null,
    onCompleted,
  }: {
    serverId: string;
    redirectUri?: string | null;
    onCompleted?: (status: MCPOAuthStatus) => void;
  } = $props();

  let callbackUrl = $state('');
  let submitting = $state(false);
  let error = $state('');
  const inputId = $derived(`oauth-callback-${serverId}`);

  async function submit(event: SubmitEvent): Promise<void> {
    event.preventDefault();
    const value = callbackUrl.trim();
    if (!value || submitting) return;
    submitting = true;
    error = '';
    try {
      const status = await api.tools.completeMcpOAuth(serverId, value);
      callbackUrl = '';
      onCompleted?.(status);
    } catch (caught) {
      error = asApiError(caught).message;
    } finally {
      submitting = false;
    }
  }
</script>

<form class="space-y-2" onsubmit={submit}>
  <label class="block text-xs text-secondary" for={inputId}>
    After you approve, the browser tries to open
    <span class="font-mono">{redirectUri ?? 'a localhost address'}</span> and shows an error.
    Paste the full address from its address bar here.
  </label>
  <div class="flex flex-col gap-2 sm:flex-row">
    <Input
      id={inputId}
      type="url"
      inputmode="url"
      autocomplete="off"
      spellcheck="false"
      placeholder="http://127.0.0.1/…?code=…&state=…"
      bind:value={callbackUrl}
      disabled={submitting}
    />
    <Button type="submit" variant="primary" size="sm" disabled={submitting || !callbackUrl.trim()}>
      {submitting ? 'Completing…' : 'Complete'}
    </Button>
  </div>
  {#if error}
    <p class="text-xs text-danger" role="alert">{error}</p>
  {/if}
</form>
