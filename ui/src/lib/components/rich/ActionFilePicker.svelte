<script lang="ts">
  import { onDestroy } from 'svelte';
  import Button from '$lib/components/ui/Button.svelte';
  import { ACTION_IMAGE_PREVIEW, actionFileAccept, type FileActionInput } from './actions';
  export let label: string;
  export let description = '';
  export let input: FileActionInput;
  export let disabled = false;
  export let onchange: (files: File[]) => void;
  let picker: HTMLInputElement;
  let camera: HTMLInputElement;
  let selected: { file: File; url: string | null }[] = [];
  let error = '';
  let selectionVersion = 0;
  $: imagesOnly = input.accept.length > 0 && input.accept.every(mime => mime.startsWith('image/'));
  $: maxSize = input.max_bytes >= 1024 * 1024
    ? `${Number((input.max_bytes / (1024 * 1024)).toFixed(1))} MB`
    : `${Math.ceil(input.max_bytes / 1024)} KB`;
  $: fileHint = input.max_files === 1
    ? `One ${imagesOnly ? 'image' : 'file'}, up to ${maxSize}.`
    : `Up to ${input.max_files} ${imagesOnly ? 'images' : 'files'}, up to ${maxSize} each.`;
  function preview(file: File): Promise<string> {
    return new Promise((resolve, reject) => {
      const reader = new FileReader();
      reader.onload = () => typeof reader.result === 'string' ? resolve(reader.result) : reject(new Error());
      reader.onerror = () => reject(new Error());
      reader.readAsDataURL(file);
    });
  }
  function select(files: File[]) {
    if (disabled) return;
    const version = ++selectionVersion;
    error = '';
    if (files.length > input.max_files || files.some(file => file.size > input.max_bytes)) {
      selected = [];
      onchange([]);
      error = fileHint;
      return;
    }
    selected = files.map(file => ({ file, url: null }));
    onchange(files);
    void Promise.all(files.map(file => ACTION_IMAGE_PREVIEW.test(file.type) ? preview(file) : null))
      .then(urls => {
        if (version === selectionVersion) selected = files.map((file, index) => ({ file, url: urls[index] }));
      })
      .catch(() => {
        if (version === selectionVersion) error = 'Could not load the image preview.';
      });
  }
  onDestroy(() => { selectionVersion++; });
</script>

<div role="group" aria-label={label} class="flex flex-col gap-2"
  on:dragover|preventDefault
  on:drop|preventDefault={event => select(Array.from(event.dataTransfer?.files ?? []))}>
  <span class="text-sm">{label}{#if input.required === false}<span class="text-muted"> (optional)</span>{/if}</span>
  {#if description}<p class="text-xs text-secondary">{description}</p>{/if}
  <p class="text-xs text-muted">{fileHint}</p>
  <input bind:this={picker} class="sr-only" type="file" accept={actionFileAccept(input.accept)} multiple={input.max_files > 1} {disabled}
    aria-label={label} on:change={event => select(Array.from(event.currentTarget.files ?? []))} />
  <div class="flex flex-wrap gap-2">
    <Button variant="secondary" {disabled} onclick={() => picker.click()}>Choose file</Button>
    {#if imagesOnly}
      <input bind:this={camera} class="sr-only" type="file" accept={actionFileAccept(input.accept)} capture="environment" {disabled}
        aria-label={`Take photo for ${label}`} on:change={event => select(Array.from(event.currentTarget.files ?? []))} />
      <Button variant="secondary" {disabled} onclick={() => camera.click()}>Take photo</Button>
    {/if}
    {#if selected.length}<Button variant="ghost" {disabled} onclick={() => select([])}>Remove files</Button>{/if}
  </div>
  {#each selected as item}
    <div class="flex items-center gap-2">
      {#if item.url}<img src={item.url} alt={`Preview of ${item.file.name}`} class="w-16 h-16 object-cover" />{/if}
      <span class="text-sm break-all">{item.file.name}</span>
    </div>
  {/each}
  {#if error}<p class="text-sm text-danger" role="alert">{error}</p>{/if}
</div>
