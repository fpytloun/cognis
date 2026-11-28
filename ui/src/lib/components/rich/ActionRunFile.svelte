<script lang="ts">
  import { ACTION_IMAGE_PREVIEW, getActionsContext, type ActionFileRef } from './actions';
  export let run: string;
  export let file: ActionFileRef;
  const actions = getActionsContext();
  $: url = actions?.runtime?.file(run, file.artifact_id);
</script>

{#await url}
  <span class="text-sm">{file.filename}</span>
{:then value}
  {#if value}
    <a href={value.url} target="_blank" rel="noreferrer" class="text-sm text-accent flex items-center gap-2">
      {#if ACTION_IMAGE_PREVIEW.test(file.mime_type)}<img src={value.url} alt={file.filename} class="w-16 h-16 object-cover" />{/if}
      <span class="break-all">{file.filename}</span>
    </a>
  {/if}
{:catch}
  <span class="text-sm text-danger">Could not load {file.filename}. Refresh the run to try again.</span>
{/await}
