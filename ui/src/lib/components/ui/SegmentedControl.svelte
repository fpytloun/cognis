<script lang="ts" generics="T extends string">
  /** Single choice between a few peer options (view mode, grouping, range preset). */
  let { options, value, label, onchange, disabled = false, required = false }: {
    /** An option can be unavailable on its own; say why next to the control. */
    options: { value: T; label: string; disabled?: boolean }[];
    /** Null when no option is active (for example a custom range). */
    value: T | null;
    label: string;
    onchange: (value: T) => void;
    disabled?: boolean;
    required?: boolean;
  } = $props();
  const name = `segmented-${crypto.randomUUID()}`;
</script>

<div class="inline-flex max-w-full flex-wrap rounded-xl border border-control-border bg-inset p-0.5" class:opacity-50={disabled} role="radiogroup" aria-label={label}>
  {#each options as option (option.value)}
    <label class={['segmented-option relative inline-flex cursor-pointer items-center justify-center min-h-[40px] rounded-[10px] px-3 text-xs font-medium transition hover:text-foreground md:min-h-[30px]',
      value === option.value ? 'bg-surface text-foreground shadow-card' : 'text-secondary',
      option.disabled && 'cursor-not-allowed opacity-50 hover:text-secondary']}>
      <input type="radio" {name} value={option.value} checked={value === option.value} disabled={disabled || option.disabled} {required}
        onchange={() => onchange(option.value)} />
      {option.label}
    </label>
  {/each}
</div>

<style>
  .segmented-option input { position: absolute; inset: 0; width: 100%; height: 100%; margin: 0; opacity: 0; cursor: inherit; }
  .segmented-option:has(input:focus-visible) { outline: 2px solid var(--primitive-focus, rgb(var(--color-accent))); outline-offset: 2px; }
  @media (pointer: coarse) { .segmented-option { min-height: 2.75rem; min-width: 2.75rem; } }
</style>
