<script lang="ts">
  import { api, asApiError } from '$lib/api/client';
  import BlockingDialog from '$lib/components/ui/BlockingDialog.svelte';
  import Button from '$lib/components/ui/Button.svelte';
  import Input from '$lib/components/ui/Input.svelte';
  import { blockingRows, deletedRows, type CountRow } from '$lib/user-data-deletion';

  interface Props {
    email: string;
    onClose: () => void;
    onDeleted: () => void;
  }

  let { email, onClose, onDeleted }: Props = $props();

  let typed = $state('');
  let deleting = $state(false);
  let blocked = $state<CountRow[] | null>(null);
  let deleted = $state<CountRow[] | null>(null);
  let failure = $state<string | null>(null);
  const confirmed = $derived(typed === email);

  async function submit(event: SubmitEvent): Promise<void> {
    event.preventDefault();
    if (!confirmed || deleting) return;
    deleting = true;
    failure = null;
    try {
      const result = await api.users.deleteData(email);
      deleted = deletedRows(result.deleted);
      onDeleted();
    } catch (caughtError) {
      const apiError = asApiError(caughtError);
      if (apiError.code === 'user_data_shared') {
        blocked = blockingRows(apiError.details);
      } else {
        failure = apiError.message;
      }
    } finally {
      deleting = false;
    }
  }
</script>

<BlockingDialog label="Delete user data" titleId="delete-user-data-title" {onClose} dismissible={!deleting}>
  {#snippet header()}
    <div>
      <p class="text-sm uppercase tracking-[0.25em] text-muted">Permanent action</p>
      <h2 class="mt-3 text-xl font-semibold text-strong" id="delete-user-data-title">
        {deleted ? 'User data deleted' : blocked ? 'Data is still shared' : 'Delete user data?'}
      </h2>
    </div>
  {/snippet}

  {#snippet children()}
    {#if deleted}
      <p class="text-sm leading-6 text-secondary">{email} and their data were deleted.</p>
      {@render counts(deleted, 'Deleted records')}
    {:else if blocked}
      <p class="text-sm leading-6 text-secondary">
        Nothing was deleted. Other people or projects still depend on content of {email}. Ask
        them to remove it from projects, or revoke these shares, then try again.
      </p>
      {@render counts(blocked, 'Still shared')}
    {:else}
      <form id="delete-user-data-form" class="space-y-4" onsubmit={submit}>
        <p class="text-sm leading-6 text-secondary">
          This permanently deletes the account of <span class="font-medium text-strong">{email}</span>
          and everything they own: conversations, agents, tasks, schedules, workflows, files,
          documents, knowledgebases, credentials and API keys.
          Their public share and comment links stop working. This cannot be undone.
        </p>
        <p class="text-sm leading-6 text-secondary">
          Deletion is refused while other people or projects still use their content.
        </p>
        <label class="block text-sm text-secondary" for="delete-user-data-email">
          Type <span class="font-mono text-strong">{email}</span> to confirm
        </label>
        <Input
          id="delete-user-data-email"
          bind:value={typed}
          autocomplete="off"
          spellcheck={false}
          placeholder={email}
          disabled={deleting}
        />
        {#if failure}
          <p role="alert" class="rounded-2xl border border-danger-border bg-danger-subtle px-4 py-3 text-sm text-danger">{failure}</p>
        {/if}
      </form>
    {/if}
  {/snippet}

  {#snippet footer()}
    <div class="flex flex-wrap justify-end gap-3">
      {#if deleted || blocked}
        <Button variant="secondary" onclick={onClose}>Close</Button>
      {:else}
        <Button variant="secondary" onclick={onClose} disabled={deleting}>Cancel</Button>
        <Button type="submit" form="delete-user-data-form" variant="danger" disabled={!confirmed || deleting}>
          {deleting ? 'Deleting…' : 'Delete user data'}
        </Button>
      {/if}
    </div>
  {/snippet}
</BlockingDialog>

{#snippet counts(rows: CountRow[], caption: string)}
  <table class="mt-4 w-full text-sm">
    <caption class="sr-only">{caption}</caption>
    <tbody>
      {#each rows as row (row.key)}
        <tr class="border-b border-separator/60 last:border-0">
          <th scope="row" class="py-2 pr-4 text-left font-normal text-secondary">{row.label}</th>
          <td class="py-2 text-right tabular-nums text-strong">{row.count}</td>
        </tr>
      {/each}
    </tbody>
  </table>
{/snippet}
