<script lang="ts">
  import { onMount } from 'svelte';

  import { api, asApiError } from '$lib/api/client';
  import AuthorizationLink from '$lib/components/oauth/AuthorizationLink.svelte';
  import LoopbackCallbackForm from '$lib/components/oauth/LoopbackCallbackForm.svelte';
  import Button from '$lib/components/ui/Button.svelte';
  import StatusBadge from '$lib/components/ui/StatusBadge.svelte';
  import {
    formatMcpOAuthStatus,
    mcpOAuthPhase,
    mcpOAuthPhasePresentation,
    type MCPOAuthPendingAuthorization,
    type MCPOAuthStatus,
  } from '$lib/mcp-oauth-status';
  import { addToast } from '$lib/stores/toasts';
  import { wsClient } from '$lib/ws/client';

  /**
   * Live OAuth state for one MCP server. Status loads on mount and follows
   * server pushes, executor runtime changes and the user returning from the
   * provider's browser tab, so no manual refresh is needed.
   */
  let { serverId }: { serverId: string } = $props();

  let status = $state<MCPOAuthStatus | undefined>(undefined);
  let busy = $state(false);
  let readGeneration = 0;
  let refreshTimer: ReturnType<typeof setTimeout> | null = null;

  const phase = $derived(mcpOAuthPhase(status));
  const presentation = $derived(mcpOAuthPhasePresentation(phase));
  const pending = $derived<MCPOAuthPendingAuthorization | null>(
    phase === 'awaiting_authorization' ? status?.pending_authorization ?? null : null
  );
  const pendingUrl = $derived(
    pending?.flow === 'device_code'
      ? pending.verification_uri_complete ?? pending.verification_uri ?? null
      : pending?.authorization_url ?? null
  );
  const acceptsPastedCallback = $derived(
    pending?.flow === 'authorization_code'
      && (pending.callback_mode === 'loopback_manual' || pending.callback_mode === 'executor_loopback')
  );
  const authorized = $derived(phase === 'connected' || phase === 'connecting' || !!status?.authorized);

  async function load(): Promise<void> {
    const generation = ++readGeneration;
    try {
      const next = await api.tools.mcpOAuthStatus(serverId);
      if (generation === readGeneration) status = next;
    } catch {
      if (generation === readGeneration) status = { connected: false, status: 'unavailable' };
    }
  }

  function scheduleLoad(): void {
    if (refreshTimer) clearTimeout(refreshTimer);
    refreshTimer = setTimeout(() => {
      refreshTimer = null;
      void load();
    }, 400);
  }

  function accept(next: MCPOAuthStatus): void {
    readGeneration += 1;
    status = next;
  }

  async function authorize(): Promise<void> {
    busy = true;
    try {
      await api.tools.startMcpOAuth(serverId);
      await load();
    } catch (caught) {
      addToast(asApiError(caught).message, 'error', 6_000, 'Unable to start authorization');
    } finally {
      busy = false;
    }
  }

  async function disconnect(): Promise<void> {
    busy = true;
    try {
      await api.tools.disconnectMcpOAuth(serverId);
      await load();
    } catch (caught) {
      addToast(asApiError(caught).message, 'error', 6_000, 'Unable to disconnect');
    } finally {
      busy = false;
    }
  }

  onMount(() => {
    void load();
    const stopEvents = wsClient.subscribe((event) => {
      if (event.type === 'mcp_oauth_status_changed' && event.server_id === serverId) {
        accept(event.status as MCPOAuthStatus);
      } else if (event.type === 'reconnected') {
        scheduleLoad();
      } else if (event.type === 'executor_monitor_update' && phase === 'connecting') {
        scheduleLoad();
      }
    });
    // Returning from the provider tab or the system browser.
    const onVisible = () => {
      if (!document.hidden && (phase === 'awaiting_authorization' || phase === 'connecting')) scheduleLoad();
    };
    document.addEventListener('visibilitychange', onVisible);
    window.addEventListener('focus', onVisible);
    return () => {
      stopEvents();
      document.removeEventListener('visibilitychange', onVisible);
      window.removeEventListener('focus', onVisible);
      if (refreshTimer) clearTimeout(refreshTimer);
    };
  });

  // Executor runtime convergence is what turns "Connecting" into "Connected".
  $effect(() => {
    if (phase !== 'connecting') return;
    return wsClient.acquireExecutorMonitor();
  });
</script>

<section class="space-y-3 border-t border-separator pt-3 text-sm" aria-label="OAuth authorization">
  <div class="flex flex-wrap items-start justify-between gap-3">
    <div class="min-w-0 flex-1 space-y-1">
      <div class="flex flex-wrap items-center gap-2">
        <span class="font-medium text-strong">OAuth</span>
        <StatusBadge status={phase} {presentation} />
      </div>
      <p class="text-xs text-muted" aria-live="polite">{formatMcpOAuthStatus(status)}</p>
    </div>
    <div class="flex flex-wrap gap-2">
      {#if phase === 'awaiting_authorization'}
        <Button variant="secondary" size="sm" disabled={busy} onclick={() => void authorize()}>Start over</Button>
        {#if status?.authorized}
          <Button variant="secondary" size="sm" disabled={busy} onclick={() => void disconnect()}>Disconnect</Button>
        {/if}
      {:else if authorized}
        <Button variant="secondary" size="sm" disabled={busy} onclick={() => void authorize()}>Reauthorize</Button>
        <Button variant="secondary" size="sm" disabled={busy} onclick={() => void disconnect()}>Disconnect</Button>
      {:else if phase !== 'loading'}
        <Button variant="primary" size="sm" disabled={busy} onclick={() => void authorize()}>
          {busy ? 'Starting…' : 'Authorize'}
        </Button>
      {/if}
    </div>
  </div>

  {#if pending && pendingUrl}
    <div class="space-y-3">
      {#if pending.callback_mode === 'executor_loopback'}
        <p class="text-xs text-secondary">
          A browser on {pending.oauth_executor_name ?? pending.oauth_executor_id ?? 'the OAuth executor'} completes this automatically. In any other browser, paste the final address below.
        </p>
      {/if}
      <AuthorizationLink url={pendingUrl} />
      {#if pending.flow === 'device_code' && pending.user_code}
        <p class="text-xs text-secondary">Code: <code class="font-mono text-foreground">{pending.user_code}</code></p>
      {/if}
      {#if acceptsPastedCallback}
        <LoopbackCallbackForm {serverId} redirectUri={pending.redirect_uri ?? null} onCompleted={accept} />
      {/if}
    </div>
  {/if}
</section>
