<script lang="ts">
  import { renderInlineMarkdown, renderInlineMarkdownNoLinks } from '$lib/markdown';
  import { blockTitle, type RichBlock } from '$lib/rich-deliverable';
  import { resolveSourceRefs } from '../evidence-helpers';
  import { orderedSources, safeSourceUrl, sourceDetails } from '../publication';
  import { sourceHost, sourceKind, type SourceKind } from '../source-kind';

  export let block: RichBlock;
  export let sources: Record<string, unknown>[] = [];

  // Decorative type icons load on demand so they stay out of the standalone viewer's initial bundle.
  const ICONS = {
    github_pr: () => import('lucide-svelte/icons/git-pull-request'),
    github_issue: () => import('lucide-svelte/icons/circle-dot'),
    github: () => import('lucide-svelte/icons/git-branch'),
    email: () => import('lucide-svelte/icons/mail'),
    slack: () => import('lucide-svelte/icons/hash'),
    artifact: () => import('lucide-svelte/icons/file-text'),
    conversation: () => import('lucide-svelte/icons/message-square'),
    web: () => import('lucide-svelte/icons/globe'),
  } satisfies Record<SourceKind, () => Promise<unknown>>;
  // Longer excerpts stay behind the preview disclosure so the list remains scannable.
  const EXCERPT_LIMIT = 220;

  $: globalSources = orderedSources(sources);
  $: sourceRefs = block.sources ?? block.source_ids ?? block.citations;
  $: resolvedSources = sourceRefs === undefined
    ? globalSources
    : resolveSourceRefs(sourceRefs, globalSources);
</script>

<section class="rich-sources" data-rich-block-type="source_list">
  <h4>{@html renderInlineMarkdown(blockTitle(block) || 'Sources')}</h4>
  <ol>
    {#each resolvedSources as source}
      {@const href = safeSourceUrl(source)}
      {@const kind = sourceKind(source)}
      <li data-source-kind={kind.kind}>
        <span class="rich-source-icon-slot" aria-hidden="true">
          {#await ICONS[kind.kind]() then icon}<svelte:component this={icon.default} class="rich-source-icon" />{/await}
        </span>
        <div class="rich-source-body">
          {#if href}
            <a {href} target="_blank" rel="noreferrer" title={href}>{@html renderInlineMarkdownNoLinks(source.title)}</a>
          {:else}
            <strong>{@html renderInlineMarkdownNoLinks(source.title)}</strong>
          {/if}
          <span class="rich-source-meta">{[kind.label, sourceHost(source), sourceDetails(source)].filter(Boolean).join(' · ')}</span>
          {#if source.snippet && source.snippet.length <= EXCERPT_LIMIT}
            <p class="rich-source-excerpt">{@html renderInlineMarkdown(source.snippet)}</p>
          {:else if source.snippet}
            <details><summary>Source preview</summary><p>{@html renderInlineMarkdown(source.snippet)}</p></details>
          {/if}
        </div>
      </li>
    {/each}
  </ol>
</section>
