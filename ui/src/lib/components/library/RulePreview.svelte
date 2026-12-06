<script lang="ts">
  import { formatBytes } from '$lib/knowledge/format';
  import { describeUses, previewDecisionLabel, type ActionType, type LifecycleRulePreview } from '$lib/library-rules';

  /** What a rule would do now: totals and examples with the reason for each. */
  let { preview, action }: { preview: LifecycleRulePreview; action: ActionType } = $props();

  const kept = $derived(preview.skipped_in_use + preview.skipped_held);
  const count = (n: number, noun: string) => `${n} ${n === 1 ? noun : `${noun}s`}`;
</script>

<section class="flex flex-col gap-3" aria-label="Preview" data-testid="rule-preview">
  {#if !preview.ready}
    <p class="rounded-md border border-warning-border bg-warning-subtle px-3 py-2 text-sm text-warning">
      Cognis is still indexing what uses each document, so this preview may change and no rule moves anything yet.
    </p>
  {/if}
  <p class="text-sm">
    {#if action === 'keep'}
      {preview.matched ? `It matches ${count(preview.matched, 'item')} and keeps them; later rules leave them alone.` : 'Nothing matches this rule right now.'}
    {:else if preview.planned === 0}
      Nothing matches this rule right now.
    {:else if action === 'expire_temporary'}
      If it were active now, it would remove <strong>{count(preview.would_trash, 'upload')}</strong>
      ({formatBytes(preview.original_bytes)}) for good. They skip Trash and cannot be restored.
    {:else}
      If it were active now, it would move <strong>{count(preview.would_trash, 'item')}</strong>
      ({formatBytes(preview.original_bytes)}) to Trash.
    {/if}
    {#if action !== 'keep' && preview.planned && kept}
      {count(kept, 'item')} {kept === 1 ? 'stays' : 'stay'} because {preview.skipped_held ? 'in use or restored recently' : 'something uses them'}.
    {/if}
  </p>
  {#if preview.regex_timeouts}
    <p class="text-sm text-warning">
      A pattern took too long on {preview.regex_timeouts === 1 ? '1 item' : `${preview.regex_timeouts} items`}; they are left alone. Simplify the pattern.
    </p>
  {/if}
  {#if preview.groups.length}
    <div class="overflow-x-auto">
      <table class="w-full text-left text-sm">
        <caption class="sr-only">By owner</caption>
        <thead class="text-xs text-secondary">
          <tr><th class="py-1 pr-3 font-medium">Owner</th><th class="py-1 pr-3 font-medium">Kind</th><th class="py-1 pr-3 text-right font-medium">Would move</th><th class="py-1 text-right font-medium">Size</th></tr>
        </thead>
        <tbody>
          {#each preview.groups as group (`${group.owner_email}:${group.content_kind}:${group.purpose}`)}
            <tr class="border-t border-border">
              <td class="py-1 pr-3">{group.owner_email ?? 'Unknown'}</td>
              <td class="py-1 pr-3 text-secondary">{group.content_kind === 'deliverable' ? 'Documents' : 'Files'}{group.purpose ? ` · ${group.purpose}` : ''}</td>
              <td class="py-1 pr-3 text-right tabular-nums">{group.would_trash} of {group.items}</td>
              <td class="py-1 text-right tabular-nums">{formatBytes(group.original_bytes)}</td>
            </tr>
          {/each}
        </tbody>
      </table>
    </div>
  {/if}
  {#if preview.samples.length}
    <ul class="flex flex-col divide-y divide-border rounded-md border border-border" aria-label="Examples">
      {#each preview.samples as sample (sample.target_id)}
        <li class="flex flex-wrap items-baseline justify-between gap-x-3 gap-y-1 px-3 py-2 text-sm">
          <span class="w-full min-w-0 truncate sm:w-auto sm:flex-1">
            {sample.title ?? (sample.owner_email ? `Content of ${sample.owner_email}` : sample.target_id)}
            {#if sample.revision}<span class="text-secondary"> · revision {sample.revision}</span>{/if}
          </span>
          <span class="text-xs {sample.decision === 'would_trash' ? 'text-foreground' : 'text-secondary'}">
            {previewDecisionLabel(sample)}{sample.uses.length ? ` by ${describeUses(sample.uses)}` : ''}
          </span>
          <span class="text-xs tabular-nums text-secondary">{formatBytes(sample.original_bytes)}</span>
        </li>
      {/each}
    </ul>
  {/if}
</section>
