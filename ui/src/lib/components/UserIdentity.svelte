<script lang="ts">
  import { userLabel } from '$lib/user-identity';
  import { cn } from '$lib/utils';

  interface Props {
    label: string;
    disabled?: boolean | null;
    class?: string;
  }

  let { label, disabled = false, class: className = '' }: Props = $props();
</script>

<!-- Disabled is a neutral state (DESIGN.md): gray text, named in words. -->
<span class={cn(className, disabled && '!text-quiet')} data-user-disabled={disabled ? 'true' : undefined}>{userLabel(label, disabled)}</span>
