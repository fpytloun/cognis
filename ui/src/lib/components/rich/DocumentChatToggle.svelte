<script lang="ts">
  import Button from '$lib/components/ui/Button.svelte';
  import type { DocumentChatView } from './document-chat-view.svelte';
  import './document-actions.css';
  /**
   * The toolbar's Chat button, next to Comments; absent unless this reader may see the chat. As `menu` it is the
   * same action as a row of the ⋯ menu, which a phone's capsule shows instead of the button so the title keeps its room.
   */
  let { view, menu = false }: { view: DocumentChatView; menu?: boolean } = $props();
</script>
{#if view.state?.available && menu}
  <!-- `data-menu-close`: choosing the row closes the ⋯ menu, so no popover stays over the chat it opens. -->
  <span class="contents" data-menu-close>
    <Button variant="ghost" size="sm" class="chat-menu-item" data-testid="document-chat-menu-item" onclick={() => view.show()}>
      {view.open ? 'Hide chat' : 'Chat about this document'}
    </Button>
  </span>
{:else if view.state?.available}
  <Button variant="ghost" size="icon" class={`document-icon-action chat-toggle${view.open ? ' active' : ''}`} aria-pressed={view.open}
    aria-label={view.open ? 'Hide chat' : 'Chat about this document'} title={view.open ? 'Hide chat' : 'Chat about this document'}
    data-testid="document-chat-toggle" onclick={() => view.show()}>
    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" aria-hidden="true"><path d="M14 9a2 2 0 0 1-2 2H6l-3 3V4a2 2 0 0 1 2-2h7a2 2 0 0 1 2 2zM18 9h1a2 2 0 0 1 2 2v10l-3-3h-6a2 2 0 0 1-2-2v-1" stroke-linecap="round" stroke-linejoin="round" /></svg>
  </Button>
{/if}
