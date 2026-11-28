<script lang="ts">
  import DocumentChatPanel from './DocumentChatPanel.svelte';
  import type { DocumentChatView } from './document-chat-view.svelte';
  /** The chat without a host sidebar: a right panel on wide screens, a full-height sheet on phones. */
  let { view, params }: { view: DocumentChatView; params: () => Record<string, unknown> } = $props();
  function keydown(event: KeyboardEvent) {
    if (event.key === 'Escape') { event.stopPropagation(); view.show(false); }
  }
</script>
<!-- svelte-ignore a11y_no_noninteractive_element_interactions -->
<div class="document-chat-float" role="dialog" aria-label="Chat about this document" tabindex="-1" onkeydown={keydown} data-testid="document-chat-float">
  <DocumentChatPanel {view} {params} onClose={() => view.show(false)} />
</div>
<style>
  .document-chat-float {
    position: fixed; z-index: 2147483002; display: flex; flex-direction: column; overflow: hidden;
    background: rgb(var(--color-canvas)); color: rgb(var(--color-foreground));
    inset: max(.5rem, env(safe-area-inset-top)) 0 0 0;
    border-radius: 1rem 1rem 0 0; border-top: 1px solid rgb(var(--color-separator));
    box-shadow: var(--shadow-overlay);
  }
  /* The same fixed width as the document sidebar, whose Chat tab replaces this panel when present. */
  @media (min-width: 1024px) {
    .document-chat-float {
      inset: 0 0 0 auto; width: 20rem; border-radius: 0; border-top: 0;
      border-left: 1px solid rgb(var(--color-separator));
    }
  }
  .document-chat-float :global(*) { min-width: 0; }
  .document-chat-float { --rich-action-size: 32px; --rich-action-icon-size: 18px; --rich-action-radius: 6px; }
  @media (pointer: coarse) { .document-chat-float { --rich-action-size: 44px; --rich-action-icon-size: 20px; } }
</style>
