<script lang="ts">
  import type { Snippet } from 'svelte';
  import ViewerIcon from '../rich/ViewerIcon.svelte';
  import { viewerTheme, setViewerTheme, type ViewerTheme } from '../rich/viewer-theme';
  import '../rich/document-actions.css';

  /**
   * The document's control strip: the contents toggle, then (after an optional lead such as the
   * toolbar's icon and title) the theme switch and document actions. The capsule
   * toolbar and a workspace window's title bar both render it, so a document has one set of controls
   * wherever it is shown.
   */
  let { toc = false, tocOpen = false, onToggleToc, themeToggle = false, lead, children }: {
    toc?: boolean;
    tocOpen?: boolean;
    onToggleToc?: () => void;
    themeToggle?: boolean;
    /** Sits between the contents toggle and the actions. */
    lead?: Snippet;
    children?: Snippet;
  } = $props();

  // The Button primitive loads after startup so the standalone viewer's initial bundle stays small.
  let Button = $state<typeof import('../ui/Button.svelte').default | null>(null);
  void import('../ui/Button.svelte').then(module => { Button = module.default; });

  const currentTheme = $derived($viewerTheme === 'app' ? 'system' : $viewerTheme ?? 'system');
  const nextTheme = $derived<ViewerTheme>(currentTheme === 'system' ? 'light' : currentTheme === 'light' ? 'dark' : 'system');
  const themeLabel = $derived(`Theme: ${currentTheme}. Switch to ${nextTheme} theme`);
</script>

<div class="document-controls">
  {#if toc && Button}
    <Button variant="ghost" size="icon" class="document-icon-action toc-control" aria-label="Open table of contents" title="Contents"
      aria-expanded={tocOpen} onclick={() => onToggleToc?.()}><ViewerIcon name="contents" /></Button>
  {/if}
  {@render lead?.()}
  <div class="document-toolbar-actions" data-find-actions>
    {#if themeToggle && Button}
      <Button variant="ghost" size="icon" class="document-icon-action theme-control" data-theme-mode={currentTheme}
        aria-label={themeLabel} title={themeLabel} onclick={() => setViewerTheme(nextTheme)}><ViewerIcon name={currentTheme} /></Button>
    {/if}
    {@render children?.()}
  </div>
</div>

<style>
  /* No box of its own: the controls lay out in the row that hosts them. */
  .document-controls { display: contents; }
  .document-toolbar-actions { display: flex; align-items: center; gap: .25rem; margin-left: auto; flex: none; }
  /* Icons keep the shared size and glyph rules; in a bar they drop their own frame. */
  .document-controls :global(.document-icon-action.document-icon-action) {
    border-color: transparent; background: transparent; border-radius: 9999px;
  }
  .document-controls :global(.document-icon-action.document-icon-action[aria-pressed='true']) {
    color: var(--rich-accent, rgb(var(--color-accent)));
    background: var(--rich-control-active, rgb(var(--color-surface-hover)));
  }
  .document-controls :global(.chat-document-actions) { margin-left: 0; }
</style>
