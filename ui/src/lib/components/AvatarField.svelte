<script lang="ts">
  import { onDestroy, type Snippet } from 'svelte';
  import { api, asApiError } from '$lib/api/client';
  import AgentAvatar from '$lib/components/AgentAvatar.svelte';
  import AvatarCropper from '$lib/components/AvatarCropper.svelte';
  import Button from '$lib/components/ui/Button.svelte';
  import { cn } from '$lib/utils';

  /** Choose, frame and upload or remove an avatar for a user, agent or project.
   *
   * The caller decides when the change is saved. `pending` is true while an image
   * is being framed or uploaded, so callers can hold their save.
   */
  let {
    name,
    avatarUrl,
    round = true,
    editable = true,
    disabled = false,
    pending = $bindable(false),
    actions,
    onPreview,
    onChange,
    onError
  }: {
    name: string;
    avatarUrl: string | null;
    /** People use round avatars; agents and projects use rounded squares. */
    round?: boolean;
    /** False shows only the current avatar. */
    editable?: boolean;
    disabled?: boolean;
    pending?: boolean;
    /** Extra buttons shown next to Upload, such as Generate. */
    actions?: Snippet;
    /** Makes the current avatar clickable, for example to open it full size. */
    onPreview?: () => void;
    onChange: (imageId: string | null, url: string | null) => void | Promise<void>;
    onError: (message: string) => void;
  } = $props();

  let input = $state<HTMLInputElement | null>(null);
  let chosen = $state<File | null>(null);
  let uploading = $state(false);
  // An upload that finishes after its form closed must not land in another form.
  let destroyed = false;
  onDestroy(() => {
    destroyed = true;
    pending = false;
  });
  $effect(() => {
    pending = chosen !== null || uploading;
  });

  const avatarClass = $derived(cn('h-14 w-14 text-base', round && 'rounded-full'));

  function choose(event: Event): void {
    const target = event.currentTarget as HTMLInputElement;
    chosen = target.files?.[0] ?? null;
    target.value = '';
  }

  async function upload(cropped: File): Promise<void> {
    uploading = true;
    try {
      const result = await api.images.upload(cropped);
      if (destroyed) return;
      chosen = null;
      await onChange(result.image_id, result.url);
    } catch (caughtError) {
      if (!destroyed) onError(asApiError(caughtError).message);
    } finally {
      if (!destroyed) uploading = false;
    }
  }

  function failed(message: string): void {
    chosen = null;
    onError(message);
  }
</script>

{#if chosen}
  <AvatarCropper file={chosen} {round} busy={uploading} onApply={upload} onCancel={() => (chosen = null)} onError={failed} />
{:else}
  <div class="flex items-center gap-3">
    {#if onPreview && avatarUrl}
      <Button variant="ghost" size="inline" class={cn('shrink-0 cursor-zoom-in', round ? 'rounded-full' : 'rounded-2xl')} onclick={onPreview} title="View full size" aria-label="View avatar full size">
        <AgentAvatar {name} {avatarUrl} class={avatarClass} />
      </Button>
    {:else}
      <AgentAvatar {name} {avatarUrl} class={avatarClass} />
    {/if}
    {#if editable}
      <div class="flex flex-wrap gap-2">
        <input bind:this={input} type="file" accept="image/*" class="sr-only" tabindex="-1" aria-hidden="true" onchange={choose} />
        <Button variant="secondary" size="sm" {disabled} onclick={() => input?.click()}>{avatarUrl ? 'Change avatar' : 'Upload avatar'}</Button>
        {@render actions?.()}
        {#if avatarUrl}<Button variant="secondary" size="sm" {disabled} onclick={() => onChange(null, null)}>Remove avatar</Button>{/if}
      </div>
    {/if}
  </div>
{/if}
