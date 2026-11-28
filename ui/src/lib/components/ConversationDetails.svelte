<script lang="ts">
  import type { Snippet } from 'svelte';
  import Check from 'lucide-svelte/icons/check';
  import Copy from 'lucide-svelte/icons/copy';

  import Button from '$lib/components/ui/Button.svelte';
  import type { runtimeModelPresentation } from '$lib/sessionDiagnostics';

  /** Conversation facts for the inspector sidebar; the chat header shows only the essentials. */
  let {
    sessionId,
    sessionIdCopied = false,
    backingSessions = null,
    profileLabel = null,
    runtime,
    channelLabel,
    taskId = null,
    oncopySessionId,
    identity,
    project,
    tools,
  }: {
    sessionId: string | null;
    sessionIdCopied?: boolean;
    backingSessions?: string | null;
    profileLabel?: string | null;
    runtime: ReturnType<typeof runtimeModelPresentation>;
    channelLabel: string;
    taskId?: string | null;
    oncopySessionId: () => void;
    identity: Snippet;
    project: Snippet;
    tools: Snippet;
  } = $props();
</script>

<dl class="grid min-w-0 grid-cols-[auto_minmax(0,1fr)] items-center gap-x-3 gap-y-1.5 text-sm text-secondary" data-testid="conversation-metadata">
  <dt class="text-xs text-quiet">Agent</dt>
  <dd class="min-w-0">{@render identity()}</dd>
  {#if sessionId}
    <dt class="text-xs text-quiet">Session</dt>
    <dd class="min-w-0">
      <Button variant="ghost" size="inline" class="gap-1 font-mono text-xs text-quiet hover:text-secondary" onclick={oncopySessionId} title="Copy full session ID">
        {sessionId.slice(0, 12)}
        {#if sessionIdCopied}<Check class="h-3 w-3 text-success" />{:else}<Copy class="h-3 w-3" />{/if}
      </Button>
      {#if backingSessions}<span class="ml-1 text-xs text-quiet">· {backingSessions}</span>{/if}
    </dd>
  {/if}
  {#if profileLabel}
    <dt class="text-xs text-quiet">Profile</dt>
    <dd class="min-w-0 truncate" data-testid="conversation-agent-profile">{profileLabel}</dd>
  {/if}
  {#if runtime.model}
    <dt class="text-xs text-quiet">Model</dt>
    <dd class="min-w-0 truncate" title={runtime.selected ? 'Selected for next message' : 'Last measured model'}>
      {runtime.providerId ? `${runtime.providerId} / ` : ''}{runtime.model}
    </dd>
    {#if runtime.effort}
      <dt class="text-xs text-quiet">Thinking</dt>
      <dd class="min-w-0 truncate">{runtime.effort}</dd>
    {/if}
  {/if}
  <dt class="text-xs text-quiet">Channel</dt>
  <dd class="min-w-0 truncate">
    {#if taskId}
      <a href="/tasks/{taskId}" class="text-accent hover:text-accent-hover">{channelLabel}</a>
    {:else}
      {channelLabel}
    {/if}
  </dd>
  <dt class="text-xs text-quiet">Project</dt>
  <dd class="min-w-0">{@render project()}</dd>
  <dt class="text-xs text-quiet">Tools</dt>
  <dd class="min-w-0">{@render tools()}</dd>
</dl>
