<script lang="ts">
  import Upload from 'lucide-svelte/icons/upload';
  import Bot from 'lucide-svelte/icons/bot';
  import ArrowUpRight from 'lucide-svelte/icons/arrow-up-right';
  import MessageCircle from 'lucide-svelte/icons/message-circle';
  import Share2 from 'lucide-svelte/icons/share-2';
  import Trash2 from 'lucide-svelte/icons/trash-2';
  import UserRound from 'lucide-svelte/icons/user-round';
  import AgentAvatar from '../AgentAvatar.svelte';
  import DocumentFavoriteButton from '../DocumentFavoriteButton.svelte';
  import ProjectAvatar from '../projects/ProjectAvatar.svelte';
  import Button from '../ui/Button.svelte';
  import Tooltip from '../ui/Tooltip.svelte';
  import ResourceThumb from './ResourceThumb.svelte';
  import { formatLabel, libraryHref, originLabel, sharingLabel, type LibraryItem } from '$lib/library';
  import { auth } from '$lib/stores/auth';

  let { item, onOpen, onDelete, runStart = '' }: {
    item: LibraryItem; onOpen?: (item: LibraryItem) => void;
    /** Offered where the person may move the item to Trash; the dialog explains anything that blocks it. */
    onDelete?: (item: LibraryItem) => void; runStart?: string;
  } = $props();
  const date = $derived(new Date(item.updated_at).toLocaleDateString(undefined, { month: 'short', day: 'numeric', year: 'numeric' }));
  const source = $derived(item.source_title || (item.task_title ? `Task: ${item.task_title}` : item.conversation_title));
  const sharing = $derived(sharingLabel(item));
  const comments = $derived(item.is_readonly ? 0 : item.open_comments ?? 0);
</script>

<!-- One card for every Library kind. The title link stretches over the card; the controls sit above it. -->
<article class="resource-row group relative min-w-0 border-b border-separator/70 px-3 py-3 transition hover:bg-raised/40 has-[a:focus-visible]:outline has-[a:focus-visible]:outline-2 has-[a:focus-visible]:-outline-offset-2 has-[a:focus-visible]:outline-accent sm:px-4" data-testid="resource-row">
  <div class="flex min-w-0 gap-3">
    <ResourceThumb {item} />
    <div class="min-w-0 flex-1">
      {#if runStart}<p class="mb-0.5 text-xs font-medium tabular-nums text-secondary" data-testid="resource-run">{runStart}</p>{/if}
      <a href={libraryHref(item)} onclick={(event) => {
        if (onOpen && !event.metaKey && !event.ctrlKey && !event.shiftKey && !event.altKey && event.button === 0) {
          event.preventDefault(); onOpen(item);
        }
      }} class="line-clamp-2 break-words text-sm font-medium leading-5 text-foreground outline-none after:absolute after:inset-0 after:content-['']">{item.title || 'Untitled deliverable'}</a>
      <p class="mt-1 flex min-w-0 items-center gap-x-1.5 text-xs text-muted" data-testid="resource-meta">
        {#if item.agent_name}
          <span class="inline-flex min-w-0 max-w-[45%] shrink-0 items-center gap-1" data-testid="resource-agent">
            <AgentAvatar name={item.agent_name} avatarUrl={item.agent_avatar_url} draggable={false} class="h-[18px] w-[18px] rounded-full bg-accent-subtle text-xs tracking-tighter" />
            <span class="truncate">{item.agent_name}</span>
          </span>
        {:else}
          {@const OriginIcon = item.origin === 'user' ? Upload : Bot}
          <span class="inline-flex shrink-0 items-center gap-1"><OriginIcon size={14} aria-hidden="true" />{originLabel(item.origin)}</span>
        {/if}
        {#if item.project_name}
          <span class="inline-flex min-w-0 shrink items-center gap-1" data-testid="resource-project">
            <span aria-hidden="true">·</span>
            <ProjectAvatar name={item.project_name} avatarUrl={item.project_avatar_url} icon={item.project_icon} color={item.project_color} class="h-[18px] w-[18px] bg-raised" />
            <span class="truncate">{item.project_name}</span>
          </span>
        {/if}
        {#if source}<span class="min-w-0 flex-1 truncate text-quiet">· {source}</span>{/if}
      </p>
      <div class="mt-1 flex min-w-0 items-center gap-2 text-xs text-quiet" data-testid="resource-actions">
        <span class="min-w-0 truncate tabular-nums">{formatLabel(item.format)} · {date}{item.revision > 1 ? ` · Rev ${item.revision}` : ''}</span>
        {#if comments}
          <span class="inline-flex shrink-0 items-center gap-1 text-accent" title={`${comments} open comment${comments === 1 ? '' : 's'}`} data-testid="resource-comments">
            <MessageCircle size={14} aria-hidden="true" />{comments}
          </span>
        {/if}
        <span class="relative z-10 ml-auto flex shrink-0 items-center gap-1">
          {#if sharing}
            <Tooltip text={sharing} placement="top">
              <Button variant="ghost" size="icon" aria-label={sharing} data-testid={item.is_readonly ? 'sharing-with-me' : 'sharing-by-me'}
                class="h-7 w-7 min-h-0 rounded-md text-muted hover:text-foreground md:h-7 md:w-7">
                {#if item.is_readonly}<UserRound size={16} aria-hidden="true" />{:else}<Share2 size={16} aria-hidden="true" />{/if}
              </Button>
            </Tooltip>
          {/if}
          <DocumentFavoriteButton kind={item.kind} id={item.id} initial={item} compact />
          {#if onDelete && item.can_trash && $auth.user?.role !== 'viewer'}
            <Tooltip text="Delete" placement="top">
              <Button variant="ghost" size="icon" aria-label={`Delete ${item.title || 'item'}`} data-testid="resource-delete"
                class="h-7 w-7 min-h-0 rounded-md text-muted hover:text-danger md:h-7 md:w-7" onclick={() => onDelete(item)}>
                <Trash2 size={16} aria-hidden="true" />
              </Button>
            </Tooltip>
          {/if}
        </span>
        <ArrowUpRight size={14} aria-hidden="true" class="pointer-events-none shrink-0 text-quiet group-hover:text-accent-hover" />
      </div>
    </div>
  </div>
</article>
